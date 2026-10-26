from __future__ import annotations
import asyncio
from fastapi import Depends, Form, Request, status
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from nodock.security import (
    SESSION_COOKIE,
    LoginThrottle,
    authenticate,
    get_session,
    redirect,
    require_csrf,
    set_session_cookie,
)

from nodock.web.context import WebContext, get_db

FAILED_LOGIN_DELAY_SECONDS = 1.0
SESSION_EXPIRED_MESSAGE = "Session expiree ou page perimee. Reconnecte-toi puis recommence l'action."


class AuthRoutes(WebContext):
    def _login_throttle(self) -> LoginThrottle:
        throttle = self.__dict__.get("_login_throttle_state")
        if throttle is None:
            throttle = self.__dict__["_login_throttle_state"] = LoginThrottle()
        return throttle

    async def login_page(self, request: Request, expired: str = ""):
        # A stale form is sent here even when a newer session exists; logging in again refreshes it.
        if get_session(request) and not expired:
            return redirect("/")  # type: ignore[return-value]
        notice = SESSION_EXPIRED_MESSAGE if expired else None
        return self.templates.TemplateResponse(request, "login.html", self.page_context(request, error=None, notice=notice))

    async def login(
        self,
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        db: AsyncSession = Depends(get_db),
    ):
        address = request.client.host if request.client else "unknown"
        throttle = self._login_throttle()
        wait = throttle.retry_after(address)
        if wait:
            minutes = (wait + 59) // 60
            return self.templates.TemplateResponse(
                request,
                "login.html",
                self.page_context(
                    request, error=f"Trop de tentatives de connexion. Reessaie dans {minutes} min.", notice=None,
                ),
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(wait)},
            )
        if not await authenticate(db, username, password):
            throttle.failed(address)
            await asyncio.sleep(FAILED_LOGIN_DELAY_SECONDS)  # Slows down password guessing.
            return self.templates.TemplateResponse(
                request,
                "login.html",
                self.page_context(request, error="Identifiants invalides", notice=None),
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        throttle.succeeded(address)
        response = redirect("/")
        set_session_cookie(response, username, request.app.state.settings)
        return response

    async def logout(self, _: None = Depends(require_csrf)) -> RedirectResponse:
        response = redirect("/login")
        response.delete_cookie(SESSION_COOKIE)
        return response

    async def health(self) -> str:
        return "ok"


ROUTES = (
    ('/login', 'login_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/login', 'login', {'methods': ['POST']}),
    ('/logout', 'logout', {'methods': ['POST']}),
    ('/health', 'health', {'methods': ['GET'], 'response_class': PlainTextResponse}),
)
