"""App creation: the new-app page, its submit, and the read-only probes it calls (Git, versions, aqua)."""

from __future__ import annotations

from urllib.parse import quote_plus

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import Settings
from nodock.models import App
from nodock.security import redirect, require_csrf, require_login
from nodock.services.env_vars import EnvParseError
from nodock.services.nodock_config import NodockConfigError
from nodock.services.app_config import (
    AppConfig,
    app_config_from_app,
    app_config_path,
    sync_app_cache_from_config,
    write_app_config,
)
from nodock.services.aqua_registry import suggest_aqua_packages
from nodock.services.detection import PACKAGE_MANAGERS_BY_RUNTIME, static_start_command
from nodock.services.git_remote import (
    GitRemoteError,
    inspect_git_branches,
    resolve_branch,
    validate_branch,
    validate_git_url,
)
from nodock.services.instance_config import normalize_subdomain, read_instance_config
from nodock.services.jobs import redact_text
from nodock.services.node_runtimes import fetch_available_node_versions, normalize_node_version
from nodock.services.paths import app_root, validate_slug
from nodock.services.ports import PortError, parse_requested_port
from nodock.services.run_mode import CRON, RUN_MODE_CHOICES, normalize_run_mode, run_mode_problem, validate_cron
from nodock.services.runtimes import fetch_available_versions
from nodock.web.context import WebContext, get_db
from nodock.web.repository import (
    _inspect_git_nodock_config,
    _inspect_git_runtime,
    _preload_remote_config_for_new_app,
)


class NewAppInputError(ValueError):
    """The new app cannot be created from what was submitted (shown to the user as a 400)."""


class AppCreateRoutes(WebContext):
    async def new_app_page(
        self,
        request: Request,
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        return await self._render_new_app(request, db, {})

    async def _render_new_app_error(
        self,
        request: Request,
        db: AsyncSession,
        form_values: dict[str, object],
        message: str,
        status_code: int = 400,
    ):
        """The one place that re-renders the page with what was submitted and a form error."""
        return await self._render_new_app(request, db, form_values, error=message, status_code=status_code)

    async def _render_new_app(
        self,
        request: Request,
        db: AsyncSession,
        form_values: dict[str, object],
        *,
        error: str | None = None,
        status_code: int = 200,
    ):
        settings: Settings = request.app.state.settings
        return self.templates.TemplateResponse(
            request,
            "app_new.html",
            self.page_context(
                request,
                versions=await self._installed_python_versions(db),
                node_versions=await self._installed_node_versions(db),
                error=error,
                form=form_values,
                static_start_command=static_start_command(),
                run_mode_choices=RUN_MODE_CHOICES,
                instance_config=read_instance_config(settings),
            ),
            status_code=status_code,
        )

    async def create_app(
        self,
        request: Request,
        _: None = Depends(require_csrf),
        name: str = Form(...),
        source_url: str = Form(...),
        source_branch: str = Form(""),
        runtime_type: str = Form("auto"),
        runtime_version: str = Form(""),
        package_manager: str = Form(""),
        port: str = Form(""),
        subdomain: str = Form(""),
        install_command: str = Form(""),
        build_command: str = Form(""),
        migrate_command: str = Form(""),
        start_command: str = Form(""),
        run_mode: str = Form(""),
        cron: str = Form(""),
        after: str = Form("recap"),
        ignore_repo_port: str = Form(""),
        db: AsyncSession = Depends(get_db),
    ):
        form = await request.form()
        start_processes = self._start_processes_from_form(form)
        form_values = {
            "name": name,
            "source_url": source_url,
            "source_branch": source_branch,
            "runtime_type": runtime_type,
            "runtime_version": runtime_version,
            "package_manager": package_manager,
            "port": port,
            "subdomain": subdomain,
            "install_command": install_command,
            "build_command": build_command,
            "migrate_command": migrate_command,
            "start_command": start_command,
            "run_mode": run_mode,
            "cron": cron,
            "start_processes": start_processes,
            "after": after,
            "ignore_repo_port": bool(ignore_repo_port.strip()),
        }

        async def reject(message: str, status_code: int = 400):
            return await self._render_new_app_error(request, db, form_values, message, status_code)

        try:
            slug = validate_slug(name)
        except ValueError as exc:
            return await reject(str(exc))
        existing = (await db.execute(select(App).where(App.name == slug))).scalar_one_or_none()
        if existing:
            return await reject("Une app avec ce nom existe deja.")

        action_settings: Settings = request.app.state.settings
        app_path = app_root(action_settings, slug)
        if app_path.exists():
            return await reject("Ce dossier existe deja sur le serveur. Choisis un autre nom pour conserver ses donnees.")

        try:
            source_url = validate_git_url(source_url)
            explicit_branch = await validate_branch(source_branch)
            requested_port = await parse_requested_port(port, action_settings, db)
            alias = normalize_subdomain(subdomain)
            await self._validate_subdomain_available(db, slug, alias)
            if runtime_type == "node":
                runtime_version = normalize_node_version(runtime_version) or ""
            package_manager = package_manager.strip()
            if package_manager not in PACKAGE_MANAGERS_BY_RUNTIME.get(runtime_type, {package_manager}):
                package_manager = ""  # left over from another runtime (for example after switching Node -> Python)
            form_values["package_manager"] = package_manager
            if run_mode.strip():
                mode = normalize_run_mode(run_mode)
                if mode is None:
                    raise ValueError(f"Type d'execution invalide : {run_mode.strip()}.")
                cron_text = cron.strip() if mode == CRON else ""
                problem = run_mode_problem(mode, cron_text or None, runtime_type)
                if problem:
                    raise ValueError(problem)
                form_values["run_mode"], form_values["cron"] = mode, validate_cron(cron_text) if cron_text else ""
            self._validate_app_config_choices(
                AppConfig(
                    path=app_config_path(app_path),
                    name=slug,
                    runtime_type=runtime_type,
                    package_manager=package_manager or None,
                )
            )
        except (ValueError, GitRemoteError) as exc:
            return await reject(str(exc))

        start_command_clean = self._start_command_value(start_command)
        try:
            branch = await resolve_branch(source_url, explicit_branch)
        except GitRemoteError as exc:
            return await reject(f"Detection des branches impossible: {exc}")

        app_row = App(
            name=slug,
            display_name=slug,
            runtime_type=runtime_type,
            runtime_version=runtime_version or None,
            package_manager=package_manager or None,
            source_type="git",
            source_url=source_url,
            source_branch=branch,
            install_command=install_command.strip() or None,
            start_command=start_command_clean or None,
            port=requested_port,
            status="stopped",
        )
        db.add(app_row)
        try:
            await db.commit()
        except IntegrityError:
            # A concurrent submit won the name, port or subdomain: nothing of ours exists yet.
            await db.rollback()
            return await reject("Une app avec ce nom, ce port ou ce sous-domaine existe deja.")
        app_id = app_row.id
        try:
            await db.refresh(app_row)
            remote_prep_message, warnings = await self._finish_new_app(
                action_settings,
                db,
                app_row,
                app_path,
                source_url=source_url,
                branch=branch,
                alias=alias,
                requested_port=requested_port,
                form=form_values,
            )
        except NewAppInputError as exc:
            await self._abort_new_app(action_settings, db, app_id, app_path)
            return await reject(str(exc))
        except Exception as exc:
            # The row exists since the commit above: remove it so the same name can be submitted again.
            await self._abort_new_app(action_settings, db, app_id, app_path)
            return await reject(f"Creation impossible: {redact_text(str(exc)) or exc.__class__.__name__}", 500)
        # Nothing runs before the recap is confirmed: "recap" only opens the page that asks for that confirmation.
        target = f"/apps/{slug}" if after == "save" else f"/apps/{slug}/deploy"
        query = f"message={quote_plus(remote_prep_message)}"
        if warnings:
            query += f"&warning={quote_plus(' '.join(warnings))}"
        return redirect(f"{target}?{query}")

    async def _abort_new_app(self, action_settings: Settings, db: AsyncSession, app_id: int, app_path) -> None:
        await db.rollback()
        await self._cleanup_failed_new_app(action_settings, db, app_id, app_path)

    async def _finish_new_app(
        self,
        action_settings: Settings,
        db: AsyncSession,
        app_row: App,
        app_path,
        *,
        source_url: str,
        branch: str,
        alias: str | None,
        requested_port: int | None,
        form: dict[str, object],
    ) -> tuple[str, list[str]]:
        """Everything after the row insert: repository preload, explicit choices, config file."""
        slug = app_row.name
        start_processes = form["start_processes"]
        local_config = app_config_from_app(app_path, app_row)
        local_config = AppConfig(
            **{
                **local_config.__dict__,
                "build_command": str(form["build_command"]).strip() or None,
                "migrate_command": str(form["migrate_command"]).strip() or None,
                "start_processes": start_processes,
            }
        )
        warnings: list[str] = []
        remote_prep_message = (
            "Aucun nodock.yml ni .env.example detecte dans le depot. Tu pourras ajouter des variables avant le deploy."
        )
        try:
            local_config, remote_prep_message = await _preload_remote_config_for_new_app(
                local_config,
                source_url,
                branch,
                app_path,
            )
        except (OSError, ValueError, EnvParseError, NodockConfigError) as exc:
            remote_prep_message = "Depot lu sans nodock.yml ni .env.example."
            warnings.append(f"Preparation distante ignoree : {redact_text(str(exc))}")
        if remote_prep_message.startswith("Lecture distante impossible"):
            warnings.append(remote_prep_message)
            remote_prep_message = "App enregistree."
        # Explicit choices in the form always win over imported defaults.
        runtime_type = str(form["runtime_type"])
        overrides = {"source_url": source_url, "source_branch": branch}
        if runtime_type != "auto" and runtime_type != local_config.runtime_type:
            overrides["runtime_version"] = None
        for key, value in (
            ("runtime_type", runtime_type if runtime_type != "auto" else ""),
            ("runtime_version", str(form["runtime_version"])),
            ("package_manager", str(form["package_manager"])),
            ("install_command", str(form["install_command"])),
            ("build_command", str(form["build_command"])),
            ("migrate_command", str(form["migrate_command"])),
            ("start_command", str(form["start_command"])),
        ):
            if value.strip():
                overrides[key] = value.strip()
        if start_processes:
            overrides["start_processes"] = start_processes
        if str(form["run_mode"]).strip():
            overrides["run_mode"] = str(form["run_mode"])
            overrides["cron"] = str(form["cron"]).strip() or None
        if str(form["port"]).strip():
            overrides["port"] = requested_port
        elif form.get("ignore_repo_port"):
            overrides["port"] = None  # the repository's nodock.yml port is not wanted: allocate one at deploy
        if str(form["subdomain"]).strip():
            overrides["subdomain"] = alias
        local_config = AppConfig(**{**local_config.__dict__, **overrides})
        try:
            await self._validate_subdomain_available(db, slug, local_config.subdomain)
        except ValueError as exc:
            local_config = AppConfig(**{**local_config.__dict__, "subdomain": alias})
            warnings.append(f"Sous-domaine importe ignore : {exc}")
        if local_config.port is not None:
            try:
                requested_config_port = await parse_requested_port(
                    str(local_config.port),
                    action_settings,
                    db,
                    exclude_app_id=app_row.id,
                )
                local_config = AppConfig(**{**local_config.__dict__, "port": requested_config_port})
            except PortError as exc:
                local_config = AppConfig(**{**local_config.__dict__, "port": None})
                warnings.append(f"Port ignore : {exc}")
        write_app_config(local_config)
        sync_app_cache_from_config(app_row, local_config)
        await db.commit()
        return remote_prep_message, warnings

    async def api_git_branches(
        self,
        request: Request,
        source_url: str,
        _: object = Depends(require_login),
    ) -> dict[str, object]:
        # The CSRF header cannot be sent by a cross-site link: no blind network probes from other sites.
        self.require_ajax_csrf(request)
        try:
            branch_info = await inspect_git_branches(source_url)
        except GitRemoteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "default_branch": branch_info.default_branch,
            "branches": branch_info.branches,
        }

    async def api_git_runtime(
        self,
        request: Request,
        source_url: str,
        source_branch: str = "",
        runtime_type: str = "",
        _: object = Depends(require_login),
    ) -> dict[str, object]:
        self.require_ajax_csrf(request)
        try:
            detected = await _inspect_git_runtime(request.app.state.settings, source_url, source_branch, runtime_type)
        except (GitRemoteError, RuntimeError, OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=redact_text(str(exc))) from exc
        return detected

    async def api_git_nodock_config(
        self,
        request: Request,
        source_url: str,
        source_branch: str = "",
        _: object = Depends(require_login),
    ) -> dict[str, object]:
        self.require_ajax_csrf(request)
        try:
            return await _inspect_git_nodock_config(source_url, source_branch)
        except (GitRemoteError, OSError) as exc:
            raise HTTPException(status_code=400, detail=redact_text(str(exc))) from exc

    async def api_available_python_versions(
        self,
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ) -> dict[str, object]:
        installed = {version.version for version in await self._installed_python_versions(db)}
        try:
            versions = await fetch_available_versions()
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"versions": [version for version in versions if version not in installed]}

    async def api_available_node_versions(self, _: object = Depends(require_login), db: AsyncSession = Depends(get_db)):
        installed = {version.version for version in await self._installed_node_versions(db)}
        try:
            versions = await fetch_available_node_versions()
        except Exception as exc:
            raise HTTPException(status_code=502, detail="Impossible de lire les versions sur nodejs.org. Verifie la connexion reseau du serveur.") from exc
        return {"versions": [version for version in versions if version not in installed]}

    async def api_aqua_packages(
        self,
        request: Request,
        q: str = "",
        limit: int = 12,
        _: object = Depends(require_login),
    ) -> dict[str, object]:
        packages = await suggest_aqua_packages(request.app.state.settings, q, limit)
        return {"packages": packages}


# Registered before the app routes: /apps/new must win over /apps/{name}.
ROUTES = (
    ('/apps/new', 'new_app_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/apps', 'create_app', {'methods': ['POST']}),
    ('/api/v1/git/branches', 'api_git_branches', {'methods': ['GET']}),
    ('/api/v1/git/runtime', 'api_git_runtime', {'methods': ['GET']}),
    ('/api/v1/git/nodock-config', 'api_git_nodock_config', {'methods': ['GET']}),
    ('/api/v1/runtimes/python/available', 'api_available_python_versions', {'methods': ['GET']}),
    ('/api/v1/runtimes/node/available', 'api_available_node_versions', {'methods': ['GET']}),
    ('/api/v1/aqua/packages', 'api_aqua_packages', {'methods': ['GET']}),
)
