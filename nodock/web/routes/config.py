from __future__ import annotations
import asyncio
import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote_plus
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from nodock.config import Settings
from nodock.models import App
from nodock.security import (
    redirect,
    require_csrf,
    require_login,
)
from nodock.services.config_edit import unified_config_diff
from nodock.services.config_yaml import load_yaml
from nodock.services.detection import PACKAGE_MANAGERS_BY_RUNTIME, RUNTIME_MARKER_PATHS, detect_runtime
from nodock.services.env_vars import (
    EnvParseError,
    RESERVED_RUNTIME_KEYS,
    is_reserved_env_key,
    nodock_runtime_env,
    parse_env_text,
    validate_env_key,
)
from nodock.services.app_config import (
    AppConfig,
    app_config_path,
    app_config_to_yaml,
    import_repo_model,
    parse_app_config_document,
    sync_app_cache_from_config,
    write_app_config,
)
from nodock.services.app_env import (
    local_env_path,
    read_local_env_values,
    write_local_env_values,
)
from nodock.services.app_state import app_env_suggestions
from nodock.services.file_io import run_file_operation
from nodock.services.git_remote import (
    GitRemoteError,
    _run_git,
    inspect_remote_repo,
    normalize_branch,
    validate_branch,
    validate_git_url,
)
from nodock.services.global_env import read_global_env
from nodock.services.instance_config import (
    app_subdomain,
    normalize_subdomain,
    read_instance_config,
)
from nodock.services.kept_paths import app_kept_paths
from nodock.services.node_runtimes import normalize_node_version
from nodock.services.run_mode import CRON, RUN_MODE_CHOICES, normalize_run_mode, run_mode_problem, validate_cron
from nodock.services.nodock_config import (
    CONFIG_FILENAMES,
    PACKAGE_MANAGERS,
    RUNTIME_TYPES,
    find_nodock_config,
    parse_nodock_config_text,
)
from nodock.services.paths import app_root, deploy_plans_dir
from nodock.services.ports import PortError, parse_requested_port
from nodock.services.tool_config import (
    parse_tool_packages_text,
    parse_system_tools_text,
    system_tools_to_text,
    tool_packages_to_text,
)

from nodock.web.context import WebContext, get_db
from nodock.web.labels import is_secret_key

# Every save of the prepared configuration says it only applies at the next deploy (spec S1).
SAVED_FOR_NEXT_DEPLOY = "Enregistre. Sera applique au prochain deploy."
ADDRESS_SAVED = "Nom et adresse enregistres. Applique immediatement."
YAML_LINE_RE = re.compile(r"line (\d+)", re.IGNORECASE)
IGNORED_KEY_RE = re.compile(r"^(?P<key>.+): (?:cle inconnue|section non supportee par NoDock), ignoree\.$")
ENV_NAME_ERROR = "Lettres, chiffres et _ uniquement, sans commencer par un chiffre."
RUNTIME_CHOICES = (("auto", "Auto"), ("python", "Python"), ("node", "Node"), ("static", "Site statique"))
SETTINGS_TEXT_FIELDS = (
    "start_command", "install_command", "build_command", "migrate_command", "package_manager", "runtime_version",
    "source_url", "source_branch", "runtime_type", "port", "display_name", "run_mode", "cron",
)


def saved_message(warnings: tuple[str, ...] | list[str] = ()) -> str:
    if not warnings:
        return SAVED_FOR_NEXT_DEPLOY
    return f"{SAVED_FOR_NEXT_DEPLOY} Avertissements: {' '.join(warnings)}"


def _flag(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _recap_url(name: str, reset_data: bool) -> str:
    return f"/apps/{name}/deploy" + ("?reset_data=1" if reset_data else "")


def _summarize_warnings(warnings: tuple[str, ...] | list[str]) -> list[str]:
    """Group the parser's "x: cle inconnue, ignoree." lines into one `Cles ignorees : x, y.` sentence."""
    ignored: list[str] = []
    others: list[str] = []
    for message in warnings:
        match = IGNORED_KEY_RE.match(message)
        if match:
            ignored.append(match.group("key"))
        else:
            others.append(message)
    return ([f"Cles ignorees : {', '.join(ignored)}."] if ignored else []) + others


def _yaml_name_warning(app_name: str, raw_config: str) -> list[str]:
    """`name` of the file is ignored: the app keeps its name (it is its folder and its PM2 name)."""
    try:
        data = load_yaml(raw_config)
    except Exception:  # an invalid file is reported by the parser itself
        return []
    if isinstance(data, dict) and "name" in data and str(data.get("name") or "").strip() not in {"", app_name}:
        return ["name est ignore : le nom de l'app ne change pas."]
    return []


class ConfigRoutes(WebContext):
    # ------------------------------------------------------------------ Configuration tab: actions

    async def update_app_address(
        self, request: Request, name: str, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db)
    ):
        app = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app is None:
            raise HTTPException(status_code=404)
        config = self._app_config(self.settings, app)
        form = await request.form()
        try:
            updated = config
            if "subdomain" in form:  # the field only exists when an address template is configured
                alias = normalize_subdomain(str(form.get("subdomain") or ""))
                await self._validate_subdomain_available(db, name, alias)
                updated = replace(config, subdomain=alias)
            if "display_name" in form:
                updated = replace(updated, display_name=str(form.get("display_name") or "").strip() or app.name)
            write_app_config(updated)
        except ValueError as exc:
            return redirect(f"/apps/{name}?tab=config&settings_error={quote_plus(str(exc))}#address")
        sync_app_cache_from_config(app, updated)
        await db.commit()
        return redirect(f"/apps/{name}?tab=config&settings_status=address_saved#address")

    async def update_app_settings(
        self,
        request: Request,
        name: str,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ):
        """Save the whole prepared form (spec S1: nothing runs differently until the next deploy)."""
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        form = await request.form()
        next_deploy = _flag(form.get("next")) or form.get("next") == "deploy"
        reset_data = _flag(form.get("reset_data"))
        action = str(form.get("action") or "save")
        active_config = self._app_config(request.app.state.settings, app_row)
        try:
            updated = await self._config_from_settings_form(request, db, app_row, active_config, form)
        except (PortError, ValueError, GitRemoteError) as exc:
            return await self._render_config_error(
                request, db, name, form, active_config, str(exc), next_deploy=next_deploy, reset_data=reset_data
            )
        write_app_config(updated)
        self._config_errors.pop(app_row.name, None)
        sync_app_cache_from_config(app_row, updated)
        await db.commit()
        if action == "deploy" or next_deploy:
            return redirect(_recap_url(name, reset_data))
        return redirect(f"/apps/{name}?tab=config&settings_status=saved")

    async def _config_from_settings_form(
        self, request: Request, db: AsyncSession, app_row: App, config: AppConfig, form
    ) -> AppConfig:
        """The prepared config with the posted fields applied. A field missing from the post keeps its value
        (scripts post only what they change); the page marks its post with `config_form=1`, where an
        empty list field means "none"."""
        settings: Settings = request.app.state.settings
        full = form.get("config_form") == "1"

        def text(key: str) -> str | None:
            return str(form.get(key) or "").strip() if key in form else None

        changes: dict[str, object] = {}
        source_url = text("source_url")
        if source_url is not None:
            if not source_url:
                raise ValueError("L'URL du depot est obligatoire.")
            changes["source_url"] = validate_git_url(source_url)
        branch = text("source_branch")
        if branch is not None:
            changes["source_branch"] = await validate_branch(branch) or "auto"
        runtime_type = config.runtime_type or "auto"
        posted_runtime = text("runtime_type")
        if posted_runtime is not None:
            runtime_type = posted_runtime.lower() or "auto"
            if runtime_type not in RUNTIME_TYPES:
                raise ValueError(f"Langage invalide : {posted_runtime}.")
            changes["runtime_type"] = runtime_type
        version = text("runtime_version")
        if version is None and runtime_type != (config.runtime_type or "auto"):
            version = ""  # a version of the previous language would be meaningless
        if version is not None:
            changes["runtime_version"] = (normalize_node_version(version) if runtime_type == "node" else version) or None
        install_command = text("install_command")
        if install_command is not None:
            changes["install_command"] = install_command or None
        package_manager = text("package_manager")
        if package_manager is not None:
            clean_manager = package_manager.lower()
            if clean_manager in {"", "auto"}:
                changes["package_manager"] = None
            elif clean_manager not in PACKAGE_MANAGERS:
                raise ValueError(f"Gestionnaire de paquets invalide : {package_manager}.")
            else:
                allowed = PACKAGE_MANAGERS_BY_RUNTIME.get(runtime_type)
                changes["package_manager"] = clean_manager if not allowed or clean_manager in allowed else None
        for key in ("build_command", "migrate_command", "start_command"):
            value = text(key)
            if value is not None:
                changes[key] = value or None
        if "run_mode" in form or "cron" in form:
            mode = config.run_mode
            posted_mode = text("run_mode")
            if posted_mode is not None:
                mode = normalize_run_mode(posted_mode)
                if mode is None:
                    raise ValueError(f"Type d'execution invalide : {posted_mode}.")
            cron = text("cron") if "cron" in form else config.cron
            cron = (cron or None) if mode == CRON else None  # a schedule only goes with the planned mode
            problem = run_mode_problem(mode, cron, runtime_type)
            if problem:
                raise ValueError(problem)
            changes["run_mode"], changes["cron"] = mode, validate_cron(cron) if cron else None
        if "port" in form:
            changes["port"] = await parse_requested_port(
                str(form.get("port") or ""), settings, db, exclude_app_id=app_row.id
            )
        if "display_name" in form:
            changes["display_name"] = text("display_name") or app_row.name
        if full or "start_process_name" in form or "start_process_command" in form:
            changes["start_processes"] = self._start_processes_from_form(form)
        # The tools live in their own card (and text form): the main form does not post them, so they stay as saved.
        if "tool_packages" in form:
            changes["tool_packages"] = parse_tool_packages_text(str(form.get("tool_packages") or ""))
        if "system_tools" in form:
            changes["system_tools"] = parse_system_tools_text(str(form.get("system_tools") or ""))
        updated = replace(config, **changes)
        # The same reader as the YAML editor and the deploy: whatever it refuses is refused here too.
        parse_app_config_document(updated.path, app_config_to_yaml(updated))
        return updated

    async def _render_config_error(
        self,
        request: Request,
        db: AsyncSession,
        name: str,
        form,
        config: AppConfig,
        error: str,
        *,
        next_deploy: bool,
        reset_data: bool,
    ):
        """HTTP 400: the app page, on the Configuration tab, with the submitted values (no redirect)."""
        request.state.config_form = {
            "error": error,
            "values": self._settings_form_values(config, form),
            "next": next_deploy,
            "reset": reset_data,
        }
        response = await self.app_detail(request, name, tab="config", db=db)
        response.status_code = 400
        return response

    def _settings_form_values(self, config: AppConfig, form=None) -> dict[str, object]:
        """Field values of the Configuration form: those of the prepared config, or the submitted ones."""
        branch = normalize_branch(config.source_branch)
        values: dict[str, object] = {
            "source_url": config.source_url or "",
            "source_branch": branch,
            "runtime_type": config.runtime_type or "auto",
            "runtime_version": config.runtime_version or "",
            "start_command": config.start_command or "",
            "run_mode": config.run_mode,
            "cron": config.cron or "",
            "port": str(config.port) if config.port else "",
            "package_manager": config.package_manager or "",
            "install_command": config.install_command or "",
            "build_command": config.build_command or "",
            "migrate_command": config.migrate_command or "",
            "start_processes": [{"name": item.name, "command": item.command} for item in config.start_processes],
            "tool_packages": tool_packages_to_text(config.tool_packages),
            "system_tools": system_tools_to_text(config.system_tools),
        }
        if form is not None:
            for key in SETTINGS_TEXT_FIELDS:
                if key in form and key in values:
                    values[key] = str(form.get(key) or "")
            for key in ("tool_packages", "system_tools"):
                if key in form:
                    values[key] = str(form.get(key) or "")
            names = [str(item) for item in form.getlist("start_process_name")]
            commands = [str(item) for item in form.getlist("start_process_command")]
            if names or commands or form.get("config_form") == "1":
                width = max(len(names), len(commands))
                names += [""] * (width - len(names))
                commands += [""] * (width - len(commands))
                values["start_processes"] = [{"name": n, "command": c} for n, c in zip(names, commands)]
        return values

    # ------------------------------------------------------------------ nodock.yml editor

    async def app_config_edit_page(
        self,
        request: Request,
        name: str,
        next: str = "",
        reset_data: str = "",
        load: str = "",
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        # The editor is where a damaged file gets repaired: show its raw text, never fail on it.
        active_config = self._display_app_config(request.app.state.settings, app_row)
        saved_text = self._read_text_if_exists(active_config.path) or app_config_to_yaml(active_config)
        config_text, load_info, load_error = saved_text, None, ""
        if load == "repo":
            load_info, config_text, load_error = await self._merged_repo_text(
                request, db, app_row, active_config, saved_text
            )
        return await self._render_app_config_edit(
            request,
            db,
            app_row,
            config_text=config_text,
            saved_text=saved_text,
            next_deploy=next == "deploy",
            reset_data=_flag(reset_data),
            load_info=load_info,
            load_error=load_error,
        )

    async def _merged_repo_text(
        self, request: Request, db: AsyncSession, app_row: App, active_config: AppConfig, saved_text: str
    ) -> tuple[dict | None, str, str]:
        """(repo info, editor text, error): the prepared config with the repo nodock.yml applied, as YAML."""
        root = app_root(request.app.state.settings, app_row.name)
        info = await self._repo_config_info(root, active_config)
        if not info["text"]:
            return info, saved_text, "Aucun nodock.yml du depot a charger."
        try:
            repo_model = parse_nodock_config_text(Path(info["path"] or CONFIG_FILENAMES[0]), info["text"])
            merged = import_repo_model(active_config, repo_model)
            merged, _warnings = await self._parse_local_app_config_text(
                request.app.state.settings, db, app_row, app_config_to_yaml(merged)
            )
        except (ValueError, PortError) as exc:
            return info, saved_text, f"nodock.yml du depot illisible : {exc}"
        info["warnings"] = _summarize_warnings(repo_model.warnings)
        return info, app_config_to_yaml(merged), ""

    async def api_validate_app_config_yaml(
        self,
        request: Request,
        name: str,
        _: None = Depends(require_csrf),
        __: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        payload = await self.read_json_object(request)
        raw_config = str(payload.get("nodock_config_text") or "")
        root = app_root(request.app.state.settings, app_row.name)
        saved_text = self._read_text_if_exists(app_config_path(root))
        try:
            active_config, warnings = await self._parse_local_app_config_text(
                request.app.state.settings, db, app_row, raw_config
            )
        except (ValueError, PortError) as exc:
            message = str(exc)
            match = YAML_LINE_RE.search(message)
            return {
                "ok": False,
                "error": message,
                "line": int(match.group(1)) if match else None,
                "warnings": [],
                "normalized_yaml": "",
                "diff": "",
                "diff_saved": "",
            }

        normalized_text = app_config_to_yaml(active_config)
        diff = unified_config_diff(self._normalized_saved_text(root, app_row, saved_text), normalized_text)
        return {
            "ok": True,
            "error": "",
            "line": None,
            "warnings": [*_yaml_name_warning(app_row.name, raw_config), *_summarize_warnings(warnings)],
            "normalized_yaml": normalized_text,
            "diff": diff,
            "diff_saved": diff,
        }

    def _normalized_saved_text(self, root: Path, app_row: App, saved_text: str) -> str:
        """The saved file as the editor would normalise it, so an untouched editor shows no difference."""
        try:
            config = self._app_config_with_app_identity(
                root, app_row, parse_app_config_document(app_config_path(root), saved_text)[0]
            )
            return app_config_to_yaml(config)
        except ValueError:
            return saved_text

    async def app_config_edit_submit(
        self,
        request: Request,
        name: str,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ):
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        form = await request.form()
        raw_config = str(form.get("nodock_config_text") or "")
        action = str(form.get("action") or "save")
        next_deploy = form.get("next") == "deploy" or _flag(form.get("next"))
        reset_data = _flag(form.get("reset_data"))
        try:
            active_config, warnings = await self._parse_local_app_config_text(
                request.app.state.settings,
                db,
                app_row,
                raw_config,
            )
        except (ValueError, PortError) as exc:
            root = app_root(request.app.state.settings, app_row.name)
            return await self._render_app_config_edit(
                request,
                db,
                app_row,
                config_text=raw_config,
                saved_text=self._read_text_if_exists(app_config_path(root)),
                next_deploy=next_deploy,
                reset_data=reset_data,
                error=str(exc),
                status_code=400,
            )

        write_app_config(active_config)
        self._config_errors.pop(app_row.name, None)
        sync_app_cache_from_config(app_row, active_config)
        await db.commit()
        warnings = tuple([*_yaml_name_warning(app_row.name, raw_config), *_summarize_warnings(warnings)])

        if action == "deploy" or next_deploy:
            return redirect(_recap_url(name, reset_data))
        return redirect(f"/apps/{name}/config/edit?message={quote_plus(saved_message(warnings))}")

    async def _render_app_config_edit(
        self,
        request: Request,
        db: AsyncSession,
        app_row: App,
        *,
        config_text: str,
        saved_text: str,
        next_deploy: bool,
        reset_data: bool,
        load_info: dict | None = None,
        load_error: str = "",
        error: str = "",
        status_code: int = 200,
    ) -> HTMLResponse:
        settings: Settings = request.app.state.settings
        root = app_root(settings, app_row.name)
        await self.sync_pm2_apps(settings, db, [app_row])
        state = await self.app_state(request, db, app_row)
        saved_normalized = self._normalized_saved_text(root, app_row, saved_text)
        try:
            editor_config, _warnings = await self._parse_local_app_config_text(settings, db, app_row, config_text)
            initial_diff = unified_config_diff(saved_normalized, app_config_to_yaml(editor_config))
        except (ValueError, PortError):
            initial_diff = ""
        return self.templates.TemplateResponse(
            request,
            "app_config_edit.html",
            self.page_context(
                request,
                app=app_row,
                state=state,
                config_text=config_text,
                config_path=app_config_path(root),
                initial_diff=initial_diff,
                load_repo=load_info,
                load_error=load_error,
                recap_next=next_deploy,
                recap_reset=reset_data,
                recap_url=_recap_url(app_row.name, reset_data),
                back_url=f"/apps/{app_row.name}?tab=config" + ("&next=deploy" if next_deploy else ""),
                error=error,
            ),
            status_code=status_code,
        )

    # ------------------------------------------------------------------ nodock.yml of the repository

    async def api_app_repo_config(
        self, request: Request, name: str, _: object = Depends(require_login), db: AsyncSession = Depends(get_db)
    ) -> dict[str, object]:
        """The nodock.yml of the repository (read without cloning), or the one of the deployed commit."""
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        root = app_root(request.app.state.settings, app_row.name)
        prepared = self._display_app_config(request.app.state.settings, app_row)
        info = await self._repo_config_info(root, prepared)
        info["differs"] = None
        info["error"] = ""
        if info["text"]:
            try:
                repo_model = parse_nodock_config_text(Path(info["path"] or CONFIG_FILENAMES[0]), info["text"])
                merged = import_repo_model(prepared, repo_model)
                info["differs"] = app_config_to_yaml(merged) != app_config_to_yaml(prepared)
            except ValueError as exc:
                info["error"] = str(exc)
        return info

    async def _repo_config_info(self, root: Path, prepared: AppConfig) -> dict[str, object]:
        """{state: found|absent|unreachable, text, path, ref, commit, fallback: deployed|None}.

        `ref` is what the file was read at: "main @ def5678", or "commit deploye abc1234" when the repository
        cannot be read without a clone (private or SSH) and `current/nodock.yml` stands in for it.
        """
        info: dict[str, object] = {
            "state": "absent", "text": "", "path": "", "ref": "", "commit": "", "fallback": None,
        }
        url = (prepared.source_url or "").strip()
        unreachable = not url
        if url:
            try:
                # The same probe as the creation page (one short cache): an empty answer means unreadable, not absent.
                repo = await inspect_remote_repo(url, prepared.source_branch, RUNTIME_MARKER_PATHS)
            except (GitRemoteError, OSError, ValueError):
                repo = None
                unreachable = True
            if repo is not None:
                found = next((filename for filename in CONFIG_FILENAMES if filename in repo.files), None)
                if found:
                    commit = await self._remote_head(url, repo.source_branch)
                    info.update(
                        state="found", text=repo.files[found], path=found, commit=commit,
                        ref=f"{repo.source_branch} @ {commit[:7]}" if commit else repo.source_branch,
                    )
                    return info
                unreachable = not repo.files
        if not unreachable:
            return info
        info["state"] = "unreachable"
        local = find_nodock_config(root / "current")
        if local is not None:
            deployed = await run_file_operation(self._deployed_commit_text, root)
            text = self._read_text_if_exists(local)
            if text:
                info.update(
                    text=text, path=local.name, commit=deployed, fallback="deployed",
                    ref=f"commit deploye {deployed[:7]}" if deployed else "commit deploye",
                )
        return info

    def _deployed_commit_text(self, root: Path) -> str:
        from nodock.services.deployed_state import read_deployed_commit

        try:
            return read_deployed_commit(root)[1] or ""
        except (OSError, ValueError):
            return ""

    async def _remote_head(self, url: str, branch: str) -> str:
        """Head commit of the remote branch, "" when it cannot be read quickly."""
        try:
            code, stdout, _ = await _run_git(
                ["ls-remote", "--", url, f"refs/heads/{branch}"], timeout=8.0, message="la lecture du depot",
                auth_url=url,
            )
        except (GitRemoteError, asyncio.TimeoutError, OSError):
            return ""
        first = stdout.decode("utf-8", errors="replace").split()
        return first[0] if code == 0 and first and re.fullmatch(r"[0-9a-f]{7,64}", first[0]) else ""

    async def api_global_env_value(
        self, key: str, _: object = Depends(require_login)
    ) -> dict[str, str]:
        """The value of one shared variable, fetched only when the user picks it in the Variables editor."""
        for entry in read_global_env(self.settings):
            if entry.key == key:
                return {"value": entry.value}
        raise HTTPException(status_code=404, detail="Variable partagee inconnue.")

    # ------------------------------------------------------------------ Variables editor

    async def app_env_expert_page(self, name: str, _: object = Depends(require_login)) -> RedirectResponse:
        return redirect(f"/apps/{name}/env/edit")

    async def app_tools_edit_page(self, name: str, _: object = Depends(require_login)) -> RedirectResponse:
        return redirect(f"/apps/{name}?tab=config#tools")

    async def app_env_edit_page(
        self,
        request: Request,
        name: str,
        add: str = "",
        next: str = "",
        reset_data: str = "",
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        settings: Settings = request.app.state.settings
        root = app_root(settings, app_row.name)
        active_config = self._display_app_config(settings, app_row)
        damaged: list[str] = []
        env_values = await run_file_operation(read_local_env_values, root, active_config, errors=damaged)
        error = f"{active_config.env_file}: lignes ignorees: {' '.join(damaged)}" if damaged else ""
        rows = [{"key": key, "value": value} for key, value in sorted(env_values.items()) if not is_reserved_env_key(key)]
        return await self._render_env_edit(
            request,
            db,
            app_row,
            active_config,
            rows=rows,
            add=[item.strip() for item in add.split(",") if item.strip()] if add != "all" else ["all"],
            next_deploy=next == "deploy",
            reset_data=_flag(reset_data),
            error=error,
        )

    async def app_env_edit_submit(
        self,
        request: Request,
        name: str,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ):
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        settings: Settings = request.app.state.settings
        form = await request.form()
        next_deploy = form.get("next") == "deploy" or _flag(form.get("next"))
        reset_data = _flag(form.get("reset_data"))
        root = app_root(settings, app_row.name)
        active_config = self._app_config(settings, app_row)
        keys = [str(item) for item in form.getlist("env_key")]
        values = [str(item) for item in form.getlist("env_value")]
        paste = str(form.get("env_paste") or "")
        rows, general_error = self._env_rows_from_post(keys, values, paste)
        if general_error or any(row.get("error") for row in rows):
            return await self._render_env_edit(
                request,
                db,
                app_row,
                active_config,
                rows=rows,
                paste=paste,
                next_deploy=next_deploy,
                reset_data=reset_data,
                error=general_error or "Corrige les lignes en rouge.",
                status_code=400,
            )
        # S4: a variable that is not a row any more is really deleted from the prepared env.
        await run_file_operation(
            write_local_env_values, root, active_config, {row["key"]: row["value"] for row in rows}
        )
        if str(form.get("action") or "save") == "deploy" or next_deploy:
            return redirect(_recap_url(name, reset_data))
        return redirect(f"/apps/{name}?tab=variables&env_status=saved")

    def _env_rows_from_post(self, keys: list[str], values: list[str], paste: str) -> tuple[list[dict], str]:
        """Validate the posted rows one by one (errors stay on their row), then merge the pasted .env text."""
        rows: list[dict] = []
        seen: set[str] = set()
        for index, raw_key in enumerate(keys):
            value = values[index] if index < len(values) else ""
            key = raw_key.strip()
            if not key and not value:
                continue
            row: dict = {"key": key, "value": value, "error": ""}
            if not key:
                row["error"] = "Une valeur n'a pas de nom."
            elif key == "PORT":
                row["error"] = "PORT est gere par NoDock. Change le port dans Configuration."
            elif is_reserved_env_key(key):
                row["error"] = f"{key} est fourni par NoDock : il ne peut pas etre remplace."
            else:
                try:
                    validate_env_key(key)
                except EnvParseError:
                    row["error"] = ENV_NAME_ERROR
                else:
                    if key in seen:
                        row["error"] = "Nom deja utilise."
                    seen.add(key)
            rows.append(row)
        general_error = ""
        if paste.strip():
            problems: list[str] = []
            try:
                pasted = parse_env_text(paste, errors=problems)
            except EnvParseError as exc:
                pasted, general_error = {}, f"Coller un fichier .env : {exc}"
            if problems:
                general_error = f"Coller un fichier .env : {' '.join(problems)}"
            if not general_error:
                by_key = {row["key"]: row for row in rows if not row["error"]}
                for key, value in pasted.items():
                    if key in by_key:
                        by_key[key]["value"] = value
                    else:
                        rows.append({"key": key, "value": value, "error": ""})
        return rows, general_error

    async def _render_env_edit(
        self,
        request: Request,
        db: AsyncSession,
        app_row: App,
        active_config: AppConfig,
        *,
        rows: list[dict],
        next_deploy: bool,
        reset_data: bool,
        add: list[str] | None = None,
        paste: str = "",
        error: str = "",
        status_code: int = 200,
    ) -> HTMLResponse:
        settings: Settings = request.app.state.settings
        root = app_root(settings, app_row.name)
        await self.sync_pm2_apps(settings, db, [app_row])
        state = await self.app_state(request, db, app_row)
        deployed = state["deployed"]
        deployed_env = (
            {key: value for key, value in deployed["env"].items() if not is_reserved_env_key(key)} if deployed else {}
        )
        present = {row["key"] for row in rows}
        suggestions = await run_file_operation(
            app_env_suggestions, root, {key: "" for key in present}, deploy_plans_dir(self.settings, root.name)
        )
        suggestions = dict(sorted(suggestions.items()))
        added: list[str] = []
        if add:
            wanted = list(suggestions) if add == ["all"] else add
            for key in wanted:
                if key in present:
                    added.append(key)
                elif key in suggestions:
                    rows.insert(0, {"key": key, "value": suggestions.pop(key), "error": "", "suggested": True})
                    present.add(key)
                    added.append(key)
                elif not is_reserved_env_key(key):
                    rows.insert(0, {"key": key, "value": "", "error": "", "suggested": False})
                    present.add(key)
                    added.append(key)
        for key in [item for item in suggestions if item in present]:
            suggestions.pop(key)
        focus_key = added[0] if added else ""
        for row in rows:
            row["secret"] = is_secret_key(row["key"])
            row["state"] = self._env_row_state(row["key"], row["value"], deployed_env, bool(deployed))
            row["focus"] = bool(focus_key) and row["key"] == focus_key
        return self.templates.TemplateResponse(
            request,
            "app_env_edit.html",
            self.page_context(
                request,
                app=app_row,
                state=state,
                active_config=active_config,
                env_rows=rows,
                env_suggestions=[{"key": key, "value": value} for key, value in suggestions.items()],
                deployed_keys=sorted(deployed_env),
                global_keys=[entry.key for entry in read_global_env(settings)],
                env_file=active_config.env_file,
                nodock_values=self._nodock_env_rows(root, app_row, state),
                paste_text=paste,
                recap_next=next_deploy,
                recap_reset=reset_data,
                recap_url=_recap_url(app_row.name, reset_data),
                back_url=f"/apps/{app_row.name}?tab=variables" if not next_deploy else _recap_url(app_row.name, reset_data),
                error=error,
            ),
            status_code=status_code,
        )

    def _env_row_state(self, key: str, value: str, deployed_env: dict[str, str], has_deployed: bool) -> str:
        """added / changed / unchanged against the deployed env ("" before the first deploy)."""
        if not has_deployed or not key:
            return ""
        if key not in deployed_env:
            return "added"
        return "unchanged" if deployed_env[key] == value else "changed"

    def _nodock_env_rows(self, root: Path, app_row: App, state: dict[str, object]) -> list[dict[str, object]]:
        """"Variables fournies par NoDock": the deployed values (prepared ones, marked, before any deploy)."""
        prepared = state["prepared_config"]
        deployed = state["deployed"]
        config = deployed["config"] if deployed else prepared
        port = config.port
        values = nodock_runtime_env(
            app_name=app_row.name,
            root=root,
            current=root / "current",
            logs=root / "logs",
            port=port,
            runtime_type=config.runtime_type if config.runtime_type != "auto" else app_row.runtime_type,
            runtime_version=config.runtime_version,
        )
        rows: list[dict[str, object]] = []
        for key in sorted(RESERVED_RUNTIME_KEYS):
            if key not in values and key != "PORT":
                continue
            row: dict[str, object] = {"key": key, "value": values.get(key, ""), "pending": "", "hint": ""}
            if key == "PORT":
                if not values.get("PORT"):
                    row["value"] = "attribue au premier deploy"
                elif deployed and prepared.port and prepared.port != port:
                    row["pending"] = str(prepared.port)
            if key == "NODOCK_APP_DATA":
                row["hint"] = "Ecris ici les fichiers a garder entre les deploys."
            rows.append(row)
        return rows

    # ------------------------------------------------------------------ shared helpers

    async def _parse_local_app_config_text(
        self,
        settings: Settings,
        db: AsyncSession,
        app_row: App,
        raw_config: str,
    ) -> tuple[AppConfig, tuple[str, ...]]:
        if not raw_config.strip():
            raise ValueError("La configuration ne peut pas etre vide.")
        root = app_root(settings, app_row.name)
        active_config, warnings = parse_app_config_document(app_config_path(root), raw_config)
        active_config = self._app_config_with_app_identity(root, app_row, active_config)
        active_config = await self._normalize_app_config_port(settings, db, app_row, active_config)
        return active_config, warnings

    def _app_config_with_app_identity(self, root: Path, app_row: App, config: AppConfig) -> AppConfig:
        return replace(
            config,
            path=app_config_path(root),
            name=app_row.name,
            display_name=config.display_name or app_row.display_name or app_row.name,
            source_type=app_row.source_type or "git",
            source_url=config.source_url or app_row.source_url,
            source_branch=config.source_branch if config.source_url else app_row.source_branch or "main",
        )

    def _validate_app_config_choices(self, config: AppConfig) -> None:
        """Validate the choices typed in the creation form (YAML input is validated by its parser)."""

        runtime_type = config.runtime_type or "auto"
        if runtime_type not in RUNTIME_TYPES:
            raise ValueError(f"runtime.type invalide: {runtime_type}.")
        if config.package_manager and config.package_manager not in PACKAGE_MANAGERS:
            raise ValueError(f"runtime.package_manager invalide: {config.package_manager}.")

    async def _normalize_app_config_port(
        self,
        settings: Settings,
        db: AsyncSession,
        app_row: App,
        config: AppConfig,
    ) -> AppConfig:
        await self._validate_subdomain_available(db, app_row.name, config.subdomain)
        if config.port is None:
            return config
        requested_port = await parse_requested_port(str(config.port), settings, db, exclude_app_id=app_row.id)
        return replace(config, port=requested_port)

    def _env_status_message(self, env_status: str) -> str | None:
        return SAVED_FOR_NEXT_DEPLOY if env_status == "saved" else None

    def _settings_status_message(self, settings_status: str) -> str | None:
        if settings_status == "address_saved":
            return ADDRESS_SAVED
        if settings_status == "saved":
            return SAVED_FOR_NEXT_DEPLOY
        return None

    # ------------------------------------------------------------------ tab builders

    async def _config_tab_context(
        self, request: Request, db: AsyncSession, app_row: App, state: dict[str, object]
    ) -> dict[str, object]:
        """Configuration tab: the prepared form, the address card and the repo nodock.yml card.

        Keys are private to `_config.html`. `recap_next` / `recap_reset` carry `next=deploy` and `reset_data`.
        """
        settings: Settings = request.app.state.settings
        query = request.query_params
        root: Path = state["root"]
        prepared: AppConfig = state["prepared_config"]
        deployed = state["deployed"]
        override = getattr(request.state, "config_form", None)
        form_values = override["values"] if override else self._settings_form_values(prepared)
        runtime_type = str(form_values["runtime_type"])
        pending = state["pending"]
        changes: dict[str, str] = {}
        if not pending["first_deploy"]:
            changes = {key: deployed_value for key, _label, deployed_value, _prepared in pending["config_changes"]}
        python_versions = await self._installed_python_versions(db)
        node_versions = await self._installed_node_versions(db)
        runtime_versions = {
            "python": self._version_choices("Python", python_versions),
            "node": self._version_choices("Node", node_versions),
        }
        version_runtime = "node" if runtime_type == "node" else "python"
        wanted_version = str(form_values["runtime_version"])
        installed_values = {item["value"] for item in runtime_versions[version_runtime]["options"]}
        current_dir = root / "current"
        detected: dict[str, object] = {}
        if current_dir.is_dir():
            try:
                detected = await run_file_operation(
                    detect_runtime, current_dir, use_repo_config=False,
                    runtime_type=runtime_type if runtime_type != "auto" else None,
                )
            except (OSError, ValueError):
                detected = {}
        try:
            kept_count = len(app_kept_paths(root, prepared))
        except (OSError, ValueError, KeyError, TypeError):
            kept_count = len(prepared.persistent_paths)
        instance_config = read_instance_config(settings)
        public_url, direct_url = self.app_links(
            instance_config, request.url.hostname or "127.0.0.1", app_row, state
        )
        next_deploy = override["next"] if override else query.get("next") == "deploy"
        reset_data = override["reset"] if override else query.get("reset_data") == "1"
        return {
            "form": form_values,
            "form_error": override["error"] if override else "",
            "changes": changes,
            "runtimes": RUNTIME_CHOICES,
            "run_modes": RUN_MODE_CHOICES,
            "runtime_versions": runtime_versions,
            "version_runtime": version_runtime,
            "version_label": {"node": "Version Node", "python": "Version Python"}.get(
                runtime_type if runtime_type in {"node", "python"} else "", "Version"
            ),
            "version_missing": bool(wanted_version) and wanted_version not in installed_values,
            "package_managers": {
                "auto": list(PACKAGE_MANAGERS),
                **{key: sorted(value, key=PACKAGE_MANAGERS.index) for key, value in PACKAGE_MANAGERS_BY_RUNTIME.items()},
            },
            "detected": detected,
            "deployed_port": deployed["config"].port if deployed else None,
            "kept_count": kept_count,
            "recap_next": next_deploy,
            "recap_reset": reset_data,
            "recap_url": _recap_url(app_row.name, reset_data),
            "settings_message": self._settings_status_message(query.get("settings_status", "")),
            "settings_error": query.get("settings_error", ""),
            "subdomain_default": app_subdomain(app_row.name),
            "has_url_template": bool(instance_config.app_url_template.strip()),
            "address_links": {"public": public_url, "direct": direct_url},
            "subdomain": prepared.subdomain or "",
            "display_name_value": prepared.display_name or app_row.name,
            "repo_config_url": f"/api/v1/apps/{app_row.name}/repo-config",
            "latest_snapshot": await self.latest_snapshot(db, app_row.id),
            "tools": await self._tools_card_context(state, form_values),
        }

    def _version_choices(self, label: str, versions) -> dict[str, object]:
        """Options of the version select for one language: the installed versions and the Auto wording."""
        options = [
            {"value": item.version, "label": f"{label} {item.version}" + (" - defaut" if item.is_default else "")}
            for item in versions
        ]
        default = next((item.version for item in versions if item.is_default), versions[0].version if versions else "")
        auto = (
            f"Auto - defaut NoDock ({label} {default})" if default else "Auto - installee automatiquement au deploy"
        )
        return {"options": options, "auto": auto}

    async def _variables_tab_context(
        self, request: Request, db: AsyncSession, app_row: App, state: dict[str, object]
    ) -> dict[str, object]:
        """Variables tab: prepared values against the deployed ones. Keys are private to `_variables.html`."""
        root: Path = state["root"]
        prepared: AppConfig = state["prepared_config"]
        prepared_env = {key: value for key, value in state["prepared_env"].items() if not is_reserved_env_key(key)}
        deployed = state["deployed"]
        deployed_env = (
            {key: value for key, value in deployed["env"].items() if not is_reserved_env_key(key)} if deployed else {}
        )
        rows = [
            {
                "key": key,
                "value": value,
                "state": self._env_row_state(key, value, deployed_env, bool(deployed)) or "",
            }
            for key, value in prepared_env.items()
        ]
        rows += [{"key": key, "value": "", "state": "removed"} for key in deployed_env if key not in prepared_env]
        rows.sort(key=lambda row: (row["state"] in {"", "unchanged"}, row["key"]))
        counts = {name: len([row for row in rows if row["state"] == name]) for name in ("added", "changed", "removed")}
        suggestions = await run_file_operation(
            app_env_suggestions, root, prepared_env, deploy_plans_dir(self.settings, root.name)
        )
        return {
            "rows": rows,
            "counts": counts,
            "prepared_count": len(prepared_env),
            "deployed_count": len(deployed_env),
            "suggestions": sorted(suggestions.items()),
            "env_file_path": local_env_path(root, prepared),
            "nodock_values": self._nodock_env_rows(root, app_row, state),
            "env_message": self._env_status_message(request.query_params.get("env_status", "")),
        }


ROUTES = (
    ('/apps/{name}/address', 'update_app_address', {'methods': ['POST']}),
    ('/apps/{name}/config/edit', 'app_config_edit_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/api/v1/apps/{name}/config/validate', 'api_validate_app_config_yaml', {'methods': ['POST']}),
    ('/api/v1/apps/{name}/repo-config', 'api_app_repo_config', {'methods': ['GET']}),
    ('/api/v1/global-env/{key}', 'api_global_env_value', {'methods': ['GET']}),
    ('/apps/{name}/config/edit', 'app_config_edit_submit', {'methods': ['POST']}),
    ('/apps/{name}/env/expert', 'app_env_expert_page', {'methods': ['GET']}),
    ('/apps/{name}/env/edit', 'app_env_edit_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/apps/{name}/env/edit', 'app_env_edit_submit', {'methods': ['POST']}),
    ('/apps/{name}/tools/edit', 'app_tools_edit_page', {'methods': ['GET']}),
    ('/apps/{name}/settings', 'update_app_settings', {'methods': ['POST']}),
)
