"""Serialize configuration edits with jobs and port reservations, and render damaged-config errors."""

import re
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select

from nodock.models import App
from nodock.security import get_session
from nodock.services.app_config import AppConfigError
from nodock.services.jobs import AppBusyError, redact_text

# Per-app POST routes that can change a port, a subdomain alias or a published domain, all unique across apps: they run
# under the global port lock so two saves cannot claim the same value. Other per-app edits only need
# the app's own mutation lock.
PORT_ROUTES = {"address", "settings", "config/edit", "publish", "publish/disable"}

BUSY_DEPLOY_WARNING = "Une tache est deja en cours pour cette app."

# Scripts only from NoDock's own /static files (no inline script, no eval): an injected <script> does not
# run. Inline style attributes stay allowed, the templates use them for layout.
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "connect-src 'self'",
        "font-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        # The GitHub connection posts the app manifest to github.com (Parametres > GitHub).
        "form-action 'self' https://github.com",
        "frame-ancestors 'none'",
    )
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
HSTS_HEADER = "max-age=31536000"


async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if request.app.state.settings.secure_cookies:
        # Only when NoDock is served over HTTPS (NODOCK_SECURE_COOKIES): the browser then refuses plain HTTP.
        response.headers.setdefault("Strict-Transport-Security", HSTS_HEADER)
    if not request.url.path.startswith("/static/"):
        # Pages show logs, variables and paths: keep them out of shared or back-button caches.
        response.headers.setdefault("Cache-Control", "no-store")
    return response


async def coordinate_mutations(request: Request, call_next):
    try:
        return await _coordinate(request, call_next)
    except AppConfigError as exc:
        return _config_error_response(request, exc)


async def _coordinate(request: Request, call_next):
    if request.method != "POST" or not get_session(request):
        return await call_next(request)
    match = re.fullmatch(r"/apps/([^/]+)/(.+)", request.url.path)
    if request.url.path == "/apps":
        async with request.app.state.port_allocator.lock:
            return await call_next(request)
    if not match or match.group(2) in {"start", "stop", "restart", "delete", "snapshots"}:
        return await call_next(request)
    async with request.app.state.session_factory() as db:
        app_row = (await db.execute(select(App).where(App.name == match.group(1)))).scalar_one_or_none()
        if app_row is None:
            return await call_next(request)
        app_id = app_row.id
    try:
        async with request.app.state.job_runner.app_mutation(
            app_id,
            allow_queued=match.group(2) == "deploy",
        ):
            if match.group(2) not in PORT_ROUTES:
                return await call_next(request)
            async with request.app.state.port_allocator.lock:
                return await call_next(request)
    except AppBusyError as exc:
        if match.group(2) == "deploy":
            # The deploy recap shows the warning and keeps the user's place (BLUEPRINT 3.1).
            return RedirectResponse(
                f"/apps/{match.group(1)}/deploy?{urlencode({'warning': BUSY_DEPLOY_WARNING})}", status_code=303,
            )
        return _error_page(request, str(exc), back_url=f"/apps/{match.group(1)}", status_code=409)


def _config_error_response(request: Request, exc: AppConfigError):
    message = f"Configuration nodock.yml invalide pour {exc.app_name}: {redact_text(str(exc))}"
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": message}, status_code=409)
    return _error_page(
        request,
        f"{message} Corrige le fichier dans l'editeur YAML avant de continuer.",
        back_url=f"/apps/{exc.app_name}",
        status_code=409,
        fix_url=f"/apps/{exc.app_name}/config/edit",
        fix_label="Ouvrir l'editeur YAML",
    )


def _error_page(request: Request, error: str, *, back_url: str, status_code: int, **extra: str):
    routes = request.app.state.routes
    return routes.templates.TemplateResponse(
        request,
        "action_error.html",
        routes.page_context(request, error=error, back_url=back_url, **extra),
        status_code=status_code,
    )
