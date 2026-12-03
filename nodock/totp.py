"""Time-based one-time passwords (RFC 6238, SHA-1, 6 digits, 30 s), as read by authenticator apps."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

TOTP_DIGITS = 6
TOTP_PERIOD = 30
# One step before and after the current one: a phone clock a little off still works.
TOTP_WINDOW = 1


def generate_secret() -> str:
    """160 random bits in base32, the format authenticator apps expect for a setup key."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _key(secret: str) -> bytes:
    clean = secret.replace(" ", "").upper()
    return base64.b32decode(clean + "=" * (-len(clean) % 8))


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**TOTP_DIGITS).zfill(TOTP_DIGITS)


def current_step(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // TOTP_PERIOD)


def matching_step(secret: str, code: str, now: float | None = None, after: int = -1) -> int | None:
    """The time step `code` belongs to, or None. Steps up to `after` are refused: a code works once."""
    clean = "".join(code.split())
    if len(clean) != TOTP_DIGITS or not clean.isdigit():
        return None
    try:
        step = current_step(now)
        for candidate in range(step - TOTP_WINDOW, step + TOTP_WINDOW + 1):
            if candidate > after and hmac.compare_digest(code_at(secret, candidate), clean):
                return candidate
    except (ValueError, TypeError):  # damaged secret
        return None
    return None


def format_secret(secret: str) -> str:
    """Groups of four characters, easier to type into a phone."""
    return " ".join(secret[index : index + 4] for index in range(0, len(secret), 4))


def provisioning_uri(secret: str, account: str, issuer: str = "NoDock") -> str:
    label = quote(f"{issuer}:{account}", safe="")
    query = urlencode({"secret": secret, "issuer": issuer, "digits": TOTP_DIGITS, "period": TOTP_PERIOD})
    return f"otpauth://totp/{label}?{query}"
