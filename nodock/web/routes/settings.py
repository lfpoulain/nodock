from __future__ import annotations
from itertools import zip_longest
from urllib.parse import quote_plus
from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from nodock import totp
from nodock.security import (
    MIN_ADMIN_PASSWORD_LENGTH,
    admin_uses_default_password,
    cancel_totp_setup,
    change_admin_password,
    confirm_totp_setup,
    disable_totp,
    start_totp_setup,
    totp_enabled,
    totp_pending_secret,
    get_session,
    redirect,
    rotate_session_key,
    set_session_cookie,
    require_csrf,
    require_login,
)
from nodock.services.env_vars import EnvParseError
from nodock.services import github_app
from nodock.services.publishing import all_publications, proxy_status
from nodock.web.routes.github import GITHUB_MESSAGES
from nodock.services.global_env import (
    read_global_env,
    write_global_env,
)
from nodock.services.instance_config import (
    InstanceConfig,
    read_instance_config,
    write_instance_config,
)

from nodock.web.context import WebContext, get_db


TOTP_MESSAGES = {
    "enabled": "Double authentification activee. Les autres sessions ont ete deconnectees.",
    "disabled": "Double authentification desactivee.",
}


class SettingsRoutes(WebContext):
    async def settings_page(
        self,
        request: Request,
        instance_status: str = "",
        instance_error: str = "",
        global_env_status: str = "",
        global_env_error: str = "",
        password_status: str = "",
        password_error: str = "",
        totp_status: str = "",
        totp_error: str = "",
        github_status: str = "",
        github_error: str = "",
        _: object = Depends(require_login),
        db: AsyncSession = Depends(get_db),
    ):
        versions = await self._installed_python_versions(db)
        node_versions = await self._installed_node_versions(db)
        default_runtime = next((version for version in versions if version.is_default), None)
        nodock_runtime_count = sum(1 for version in versions if version.source == "nodock")
        global_entries = read_global_env(request.app.state.settings)
        pending_secret = await totp_pending_secret(db)
        session = get_session(request)
        return self.templates.TemplateResponse(
            request,
            "settings.html",
            self.page_context(
                request,
                runtime_versions=versions,
                default_runtime=default_runtime,
                nodock_runtime_count=nodock_runtime_count,
                node_runtime_count=len(node_versions),
                default_node_runtime=next((version for version in node_versions if version.is_default), None),
                instance_config=read_instance_config(request.app.state.settings),
                instance_message=self._instance_status_message(instance_status),
                instance_error=instance_error,
                global_env_rows=global_entries,
                global_env_count=len(global_entries),
                global_env_message=self._global_env_status_message(global_env_status),
                global_env_error=global_env_error,
                password_message="Mot de passe administrateur modifie." if password_status == "saved" else None,
                password_error=password_error,
                password_min_length=MIN_ADMIN_PASSWORD_LENGTH,
                default_admin_password=await admin_uses_default_password(db),
                totp_enabled=await totp_enabled(db),
                totp_pending=totp.format_secret(pending_secret) if pending_secret else None,
                totp_uri=totp.provisioning_uri(pending_secret, session.username if session else "admin")
                if pending_secret
                else None,
                totp_message=TOTP_MESSAGES.get(totp_status),
                totp_error=totp_error,
                proxy=proxy_status(request.app.state.settings),
                publications=all_publications(request.app.state.settings),
                github=github_app.load_connection(request.app.state.settings),
                github_message=GITHUB_MESSAGES.get(github_status),
                github_error=github_error,
            ),
        )

    async def update_instance_settings(
        self,
        request: Request,
        _: None = Depends(require_csrf),
    ) -> RedirectResponse:
        form = await request.form()
        current = read_instance_config(request.app.state.settings)
        config = InstanceConfig(
            path=current.path,
            app_url_template=str(form.get("app_url_template") or "").strip(),
            app_host=str(form.get("app_host", current.app_host) or "").strip(),
        )
        try:
            write_instance_config(request.app.state.settings, config)
        except ValueError as exc:
            return redirect(f"/settings?instance_error={quote_plus(str(exc))}")
        return redirect("/settings?instance_status=saved")

    async def update_admin_password(
        self,
        request: Request,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        form = await request.form()
        try:
            await change_admin_password(
                db,
                str(form.get("current_password") or ""),
                str(form.get("new_password") or ""),
                str(form.get("new_password_confirm") or ""),
            )
        except ValueError as exc:
            return redirect(f"/settings?password_error={quote_plus(str(exc))}#admin-password")
        # Sessions opened with the old password (other browsers, a leaked cookie) stop working;
        # this browser gets a fresh session.
        return self._renewed_session(request, "/settings?password_status=saved#admin-password")

    async def start_two_factor(
        self, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db)
    ) -> RedirectResponse:
        await start_totp_setup(db)
        return redirect("/settings#two-factor")

    async def cancel_two_factor(
        self, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db)
    ) -> RedirectResponse:
        await cancel_totp_setup(db)
        return redirect("/settings#two-factor")

    async def confirm_two_factor(
        self,
        request: Request,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        form = await request.form()
        try:
            await confirm_totp_setup(db, str(form.get("code") or ""))
        except ValueError as exc:
            return redirect(f"/settings?totp_error={quote_plus(str(exc))}#two-factor")
        # Sessions opened before the 2FA (a leaked cookie) stop working; this browser keeps a fresh one.
        return self._renewed_session(request, "/settings?totp_status=enabled#two-factor")

    async def disable_two_factor(
        self,
        request: Request,
        _: None = Depends(require_csrf),
        db: AsyncSession = Depends(get_db),
    ) -> RedirectResponse:
        form = await request.form()
        try:
            await disable_totp(db, str(form.get("current_password") or ""), str(form.get("code") or ""))
        except ValueError as exc:
            return redirect(f"/settings?totp_error={quote_plus(str(exc))}#two-factor")
        return redirect("/settings?totp_status=disabled#two-factor")

    def _renewed_session(self, request: Request, location: str) -> RedirectResponse:
        rotate_session_key(request.app.state.settings)
        response = redirect(location)
        session = get_session(request)
        if session is not None:
            set_session_cookie(response, session.username, request.app.state.settings)
        return response

    async def update_global_env(
        self,
        request: Request,
        _: None = Depends(require_csrf),
    ) -> RedirectResponse:
        form = await request.form()
        keys = [str(item) for item in form.getlist("global_key")]
        values = [str(item) for item in form.getlist("global_value")]
        try:
            write_global_env(request.app.state.settings, list(zip_longest(keys, values, fillvalue="")))
        except EnvParseError as exc:
            return redirect(f"/settings?global_env_error={quote_plus(str(exc))}")
        return redirect("/settings?global_env_status=saved")

    def _global_env_status_message(self, value: str) -> str | None:
        if value == "saved":
            return (
                "Variables partagees enregistrees. Elles sont copiees dans une app quand tu les choisis dans ses "
                "variables: les apps qui les ont deja copiees gardent leur ancienne valeur."
            )
        return None

    def _instance_status_message(self, value: str) -> str | None:
        if value == "saved":
            return "Parametres d'ouverture des apps sauvegardes."
        return None


ROUTES = (
    ('/settings', 'settings_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/settings/instance', 'update_instance_settings', {'methods': ['POST']}),
    ('/settings/password', 'update_admin_password', {'methods': ['POST']}),
    ('/settings/global-env', 'update_global_env', {'methods': ['POST']}),
    ('/settings/2fa/start', 'start_two_factor', {'methods': ['POST']}),
    ('/settings/2fa/cancel', 'cancel_two_factor', {'methods': ['POST']}),
    ('/settings/2fa/confirm', 'confirm_two_factor', {'methods': ['POST']}),
    ('/settings/2fa/disable', 'disable_two_factor', {'methods': ['POST']}),
)
