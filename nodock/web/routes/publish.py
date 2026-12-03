"""Publication tab: put an app on the Internet through Caddy (HTTPS, optional IP allowlist and password)."""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import quote_plus, urlparse

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.models import App
from nodock.security import redirect, require_csrf, require_login
from nodock.services.instance_config import app_open_url, read_instance_config
from nodock.services.publishing import (
    Publication,
    all_publications,
    build_spec,
    certificate_status,
    check_spec,
    deployed_port,
    dns_check,
    hash_password,
    parse_allow,
    parse_hosts,
    proxy_status,
    read_access_log,
    read_publication,
    sync_proxy_spec,
    validate_auth_user,
    write_publication,
)
from nodock.web.context import WebContext, get_db

PUBLISH_MESSAGES = {
    "saved": "Publication enregistree : Caddy l'applique dans quelques secondes.",
    "disabled": "App retiree d'Internet. Ses reglages de publication sont gardes.",
}


class PublishRoutes(WebContext):
    async def _publish_app(self, db: AsyncSession, name: str) -> App:
        app_row = (await db.execute(select(App).where(App.name == name))).scalar_one_or_none()
        if app_row is None:
            raise HTTPException(status_code=404)
        return app_row

    def _suggested_host(self, request: Request, app_row: App, state: dict[str, object]) -> str:
        """The host of the app's address template when it is a domain, e.g. monapp.example.com."""
        prepared = state.get("prepared_config")
        url = app_open_url(
            read_instance_config(self.settings),
            request_host=request.url.hostname or "",
            app_name=app_row.name,
            port=18000,
            subdomain=getattr(prepared, "subdomain", None),
        )
        host = urlparse(url or "").hostname or ""
        return host if "." in host and not host.replace(".", "").isdigit() and "{" not in host else ""

    async def _publish_tab_context(
        self, request: Request, db: AsyncSession, app_row: App, state: dict[str, object]
    ) -> dict[str, object]:
        """Publication tab. Keys are private to `_publish.html`."""
        settings = self.settings
        publication = read_publication(settings, app_row.name)
        query = request.query_params
        return {
            "proxy_enabled": settings.proxy_enabled,
            "publication": publication,
            "hosts_text": " ".join(publication.hosts) if publication else (query.get("hosts") or self._suggested_host(request, app_row, state)),
            "allow_text": "\n".join(publication.allow) if publication else "",
            "port": deployed_port(settings, app_row.name),
            "proxy": proxy_status(settings),
            "access_log": read_access_log(settings, app_row.name) if publication else None,
            "message": PUBLISH_MESSAGES.get(query.get("publish_status", "")),
            "error": query.get("publish_error") or None,
            "dns_warning": query.get("dns_warning") == "1",
            "public_domain": settings.public_domain,
        }

    async def save_publication(
        self, request: Request, name: str, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db)
    ) -> RedirectResponse:
        app_row = await self._publish_app(db, name)
        settings = self.settings
        form = await request.form()
        hosts_text = str(form.get("hosts") or "")

        def fail(message: str, *, dns: bool = False) -> RedirectResponse:
            extra = "&dns_warning=1" if dns else ""
            return redirect(
                f"/apps/{name}?tab=publish&publish_error={quote_plus(message)}&hosts={quote_plus(hosts_text)}{extra}#publish"
            )

        if not settings.proxy_enabled:
            return fail("La publication n'est pas installee sur ce serveur (NODOCK_PROXY).")
        current = read_publication(settings, app_row.name)
        try:
            hosts = parse_hosts(hosts_text, settings)
            allow = parse_allow(str(form.get("allow") or ""))
            auth_user, auth_hash = (current.auth_user, current.auth_hash) if current else (None, None)
            auth_mode = str(form.get("auth_mode") or "keep")
            if auth_mode == "none":
                auth_user = auth_hash = None
            elif auth_mode == "set":
                auth_user = validate_auth_user(str(form.get("auth_user") or "").strip())
                auth_hash = await hash_password(settings, str(form.get("auth_password") or ""))
            publication = Publication(
                hosts=hosts, enabled=True, allow=allow, auth_user=auth_user, auth_hash=auth_hash
            )
            others = {key: value for key, value in all_publications(settings).items() if key != app_row.name}
            for other_name, other in others.items():
                taken = set(hosts) & set(other.hosts)
                if taken:
                    raise ValueError(f"{', '.join(sorted(taken))} est deja publie par {other_name}.")
            check_spec(settings, build_spec(settings, {**others, app_row.name: publication}))
        except ValueError as exc:
            return fail(str(exc))

        if form.get("confirm_dns") != "1":
            # Let's Encrypt only issues a certificate when the name leads here: warn before trying.
            problems = [result for result in [await dns_check(settings, host) for host in hosts]
                        if result["state"] in {"missing", "mismatch"}]
            if problems:
                return fail(" ".join(str(item["message"]) for item in problems), dns=True)

        write_publication(settings, app_row.name, publication)
        sync_proxy_spec(settings)
        return redirect(f"/apps/{name}?tab=publish&publish_status=saved#publish")

    async def disable_publication(
        self, name: str, _: None = Depends(require_csrf), db: AsyncSession = Depends(get_db)
    ) -> RedirectResponse:
        app_row = await self._publish_app(db, name)
        publication = read_publication(self.settings, app_row.name)
        if publication is not None:
            write_publication(self.settings, app_row.name, replace(publication, enabled=False))
            sync_proxy_spec(self.settings)
        return redirect(f"/apps/{name}?tab=publish&publish_status=disabled#publish")

    async def api_publication_check(
        self, name: str, _: object = Depends(require_login), db: AsyncSession = Depends(get_db)
    ) -> JSONResponse:
        """DNS and certificate of each published domain, and what Caddy did with the last change."""
        app_row = await self._publish_app(db, name)
        settings = self.settings
        publication = read_publication(settings, app_row.name)
        hosts = []
        for host in publication.hosts if publication else ():
            entry: dict[str, object] = {"host": host, "dns": await dns_check(settings, host)}
            if publication.enabled and settings.proxy_enabled:
                entry["certificate"] = await certificate_status(host)
            hosts.append(entry)
        status = proxy_status(settings)
        applied = status.get("applied_at")
        return JSONResponse(
            {
                "hosts": hosts,
                "proxy": {**status, "applied_at": applied.isoformat() if applied else None},
            }
        )

    async def api_dns_check(
        self, host: str = "", _: object = Depends(require_login)
    ) -> JSONResponse:
        """Check a domain typed in the form before saving."""
        try:
            clean = parse_hosts(host, self.settings)[0]
        except ValueError as exc:
            return JSONResponse({"state": "invalid", "message": str(exc)})
        return JSONResponse(await dns_check(self.settings, clean))


ROUTES = (
    ('/apps/{name}/publish', 'save_publication', {'methods': ['POST']}),
    ('/apps/{name}/publish/disable', 'disable_publication', {'methods': ['POST']}),
    ('/api/v1/apps/{name}/publish/check', 'api_publication_check', {'methods': ['GET']}),
    ('/api/v1/publish/dns', 'api_dns_check', {'methods': ['GET']}),
)
