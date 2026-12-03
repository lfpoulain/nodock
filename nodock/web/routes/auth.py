from __future__ import annotations
import asyncio
from fastapi import Depends, Form, Request, status
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from nodock.security import (
    SESSION_COOKIE,
    LoginThrottle,
    authenticate,
    clear_pending_login_cookie,
    get_session,
    pending_login_username,
    redirect,
    require_csrf,
    set_pending_login_cookie,
    set_session_cookie,
    totp_enabled,
    verify_admin_totp,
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

    def _throttled(self, request: Request, template: str, address: str):
        wait = self._login_throttle().retry_after(address)
        if not wait:
            return None
        minutes = (wait + 59) // 60
        return self.templates.TemplateResponse(
            request,
            template,
            self.page_context(
                request, error=f"Trop de tentatives de connexion. Reessaie dans {minutes} min.", notice=None,
            ),
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(wait)},
        )

    async def login(
        self,
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        db: AsyncSession = Depends(get_db),
    ):
        address = request.client.host if request.client else "unknown"
        throttle = self._login_throttle()
        if blocked := self._throttled(request, "login.html", address):
            return blocked
        if not await authenticate(db, username, password):
            throttle.failed(address)
            await asyncio.sleep(FAILED_LOGIN_DELAY_SECONDS)  # Slows down password guessing.
            return self.templates.TemplateResponse(
                request,
                "login.html",
                self.page_context(request, error="Identifiants invalides", notice=None),
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        if await totp_enabled(db):
            # The password alone is not enough: the throttle keeps counting until the code is right too.
            response = redirect("/login/2fa")
            set_pending_login_cookie(response, username, request.app.state.settings)
            return response
        throttle.succeeded(address)
        response = redirect("/")
        set_session_cookie(response, username, request.app.state.settings)
        return response

    async def login_totp_page(self, request: Request):
        if pending_login_username(request) is None:
            return redirect("/login")
        return self.templates.TemplateResponse(request, "login_2fa.html", self.page_context(request, error=None))

    async def login_totp(
        self,
        request: Request,
        code: str = Form(...),
        db: AsyncSession = Depends(get_db),
    ):
        username = pending_login_username(request)
        if username is None:
            return redirect("/login?expired=1")
        address = request.client.host if request.client else "unknown"
        throttle = self._login_throttle()
        if blocked := self._throttled(request, "login_2fa.html", address):
            return blocked
        if not await verify_admin_totp(db, code):
            throttle.failed(address)
            await asyncio.sleep(FAILED_LOGIN_DELAY_SECONDS)
            return self.templates.TemplateResponse(
                request,
                "login_2fa.html",
                self.page_context(request, error="Code incorrect ou deja utilise."),
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        throttle.succeeded(address)
        response = redirect("/")
        clear_pending_login_cookie(response)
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
    ('/login/2fa', 'login_totp_page', {'methods': ['GET'], 'response_class': HTMLResponse}),
    ('/login/2fa', 'login_totp', {'methods': ['POST']}),
    ('/logout', 'logout', {'methods': ['POST']}),
    ('/health', 'health', {'methods': ['GET'], 'response_class': PlainTextResponse}),
)
