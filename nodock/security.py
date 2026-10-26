from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import secrets
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import Form, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import Settings, chmod_private
from nodock.services.file_io import atomic_write_text
from nodock.models import Setting

SESSION_COOKIE = "nd_session"
SESSION_MAX_AGE = 60 * 60 * 12
PBKDF2_ITERATIONS = 260_000
MIN_ADMIN_PASSWORD_LENGTH = 8
LOGIN_EXPIRED_URL = "/login?expired=1"
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_TRACKED_ADDRESSES = 1024
_NO_SESSION = object()


@dataclass(frozen=True)
class SessionPayload:
    username: str
    csrf: str
    issued_at: int


class LoginThrottle:
    """Failed logins per client address. After `max_failures` within `window` seconds the address must wait,
    even with the right password, until the oldest of those failures leaves the window.

    In memory only: a restart forgets it. Behind a reverse proxy every client shares the proxy address.
    """

    def __init__(self, max_failures: int = LOGIN_MAX_FAILURES, window: float = LOGIN_WINDOW_SECONDS) -> None:
        self.max_failures = max_failures
        self.window = window
        self._failures: dict[str, list[float]] = {}

    def _recent(self, address: str, now: float) -> list[float]:
        recent = [moment for moment in self._failures.get(address, []) if now - moment < self.window]
        if recent:
            self._failures[address] = recent
        else:
            self._failures.pop(address, None)
        return recent

    def retry_after(self, address: str, now: float | None = None) -> int:
        """Seconds before `address` may try again; 0 when it may try now."""
        now = time.monotonic() if now is None else now
        recent = self._recent(address, now)
        if len(recent) < self.max_failures:
            return 0
        return max(1, math.ceil(self.window - (now - recent[-self.max_failures])))

    def failed(self, address: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if address not in self._failures and len(self._failures) >= LOGIN_TRACKED_ADDRESSES:
            # Bounded memory: forget the address whose last failure is the oldest.
            oldest = min(self._failures, key=lambda key: self._failures[key][-1])
            del self._failures[oldest]
        self._failures[address] = [*self._recent(address, now), now][-self.max_failures:]

    def succeeded(self, address: str) -> None:
        self._failures.pop(address, None)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ITERATIONS,
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, password_hash: str) -> bool:
    try:
        algorithm, iterations_s, salt_s, digest_s = password_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iterations_s)
        salt = base64.urlsafe_b64decode(salt_s.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_s.encode("ascii"))
    except (ValueError, TypeError):
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(digest, expected)


@lru_cache(maxsize=8)
def _read_secret(path: Path) -> bytes:
    # session.key is created at startup (ensure_layout) and only replaced by rotate_session_key.
    return path.read_text(encoding="utf-8").encode("utf-8")


def rotate_session_key(settings: Settings) -> None:
    """Invalidate every signed session, e.g. after a password change."""
    atomic_write_text(settings.session_key_path, secrets.token_urlsafe(48))
    chmod_private(settings.session_key_path)
    _read_secret.cache_clear()


def sign_payload(payload: dict[str, Any], settings: Settings) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body_b64 = base64.urlsafe_b64encode(body).rstrip(b"=")
    signature = hmac.new(_read_secret(settings.session_key_path), body_b64, hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(signature).rstrip(b"=")
    return f"{body_b64.decode('ascii')}.{sig_b64.decode('ascii')}"


def unsign_payload(token: str, settings: Settings, max_age: int = SESSION_MAX_AGE) -> dict[str, Any] | None:
    try:
        body_b64_s, sig_b64_s = token.split(".", 1)
        body_b64 = body_b64_s.encode("ascii")
        expected = hmac.new(_read_secret(settings.session_key_path), body_b64, hashlib.sha256).digest()
        actual = base64.urlsafe_b64decode(_pad_b64(sig_b64_s))
        if not hmac.compare_digest(actual, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(_pad_b64(body_b64_s)))
        issued_at = int(payload.get("iat", 0))
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    if issued_at <= 0 or time.time() - issued_at > max_age:
        return None
    return payload


def _pad_b64(value: str) -> bytes:
    return (value + "=" * (-len(value) % 4)).encode("ascii")


def create_session_cookie(username: str, settings: Settings) -> str:
    return sign_payload(
        {"sub": username, "csrf": secrets.token_urlsafe(32), "iat": int(time.time())},
        settings,
    )


def set_session_cookie(response: RedirectResponse, username: str, settings: Settings) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        create_session_cookie(username, settings),
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookies,
        max_age=SESSION_MAX_AGE,
    )


def get_session(request: Request) -> SessionPayload | None:
    cached = getattr(request.state, "nodock_session", None)
    if cached is not None:
        return None if cached is _NO_SESSION else cached
    session = _read_session(request)
    request.state.nodock_session = session or _NO_SESSION
    return session


def _read_session(request: Request) -> SessionPayload | None:
    settings: Settings = request.app.state.settings
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    payload = unsign_payload(token, settings)
    if not payload:
        return None
    return SessionPayload(
        username=str(payload.get("sub", "")),
        csrf=str(payload.get("csrf", "")),
        issued_at=int(payload.get("iat", 0)),
    )


async def require_login(request: Request) -> SessionPayload:
    session = get_session(request)
    if session is None:
        raise HTTPException(status_code=status.HTTP_303_SEE_OTHER, headers={"Location": "/login"})
    request.state.session = session
    return session


def csrf_is_valid(request: Request, submitted: str) -> bool:
    session = get_session(request)
    return bool(
        session
        and submitted
        and hmac.compare_digest(submitted.encode("utf-8"), session.csrf.encode("utf-8"))
    )


def check_csrf(request: Request, submitted: str = "") -> None:
    """Reject a mutation whose CSRF token does not match the session.

    Script calls (``x-csrf-token`` header, ``/api/`` or JSON bodies) get a JSON 403. A browser form
    posted after the session expired, or from a stale page, is sent back to the login page.
    """

    header_token = request.headers.get("x-csrf-token", "")
    if csrf_is_valid(request, submitted or header_token):
        return
    is_script = (
        bool(header_token)
        or request.url.path.startswith("/api/")
        or request.headers.get("content-type", "").startswith("application/json")
    )
    if is_script:
        raise HTTPException(status_code=403, detail="CSRF token invalide")
    raise HTTPException(status_code=status.HTTP_303_SEE_OTHER, headers={"Location": LOGIN_EXPIRED_URL})


async def require_csrf(request: Request, csrf_token: str = Form(default="")) -> None:
    check_csrf(request, csrf_token)


def redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=status.HTTP_303_SEE_OTHER)


async def bootstrap_admin(settings: Settings, db: AsyncSession) -> None:
    """Create the admin account on the very first start only.

    NODOCK_ADMIN_USER / NODOCK_ADMIN_PASSWORD seed the database once; afterwards the password is
    changed from the settings page and the environment values are ignored.
    """

    result = await db.execute(select(Setting).where(Setting.key == "admin.password_hash"))
    if result.scalar_one_or_none() is None:
        db.add(Setting(key="admin.username", value=settings.admin_username))
        db.add(Setting(key="admin.password_hash", value=hash_password(settings.admin_password)))
        await db.commit()


async def _admin_settings(db: AsyncSession) -> tuple[Setting | None, Setting | None]:
    username = (await db.execute(select(Setting).where(Setting.key == "admin.username"))).scalar_one_or_none()
    password_hash = (await db.execute(select(Setting).where(Setting.key == "admin.password_hash"))).scalar_one_or_none()
    return username, password_hash


async def authenticate(db: AsyncSession, username: str, password: str) -> bool:
    stored_username, stored_hash = await _admin_settings(db)
    if stored_username is None or stored_hash is None:
        return False
    return hmac.compare_digest(username.encode("utf-8"), stored_username.value.encode("utf-8")) and verify_password(
        password, stored_hash.value
    )


async def admin_uses_default_password(db: AsyncSession) -> bool:
    _, stored_hash = await _admin_settings(db)
    # PBKDF2 is deliberately slow: keep it off the event loop on every settings page view.
    return stored_hash is not None and await asyncio.to_thread(verify_password, "admin", stored_hash.value)


async def change_admin_password(db: AsyncSession, current: str, new: str, confirmation: str) -> None:
    """Replace the admin password after checking the current one. Raises ValueError with a UI message."""

    _, stored_hash = await _admin_settings(db)
    if stored_hash is None or not verify_password(current, stored_hash.value):
        raise ValueError("Mot de passe actuel incorrect.")
    if len(new) < MIN_ADMIN_PASSWORD_LENGTH:
        raise ValueError(f"Le nouveau mot de passe doit contenir au moins {MIN_ADMIN_PASSWORD_LENGTH} caracteres.")
    if not hmac.compare_digest(new.encode("utf-8"), confirmation.encode("utf-8")):
        raise ValueError("Les deux saisies du nouveau mot de passe sont differentes.")
    stored_hash.value = hash_password(new)
    await db.commit()
