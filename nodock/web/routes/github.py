"""Connect a GitHub account (a private GitHub App) to deploy private repositories."""

from __future__ import annotations

import json
from urllib.parse import quote_plus

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from nodock.security import redirect, require_csrf, require_login
from nodock.services import github_app
from nodock.services.github_app import GitHubError
from nodock.web.context import WebContext

GITHUB_MESSAGES = {
    "connected": "GitHub est connecte : les depots choisis peuvent etre deployes.",
    "updated": "Liste des depots GitHub mise a jour.",
    "disconnected": (
        "GitHub est deconnecte de NoDock. Supprime aussi l'app sur GitHub "
        "(Settings > Developer settings > GitHub Apps) si tu ne t'en sers plus."
    ),
}


def _settings_error(message: str) -> RedirectResponse:
    return redirect(f"/settings?github_error={quote_plus(message)}#github")


class GitHubRoutes(WebContext):
    async def github_start(self, request: Request, _: None = Depends(require_csrf)):
        """Page that sends the browser to GitHub with the app manifest (GitHub creates the app)."""
        form = await request.form()
        state = github_app.start_flow(self.settings)
        try:
            action = github_app.creation_url(str(form.get("owner") or ""), state)
        except GitHubError as exc:
            return _settings_error(str(exc))
        base_url = str(request.base_url).rstrip("/")
        manifest = json.dumps(github_app.manifest(base_url, github_app.new_app_name()))
        return self.templates.TemplateResponse(
            request,
            "github_connect.html",
            self.page_context(request, action=action, manifest=manifest),
        )

    async def github_created(
        self, request: Request, code: str = "", state: str = "", _: object = Depends(require_login)
    ) -> RedirectResponse:
        if not github_app.check_state(self.settings, state, consume=False):
            return _settings_error("Lien de retour GitHub expire ou invalide : recommence la connexion.")
        try:
            connection = await github_app.finish_creation(self.settings, code)
        except GitHubError as exc:
            return _settings_error(str(exc))
        # Next step on GitHub: choose the repositories the app may read.
        return RedirectResponse(f"{connection.install_url}?state={quote_plus(state)}", status_code=303)

    async def github_installed(
        self,
        request: Request,
        installation_id: str = "",
        state: str = "",
        _: object = Depends(require_login),
    ) -> RedirectResponse:
        connection = github_app.load_connection(self.settings)
        if connection is not None and str(connection.installation_id or "") == installation_id:
            # Back from "Gerer les depots" on GitHub: same installation, new repository list.
            github_app.forget_cache()
            return redirect("/settings?github_status=updated#github")
        if not github_app.check_state(self.settings, state, consume=True):
            return _settings_error("Lien de retour GitHub expire ou invalide : recommence la connexion.")
        try:
            await github_app.finish_installation(self.settings, installation_id)
        except GitHubError as exc:
            return _settings_error(str(exc))
        return redirect("/settings?github_status=connected#github")

    async def github_disconnect(self, _: None = Depends(require_csrf)) -> RedirectResponse:
        github_app.disconnect(self.settings)
        return redirect("/settings?github_status=disconnected#github")

    async def api_github_repositories(self, _: object = Depends(require_login)) -> JSONResponse:
        """Repositories NoDock may read, for the settings card and the new-app picker."""
        connection = github_app.load_connection(self.settings)
        if connection is None or not connection.installation_id:
            return JSONResponse({"connected": False, "repositories": []})
        try:
            repos = await github_app.repositories(self.settings, refresh=True)
        except GitHubError as exc:
            return JSONResponse({"connected": True, "error": str(exc), "repositories": []})
        items = sorted(repos.values(), key=lambda item: str(item["full_name"]).lower())
        return JSONResponse({"connected": True, "repositories": items, "manage_url": connection.manage_url})


ROUTES = (
    ('/settings/github/start', 'github_start', {'methods': ['POST'], 'response_class': HTMLResponse}),
    ('/settings/github/created', 'github_created', {'methods': ['GET']}),
    ('/settings/github/installed', 'github_installed', {'methods': ['GET']}),
    ('/settings/github/disconnect', 'github_disconnect', {'methods': ['POST']}),
    ('/api/v1/github/repositories', 'api_github_repositories', {'methods': ['GET']}),
)
