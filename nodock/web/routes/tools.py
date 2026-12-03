"""Outils (aqua) of an app: the actions of the Configuration card, the registry lookups it calls and the
`Tester` button. The prepared tool list is edited here; nothing changes what runs until the next deploy."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.models import App
from nodock.security import redirect, require_csrf, require_login
from nodock.services.app_config import AppConfig, app_config_to_yaml, parse_app_config_document, sync_app_cache_from_config, write_app_config
from nodock.services.app_state import read_deployed_info
from nodock.services.aqua_catalog import (
    COMMAND_RE,
    PackageInfo,
    cached_package_info,
    fallback_info,
    load_package_infos,
    recent_tags,
    valid_package_name,
)
from nodock.services.aqua_registry import cached_registry_names, load_aqua_package_names, package_suggestions
from nodock.services.aqua_tools import app_aqua_root, app_tools_env
from nodock.services.file_io import run_file_operation
from nodock.services.jobs import capture_command, host_env, redact_text
from nodock.services.paths import app_root
from nodock.services.tool_config import TOOL_VERSION_RE, ToolPackage, system_tools_to_text, tool_packages_to_text
from nodock.services.tool_suggestions import suggest_tools
from nodock.services.tool_view import installed_version, system_tool_rows, tool_rows
from nodock.web.context import WebContext, get_db

SEARCH_LIMIT = 8
INFO_NAMES_LIMIT = 20
TEST_TIMEOUT_SECONDS = 10.0
VERSION_FLAGS = ("--version", "-version", "version")
TEST_OUTPUT_CHARS = 300


def _flag(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def version_problem(version: str) -> str:
    return "" if TOOL_VERSION_RE.fullmatch(version) else f"Version invalide : {version!r}."


def with_package(packages: tuple[ToolPackage, ...], name: str, version: str | None) -> tuple[ToolPackage, ...]:
    """`packages` with `name` pinned to `version`: replaced in place when present, else appended."""
    updated = ToolPackage(name=name, version=version)
    if any(package.name == name for package in packages):
        return tuple(updated if package.name == name else package for package in packages)
    return (*packages, updated)


def _require_package_name(name: str) -> None:
    if not valid_package_name(name):
        raise ValueError(f"Nom de package aqua invalide : {name!r}. Utilise owner/repo.")


def first_line(text: str, limit: int = TEST_OUTPUT_CHARS) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return redact_text(" / ".join(lines[:3]))[:limit]


class ToolRoutes(WebContext):
    # ------------------------------------------------------------------ Configuration card: what it shows

    async def _tools_card_context(self, state: dict[str, object], form_values: dict[str, object]) -> dict[str, object]:
        """Rows, server binaries and suggestions of the Outils card (no network: only what is cached)."""
        root: Path = state["root"]
        prepared: AppConfig = state["prepared_config"]
        deployed = state["deployed"]
        deployed_packages = tuple(deployed["config"].tool_packages) if deployed else None
        registry_names = await run_file_operation(cached_registry_names, self.settings)
        names = [package.name for package in (*prepared.tool_packages, *(deployed_packages or ()))]
        infos = await run_file_operation(self._known_infos, names)
        rows = await run_file_operation(tool_rows, root, prepared.tool_packages, deployed_packages, infos)
        system_rows = system_tool_rows(prepared.system_tools, prepared.tool_packages, registry_names)
        suggestions: list[dict[str, object]] = []
        if (root / "current").is_dir():
            suggestions = await run_file_operation(
                self._code_suggestions, root / "current", prepared, rows, registry_names, infos
            )
        return {
            "rows": rows,
            "system_rows": system_rows,
            "suggestions": suggestions,
            "has_deployed": deployed is not None,
            "text_changed": (
                form_values["tool_packages"] != tool_packages_to_text(prepared.tool_packages)
                or form_values["system_tools"] != system_tools_to_text(prepared.system_tools)
            ),
        }

    def _known_infos(self, names: list[str]) -> dict[str, PackageInfo]:
        return {name: info for name in dict.fromkeys(names) if (info := cached_package_info(self.settings, name))}

    def _code_suggestions(
        self, current: Path, prepared: AppConfig, rows: list[dict[str, object]], registry_names: tuple[str, ...],
        infos: dict[str, PackageInfo],
    ) -> list[dict[str, object]]:
        found = suggest_tools(
            current,
            packages=prepared.tool_packages,
            system_names=[tool.name for tool in prepared.system_tools],
            registry_names=registry_names,
            package_commands={str(row["name"]): list(row["commands"]) for row in rows},  # type: ignore[arg-type]
        )
        for item in found:
            info = infos.get(str(item["package"])) or cached_package_info(self.settings, str(item["package"]))
            item["description"] = info.description if info else ""
            item["has_info"] = info is not None
        return found

    # ------------------------------------------------------------------ Configuration card: actions

    def _tools_url(self, name: str, form, **extra: str) -> str:
        query = {"tab": "config", **extra}
        if _flag(form.get("next")) or form.get("next") == "deploy":
            query["next"] = "deploy"
            if _flag(form.get("reset_data")):
                query["reset_data"] = "1"
        return f"/apps/{name}?{urlencode(query)}#tools"

    async def update_app_tools(
        self, request: Request, name: str, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db)
    ):
        """Add, remove or re-version one tool of the prepared configuration (saved for the next deploy)."""
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        form = await request.form()
        config = self._app_config(self.settings, app_row)
        try:
            updated = await self._apply_tool_action(config, str(form.get("action") or ""), form)
            # The same reader as the YAML editor and the deploy: whatever it refuses is refused here too.
            parse_app_config_document(updated.path, app_config_to_yaml(updated))
        except ValueError as exc:
            return redirect(self._tools_url(name, form, settings_error=str(exc)))
        write_app_config(updated)
        sync_app_cache_from_config(app_row, updated)
        await db.commit()
        return redirect(self._tools_url(name, form, settings_status="saved"))

    async def _apply_tool_action(self, config: AppConfig, action: str, form) -> AppConfig:
        name = str(form.get("name") or "").strip()
        if action == "remove_system":
            return replace(config, system_tools=tuple(tool for tool in config.system_tools if tool.name != name))
        if action == "replace_system":
            return await self._replace_system_tool(config, name, str(form.get("package") or "").strip())
        if action not in {"add", "remove", "set_version"}:
            raise ValueError("Action inconnue sur les outils.")
        _require_package_name(name)
        present = any(package.name == name for package in config.tool_packages)
        if action == "remove":
            if not present:
                raise ValueError(f"{name} n'est pas dans les outils.")
            return replace(config, tool_packages=tuple(p for p in config.tool_packages if p.name != name))
        version = str(form.get("version") or "").strip()
        if action == "set_version" and not (present and version):
            raise ValueError("Choisis un outil present et une version.")
        if action == "add" and present and not version:
            raise ValueError(f"{name} est deja dans les outils.")
        return replace(config, tool_packages=with_package(config.tool_packages, name, await self._pinned_version(name, version)))

    async def _replace_system_tool(self, config: AppConfig, name: str, package_name: str) -> AppConfig:
        """`Remplacer par aqua`: the server binary leaves, the aqua package (pinned to its latest tag) comes in."""
        if not any(tool.name == name for tool in config.system_tools):
            raise ValueError(f"{name} n'est pas un binaire du serveur declare.")
        _require_package_name(package_name)
        packages = config.tool_packages
        if not any(package.name == package_name for package in packages):
            packages = with_package(packages, package_name, await self._pinned_version(package_name, ""))
        return replace(config, tool_packages=packages, system_tools=tuple(t for t in config.system_tools if t.name != name))

    async def _pinned_version(self, name: str, typed: str) -> str:
        """The version to pin: the typed one, else the latest GitHub release tag (error when unknown)."""
        if typed:
            problem = version_problem(typed)
            if problem:
                raise ValueError(problem)
            return typed
        result = await recent_tags(self.settings, name)
        if result.latest:
            return result.latest
        raise ValueError(
            f"Derniere version de {name} introuvable ({result.error or 'GitHub injoignable'}). "
            "Ajoute-le en saisissant la version a la main."
        )

    # ------------------------------------------------------------------ registry lookups (JSON)

    async def api_aqua_search(
        self, request: Request, q: str = "", limit: int = SEARCH_LIMIT, _: object = Depends(require_login)
    ) -> dict[str, object]:
        """Registry matches with their description and commands (3 characters minimum)."""
        clean_limit = max(1, min(int(limit or SEARCH_LIMIT), 20))
        names = await load_aqua_package_names(self.settings)
        matches = package_suggestions(names, q, clean_limit)
        infos = await load_package_infos(self.settings, matches)
        return {
            "registry": bool(names),
            "packages": [(infos.get(name) or fallback_info(name)).to_dict() for name in matches],
        }

    async def api_aqua_info(self, request: Request, names: str = "", _: object = Depends(require_login)) -> dict[str, object]:
        """Registry details of the given comma separated package names (unknown ones are left out)."""
        wanted = [name.strip() for name in names.split(",") if name.strip()][:INFO_NAMES_LIMIT]
        infos = await load_package_infos(self.settings, wanted, limit=INFO_NAMES_LIMIT)
        return {"info": {name: info.to_dict() for name, info in infos.items()}}

    async def api_aqua_versions(self, request: Request, name: str = "", _: object = Depends(require_login)) -> dict[str, object]:
        """Recent release tags of a package (newest first). 502 with a message when GitHub cannot answer."""
        if not valid_package_name(name.strip()):
            raise HTTPException(status_code=400, detail="Nom de package invalide.")
        result = await recent_tags(self.settings, name.strip())
        if not result.tags:
            raise HTTPException(status_code=502, detail=result.error or "GitHub est injoignable depuis le serveur.")
        return {"name": name.strip(), "latest": result.latest, "versions": list(result.tags), "stale": result.stale}

    # ------------------------------------------------------------------ "Tester"

    async def api_test_tool(
        self,
        request: Request,
        name: str,
        _: None = Depends(require_csrf),
        __: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ) -> JSONResponse:
        """Run `<command> --version` (then `-version`, `version`) with the deployed tools environment."""
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        payload = await self.read_json_object(request)
        package_name = str(payload.get("package") or "").strip()
        if not valid_package_name(package_name):
            raise HTTPException(status_code=400, detail="Nom de package invalide.")
        root = app_root(self.settings, app_row.name)
        deployed = await read_deployed_info(root)
        packages = deployed.config.tool_packages if deployed else ()
        package = next((item for item in packages if item.name == package_name), None)
        if package is None:
            return self._test_result(False, error="Cet outil n'est pas deploye : lance un deploy pour l'installer.")
        if not await run_file_operation(installed_version, root, package):
            return self._test_result(False, error="Cet outil n'est pas present sur le disque : lance un deploy pour l'installer.")
        info = (await load_package_infos(self.settings, [package_name])).get(package_name) or fallback_info(package_name)
        command = str(payload.get("command") or "").strip() or (info.commands[0] if info.commands else "")
        if not command or not COMMAND_RE.fullmatch(command) or command not in info.commands:
            return self._test_result(False, error="Commande inconnue pour cet outil.")
        binary = app_aqua_root(root) / "bin" / command
        if not (binary.exists() or binary.is_symlink()):
            return self._test_result(False, command=command, error="Commande absente de aqua/root/bin : lance un deploy pour l'installer.")
        env = app_tools_env(root, packages, host_env(), self.settings.tools_dir / "aqua" / "bin")
        return await self._run_version_probe(str(binary), command, env)

    async def _run_version_probe(self, binary: str, command: str, env: dict[str, str]) -> JSONResponse:
        deadline = time.monotonic() + TEST_TIMEOUT_SECONDS
        last_error = ""
        last_code: int | None = None
        for flag in VERSION_FLAGS:
            remaining = deadline - time.monotonic()
            if remaining <= 0.2:
                last_error = f"delai depasse ({int(TEST_TIMEOUT_SECONDS)} s)"
                break
            try:
                code, stdout, stderr = await capture_command([binary, flag], env=env, timeout=remaining, as_app=True)
            except TimeoutError:
                last_error = f"delai depasse ({int(TEST_TIMEOUT_SECONDS)} s)"
                break
            except OSError as exc:
                return self._test_result(False, command=command, error=f"Lancement impossible : {redact_text(str(exc))}")
            output = first_line(stdout) or first_line(stderr)
            if code == 0 and output:
                return self._test_result(True, command=command, flag=flag, output=output, exit_code=code)
            last_code, last_error = code, output or f"code de sortie {code}"
        return self._test_result(False, command=command, error=last_error or "Aucune reponse.", exit_code=last_code)

    def _test_result(self, ok: bool, *, command: str = "", flag: str = "", output: str = "", error: str = "", exit_code: int | None = None) -> JSONResponse:
        return JSONResponse({"ok": ok, "command": command, "flag": flag, "output": output, "error": error, "exit_code": exit_code})


ROUTES = (
    ('/apps/{name}/tools', 'update_app_tools', {'methods': ['POST']}),
    ('/api/v1/aqua/search', 'api_aqua_search', {'methods': ['GET']}),
    ('/api/v1/aqua/info', 'api_aqua_info', {'methods': ['GET']}),
    ('/api/v1/aqua/versions', 'api_aqua_versions', {'methods': ['GET']}),
    ('/api/v1/apps/{name}/tools/test', 'api_test_tool', {'methods': ['POST']}),
)
