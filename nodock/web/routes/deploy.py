"""Deploy flow: the recap page (the only deploy door, SPEC S8), its confirmation and the Git status."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.models import App
from nodock.security import redirect, require_csrf, require_login
from nodock.services.app_config import AppConfig
from nodock.services.app_env import local_env_path, read_local_env_values
from nodock.services.app_state import env_example_suggestions, repo_config_changes
from nodock.services.aqua_registry import cached_registry_names
from nodock.services.deploy import DeployService
from nodock.services.deploy_plan import DeployPlan, DeployPlanService
from nodock.services.deploy_preflight import DeployPreflight, PreflightIssue, run_deploy_preflight, runtime_preflight
from nodock.services.deployed_state import read_deployed_commit
from nodock.services.detection import with_static_start
from nodock.services.file_browser import data_usage
from nodock.services.file_io import run_file_operation
from nodock.services.git_remote import GitRemoteError, normalize_branch
from nodock.services.git_status import GitStatusCache, RemoteHead, commits_between, git_status_payload, remote_updates
from nodock.services.git_updates import commit_details
from nodock.services.jobs import JobRunner, redact_text
from nodock.services.lifecycle import default_install_command
from nodock.services.paths import app_root
from nodock.services.tool_view import tool_changes_view, unknown_package_messages
from nodock.web.context import WebContext, get_db
from nodock.web.labels import localtime

PLAN_ERRORS = (RuntimeError, OSError, ValueError, GitRemoteError)
# The plan is always built and checked with these: the reset choice is a checkbox of the confirm form.
PLAN_TRIGGER = "manual"
TRUE_VALUES = {"1", "true", "yes", "on"}
RUNTIME_NAMES = {"python": "Python", "node": "Node", "static": "Site statique"}
# Display labels of the config fields compared by app_state.pending_changes (vocabulary of BLUEPRINT 1.2).
CONFIG_LABELS = {
    "runtime_type": "Langage",
    "runtime_version": "Version",
    "migrate_command": "Commande avant demarrage",
    "start_processes": "Processus supplementaires",
    "tool_packages": "Outils a installer (aqua)",
    "system_tools": "Outils du systeme",
}
COMMAND_LABELS = {"install": "installation", "build": "build", "migrate": "avant demarrage", "start": "demarrage"}
ISSUE_TARGETS = {
    "install": "Commande d'installation",
    "build": "Commande de build",
    "migrate": "Commande avant demarrage",
    "start": "Commande de demarrage",
    "settings_files": "Fichiers conserves",
    "storage.paths": "Fichiers conserves",
    "tools.system": "Outils du systeme",
    "tools.packages": "Outils",
    "Static": "Site statique",
    "Runtime Python": "Python",
    "Runtime Node": "Node",
    "Source Git": "Depot Git",
}


def _flag(value: object) -> bool:
    return str(value or "").strip().lower() in TRUE_VALUES


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def prepared_hash(config: AppConfig, root: Path) -> str:
    """sha256 of the prepared nodock.yml and env file bytes: proves the recap still shows them."""
    digest = hashlib.sha256()
    for path in (config.path, local_env_path(root, config)):
        try:
            digest.update(path.read_bytes())
        except FileNotFoundError:
            digest.update(b"<absent>")
        digest.update(b"\0")
    return digest.hexdigest()


def _path_size(path: Path) -> int | None:
    try:
        if path.is_symlink() or not path.exists():
            return None
        if path.is_dir():
            return int(data_usage(path)["bytes"])
        return path.stat().st_size
    except OSError:
        return None


def _kept_rows(root: Path, deployed_paths: tuple[str, ...], prepared_paths: tuple[str, ...]) -> list[dict[str, object]]:
    rows = []
    for path in sorted(set(deployed_paths) | set(prepared_paths)):
        rows.append({
            "path": path,
            "size": _path_size(root / "data" / path),
            "state": "conserve" if path in deployed_paths else "au prochain deploy",
        })
    return rows


class DeployRoutes(WebContext):
    # ---- Git status (read-only, ls-remote only) -------------------------------------------------

    def _git_status_cache(self) -> GitStatusCache:
        cache = self.__dict__.get("_git_status")
        if cache is None:
            cache = self.__dict__["_git_status"] = GitStatusCache()
        return cache

    def cached_git_status(self, app_name: str) -> dict[str, object] | None:
        """Last known Git status of an app (no network), or None when it was never checked."""
        head = self._git_status_cache().get(app_name)
        if head is None:
            return None
        _, deployed = read_deployed_commit(app_root(self.settings, app_name))
        return git_status_payload(head, deployed)

    async def _branch_head(
        self, name: str, refresh: str, db: AsyncSession,
    ) -> tuple[AppConfig, RemoteHead, dict[str, object]]:
        """(displayed config, remote head, git-status answer) of an app; 404 for an unknown app."""
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        config = self._display_app_config(self.settings, app_row)
        head = await self._git_status_cache().check(name, config.source_url, config.source_branch, refresh=_flag(refresh))
        _, deployed = await run_file_operation(read_deployed_commit, app_root(self.settings, name))
        return config, head, git_status_payload(head, deployed) or {}

    async def api_git_status(
        self, request: Request, name: str, refresh: str = "", _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ) -> dict[str, object]:
        return (await self._branch_head(name, refresh, db))[2]

    async def api_updates(
        self, request: Request, name: str, refresh: str = "", _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ) -> dict[str, object]:
        """The git-status answer plus, when the branch moved, the new commits (subject, author, date) for the Apercu."""
        config, head, payload = await self._branch_head(name, refresh, db)
        payload["checked_at_label"] = localtime(head.checked_at, "time")
        if payload.get("state") == "new_commit":
            payload.update(await self._new_commits(name, config, head, str(payload["deployed_commit"])))
        return payload

    async def _new_commits(self, name: str, config: AppConfig, head: RemoteHead, deployed: str) -> dict[str, object]:
        # One throwaway clone per (deployed, remote head): the answer only changes when one of them does.
        cache = self.__dict__.setdefault("_new_commits_cache", {})
        key = (deployed, head.commit)
        if name in cache and cache[name][0] == key:
            return cache[name][1]
        try:
            history = await remote_updates(config.source_url, head.branch, deployed)
        except (GitRemoteError, ValueError, OSError):
            return {"count": None, "commits": [], "more": 0, "rewritten": False, "config_changed": False}
        result = {
            "count": history["count"], "more": history["more"], "rewritten": history["rewritten"],
            "config_changed": history.get("config_changed", False),
            "commits": [{**item, "date_label": localtime(item.get("date"))} for item in history["commits"]],
        }
        cache[name] = (key, result)
        return result

    # ---- Recap -------------------------------------------------------------------------------

    async def deploy_recap_page(
        self, request: Request, name: str, reset_data: str = "", stale: str = "",
        _: object = Depends(require_login), db: AsyncSession = Depends(get_db),
    ):
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        config = self._app_config(self.settings, app_row)
        await self.sync_pm2_apps(self.settings, db, [app_row])
        state = await self.app_state(request, db, app_row)
        reset = _flag(reset_data)
        plan = await self._recap_plan(app_row, config, state, reset)
        return self.templates.TemplateResponse(
            request,
            "deploy_preview.html",
            self.page_context(
                request, app=app_row, state=state, plan=plan, reset_data=reset, stale=_flag(stale),
            ),
        )

    async def _recap_plan(
        self, app_row: App, config: AppConfig, state: dict[str, object], reset_data: bool,
    ) -> dict[str, object]:
        root = app_root(self.settings, app_row.name)
        deployed = state.get("deployed")
        pending = state["pending"]
        first_deploy = deployed is None
        plan: dict[str, object] = {
            "ok": False, "error": "", "token": "", "prepared_hash": "", "first_deploy": first_deploy,
            "branch": "", "target": None, "commits": [], "commits_count": 0, "commits_more": 0,
            "shallow": False, "history_rewritten": False, "commands": [],
            "preflight": {"errors": [], "warnings": [], "infos": [], "blocking": True},
            "missing_suggested": [], "empty_keys": [], "config_rows": [], "first_config": [], "tool_changes": [],
            "env_rows": [], "env_unchanged": [], "env_keys": [], "kept": [], "data_bytes": 0, "data_files": 0,
            "verdict": "", "repo_config_changes": [],
        }
        plan["prepared_hash"] = await run_file_operation(prepared_hash, config, root)
        usage = await run_file_operation(data_usage, root / "data") if (root / "data").is_dir() else {"bytes": 0, "files": 0}
        plan["data_bytes"], plan["data_files"] = usage["bytes"], usage["files"]
        deployed_paths = tuple(deployed["config"].persistent_paths) if deployed else ()
        plan["kept"] = await run_file_operation(_kept_rows, root, deployed_paths, tuple(config.persistent_paths))
        plan["config_rows"] = [
            {"key": key, "label": CONFIG_LABELS.get(key, label), "deployed": before, "next": after}
            for key, label, before, after in pending["config_changes"]
            if key != "tool_packages"  # listed by the Outils card of the recap
        ]
        plan["tool_changes"] = tool_changes_view(config.tool_packages, deployed["config"].tool_packages if deployed else None)
        try:
            env = await run_file_operation(read_local_env_values, root, config)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            plan["error"] = f"Variables du prochain deploy illisibles : {redact_text(str(exc))}"
            return plan
        plan["empty_keys"] = sorted(key for key, value in env.items() if not str(value).strip())
        if first_deploy:
            plan["env_keys"] = sorted(env)
        else:
            rows = [{"key": key, "state": "added"} for key in pending["env_added"]]
            rows += [{"key": key, "state": "changed"} for key in pending["env_changed"]]
            rows += [{"key": key, "state": "removed"} for key in pending["env_removed"]]
            plan["env_rows"] = sorted(rows, key=lambda row: row["key"])
            touched = {row["key"] for row in rows}
            plan["env_unchanged"] = sorted(key for key in env if key not in touched)

        plans: DeployPlanService = self.app.state.deploy_plans
        try:
            frozen = await plans.build(with_static_start(config), env, trigger=PLAN_TRIGGER)
        except PLAN_ERRORS as exc:
            plan["error"] = redact_text(str(exc)) or type(exc).__name__
            plan["commands"] = self._command_rows(config, config, root / "current")
            return plan
        self._remember_head(app_row.name, config, frozen)
        plan.update(ok=True, token=frozen.token, branch=frozen.config.source_branch or "")
        log_path = frozen.directory / "prepare.log"
        try:
            details = await commit_details(frozen.checkout, frozen.commit_hash, log_path=log_path)
        except PLAN_ERRORS:
            details = {}
        plan["target"] = {
            "hash": frozen.commit_hash, "short": frozen.commit_hash[:7], "subject": details.get("subject", ""),
            "author": details.get("author", ""), "date": details.get("date", ""),
        }
        deployed_commit = deployed.get("commit_hash") if deployed else None
        if deployed_commit and deployed_commit != frozen.commit_hash:
            history = await commits_between(
                frozen.checkout, deployed_commit, frozen.commit_hash, branch=plan["branch"],
                auth_url=frozen.config.source_url,
            )
            plan.update(
                commits=history["commits"], commits_count=history["count"], commits_more=history["more"],
                shallow=history["shallow"], history_rewritten=history["rewritten"],
            )
        if not first_deploy:
            # The local nodock.yml is what gets deployed; a repository nodock.yml changed since is only signalled.
            plan["repo_config_changes"] = await run_file_operation(
                repo_config_changes, config, frozen.checkout, root / "current",
            )
        plan["commands"] = self._command_rows(config, frozen.config, frozen.checkout)
        plan["missing_suggested"] = sorted(env_example_suggestions(frozen.checkout, env))
        if first_deploy:
            plan["first_config"] = self._first_config_rows(config, frozen.config)
        preflight = await self._recap_preflight(frozen.config, root, frozen.checkout)
        plan["preflight"] = self._preflight_view(app_row.name, preflight, reset_data)
        plan["verdict"] = self._verdict(plan, deployed_commit, pending["pending_count"])
        return plan

    def _remember_head(self, app_name: str, config: AppConfig, frozen: DeployPlan) -> None:
        """The plan just read the branch head: the Git status can reuse it."""
        head = RemoteHead(
            branch=frozen.config.source_branch or "", commit=frozen.commit_hash, error=None,
            checked_at=datetime.now(tz=timezone.utc),
        )
        self._git_status_cache().store(
            app_name, ((config.source_url or "").strip(), normalize_branch(config.source_branch)), head,
        )

    def _effective_commands(self, config: AppConfig, current: Path) -> list[dict[str, str]]:
        """Commands as the deploy will run them (the plan already resolved the python start command)."""
        commands = [
            {"label": "install", "command": default_install_command(config, current)},
            {"label": "build", "command": config.build_command or ""},
            {"label": "migrate", "command": config.migrate_command or ""},
            {"label": "start", "command": config.start_command or ""},
        ]
        commands.extend(
            {"label": f"start:{process.name}", "command": process.command}
            for process in config.start_processes
            if process.command.strip()
        )
        return commands

    def _command_rows(self, prepared: AppConfig, effective: AppConfig, current: Path) -> list[dict[str, object]]:
        explicit = {
            "install": prepared.install_command, "build": prepared.build_command,
            "migrate": prepared.migrate_command, "start": prepared.start_command,
        }
        rows = []
        for item in self._effective_commands(effective, current):
            label = item["label"]
            name = COMMAND_LABELS.get(label) or f"processus {label.split(':', 1)[1]}"
            detected = bool(item["command"]) and label in explicit and not (explicit[label] or "").strip()
            rows.append({"label": name, "command": item["command"], "detected": detected})
        return rows

    def _first_config_rows(self, prepared: AppConfig, frozen: AppConfig) -> list[dict[str, str]]:
        runtime = RUNTIME_NAMES.get(frozen.runtime_type or "", frozen.runtime_type or "auto")
        if prepared.runtime_type in (None, "", "auto"):
            runtime = f"{runtime} (detecte)"
        if frozen.runtime_version:
            runtime = f"{runtime} {frozen.runtime_version}"
        return [
            {"label": "Langage", "value": runtime},
            {"label": "Commande de demarrage", "value": frozen.start_command or "aucune"},
            {"label": "Port", "value": str(prepared.port) if prepared.port else "automatique"},
            {"label": "Branche", "value": frozen.source_branch or "auto"},
        ]

    async def _recap_preflight(self, config: AppConfig, root: Path, checkout: Path) -> DeployPreflight:
        result = run_deploy_preflight(
            config=config, root=root, current=checkout, commands=self._effective_commands(config, checkout),
        )
        result = result.adding(await runtime_preflight(self.session_factory, config.runtime_type, config.runtime_version))
        # A warning, never blocking: the registry list is only known once it was fetched at least once.
        registry = await run_file_operation(cached_registry_names, self.settings) if config.tool_packages else ()
        for message in unknown_package_messages(config.tool_packages, registry):
            result = result.adding(PreflightIssue("warning", "tools.packages", message))
        return result

    def _fix_url(self, name: str, issue: PreflightIssue, reset_data: bool) -> str:
        """"Corriger" link of a preflight issue (BLUEPRINT 3.3)."""
        if issue.target in {"Runtime Python", "Runtime Node"}:
            return "/settings/runtimes"
        query = urlencode({"tab": "config", "next": "deploy", **({"reset_data": "1"} if reset_data else {})})
        anchor = {"start": "#start", "port": "#port", "Source Git": "#source", "source": "#source"}.get(issue.target, "")
        if issue.target.startswith("start:"):
            anchor = "#start"
        return f"/apps/{name}?{query}{anchor}"

    def _preflight_view(self, name: str, preflight: DeployPreflight, reset_data: bool) -> dict[str, object]:
        def view(issue: PreflightIssue, with_fix: bool) -> dict[str, str]:
            target = ISSUE_TARGETS.get(issue.target)
            if target is None and issue.target.startswith("start:"):
                target = f"Processus {issue.target.split(':', 1)[1]}"
            target = target or issue.target
            # A message that already names its subject is shown alone.
            text = issue.message if issue.message.startswith(target) else f"{target} : {issue.message}"
            return {"text": text, "fix_url": self._fix_url(name, issue, reset_data) if with_fix else ""}

        return {
            "errors": [view(issue, True) for issue in preflight.errors],
            "warnings": [view(issue, False) for issue in preflight.warnings],
            "infos": [{"text": issue.message, "fix_url": ""} for issue in preflight.infos],
            "blocking": preflight.blocking,
        }

    def _verdict(self, plan: dict[str, object], deployed_commit: str | None, pending_count: int) -> str:
        target = plan["target"] or {}
        if plan["first_deploy"]:
            subject = f' "{target["subject"]}"' if target.get("subject") else ""
            return f"Premier deploy de {plan['branch']}, commit {target.get('short', '')}{subject}."
        changes = _plural(pending_count, "modification en attente", "modifications en attente")
        if deployed_commit == target.get("hash"):
            if pending_count:
                return f"Meme code (commit {target['short']}) : ce deploy applique {changes}."
            return "Rien n'a change depuis le dernier deploy. Deployer reinstalle la meme version (utile apres un probleme)."
        count = plan["commits_count"]
        if isinstance(count, int) and count > 0:
            code = f"installe {_plural(count, 'nouveau commit', 'nouveaux commits')}"
        elif plan["history_rewritten"]:
            code = f"remplace le code par le commit {target.get('short', '')}"
        else:
            code = "installe le nouveau code de la branche"
        return f"Ce deploy {code} et applique {changes}." if pending_count else f"Ce deploy {code}."

    # ---- Confirmation ------------------------------------------------------------------------

    def _recap_url(self, name: str, *, reset_data: bool = False, **extra: str) -> str:
        query = {**({"reset_data": "1"} if reset_data else {}), **{key: value for key, value in extra.items() if value}}
        return f"/apps/{name}/deploy" + (f"?{urlencode(query)}" if query else "")

    async def deploy_submit(
        self, request: Request, name: str, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        """Queue the deploy of the plan the recap showed; anything that changed since sends back to it."""
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        form = await request.form()
        reset_data = _flag(form.get("reset_data"))
        stale_url = self._recap_url(name, reset_data=reset_data, stale="1")
        config = self._app_config(self.settings, app_row)
        root = app_root(self.settings, app_row.name)
        expected_hash = str(form.get("prepared_hash") or "")
        if not expected_hash or expected_hash != await run_file_operation(prepared_hash, config, root):
            return redirect(stale_url)
        plans: DeployPlanService = request.app.state.deploy_plans
        try:
            values = await run_file_operation(read_local_env_values, root, config)
            frozen = plans.load(
                with_static_start(config), values, str(form.get("plan_token") or ""), trigger=PLAN_TRIGGER, reset_data=False,
            )
        except PLAN_ERRORS:
            return redirect(stale_url)
        preflight = await self._recap_preflight(frozen.config, root, frozen.checkout)
        if preflight.blocking:
            return redirect(self._recap_url(name, reset_data=reset_data))
        try:
            plans.claim(frozen)
        except ValueError:
            return redirect(stale_url)
        deployed_present, _ = await run_file_operation(read_deployed_commit, root)
        first_deploy = not deployed_present
        trigger = "manual-clean-data" if reset_data else "manual"
        deploy_service: DeployService = request.app.state.deploy_service
        runner: JobRunner = request.app.state.job_runner
        await runner.cancel_queued_for_app(app_row.id)
        job = await runner.enqueue(
            kind="deploy",
            title=self._deploy_title(name, first_deploy=first_deploy, reset_data=reset_data),
            related_app_id=app_row.id,
            work=lambda _job_id, log_path: deploy_service.deploy_app(
                app_row.id, log_path, plan=frozen, trigger=trigger, reset_data=reset_data,
            ),
            # A job cancelled before it starts would otherwise leave its claimed clone behind.
            on_skip=lambda: plans.remove(frozen),
        )
        self._git_status_cache().forget(name)
        self.invalidate_pm2_cache()
        return redirect(f"/jobs/{job.id}")

    def _deploy_title(self, name: str, *, first_deploy: bool, reset_data: bool) -> str:
        if first_deploy:
            return f"Premier deploy de {name}"
        return f"Deploy de {name} (donnees effacees)" if reset_data else f"Deploy de {name}"

    # ---- Old URLs (BLUEPRINT 3.4) ------------------------------------------------------------

    async def old_deploy_preview(
        self, name: str, trigger: str = "", reset_data: str = "", _: object = Depends(require_login),
    ) -> RedirectResponse:
        return redirect(self._recap_url(name, reset_data=trigger == "manual-clean-data" or _flag(reset_data)))

    async def old_deploy_commands(self, name: str, _: object = Depends(require_login)) -> RedirectResponse:
        return redirect(f"/apps/{name}?tab=config#start")


ROUTES = (
    ('/api/v1/apps/{name}/git-status', 'api_git_status', {'methods': ['GET']}),
    ('/api/v1/apps/{name}/updates', 'api_updates', {'methods': ['GET']}),
    ('/apps/{name}/deploy', 'deploy_recap_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/apps/{name}/deploy', 'deploy_submit', {'methods': ['POST']}),
    ('/apps/{name}/deploy/preview', 'old_deploy_preview', {'methods': ['GET']}),
    ('/apps/{name}/deploy/commands', 'old_deploy_commands', {'methods': ['GET']}),
)
