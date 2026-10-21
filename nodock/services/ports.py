from __future__ import annotations

import asyncio
import socket

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nodock.config import Settings
from nodock.models import App


class PortError(ValueError):
    pass


async def allocate_port(settings: Settings, db: AsyncSession, *, exclude_app_id: int | None = None) -> int:
    query = select(App.port).where(App.port.is_not(None))
    if exclude_app_id is not None:
        query = query.where(App.id != exclude_app_id)
    result = await db.execute(query)
    used = {row[0] for row in result.all()}
    for port in range(settings.port_min, settings.port_max + 1):
        if port in used:
            continue
        if _is_port_free(port):
            return port
    raise RuntimeError("Aucun port libre dans la plage configuree")


class PortAllocator:
    def __init__(self, settings: Settings, session_factory: async_sessionmaker[AsyncSession]):
        self.settings = settings
        self.session_factory = session_factory
        self.lock = asyncio.Lock()

    async def reserve(self, app_id: int, requested_port: int | None = None) -> int:
        # The lock also coordinates configuration forms; SQLite protects other connections.
        async with self.lock:
            for attempt in range(5):
                try:
                    async with self.session_factory() as db:
                        await db.execute(text("BEGIN IMMEDIATE"))
                        app = await db.get(App, app_id)
                        if app is None:
                            raise PortError("Application introuvable")
                        port = await parse_requested_port(
                            str(requested_port) if requested_port is not None else "", self.settings, db,
                            exclude_app_id=app_id,
                        )
                        if port is None:
                            port = await allocate_port(self.settings, db, exclude_app_id=app_id)
                        app.port = port
                        await db.commit()
                        return port
                except (IntegrityError, OperationalError) as exc:
                    if isinstance(exc, OperationalError) and "locked" not in str(exc).lower():
                        raise
                    if attempt == 4:
                        raise PortError("Reservation du port impossible. Reessaie.") from exc
                    await asyncio.sleep(0.02 * (2 ** attempt))
        raise PortError("Reservation du port impossible")


async def parse_requested_port(
    raw_port: str | None,
    settings: Settings,
    db: AsyncSession,
    *,
    exclude_app_id: int | None = None,
) -> int | None:
    value = (raw_port or "").strip().lower()
    if value in ("", "auto"):
        return None

    try:
        port = int(value)
    except ValueError as exc:
        raise PortError("Le port doit etre un nombre ou laisse vide pour auto.") from exc

    if port < 1 or port > 65535:
        raise PortError("Le port doit etre compris entre 1 et 65535.")

    result = await db.execute(select(App).where(App.port == port))
    existing = result.scalar_one_or_none()
    if existing is not None and existing.id == exclude_app_id:
        return port
    if existing is not None and existing.id != exclude_app_id:
        raise PortError(f"Le port {port} est deja attribue a l'app {existing.name}.")

    if not _is_port_free(port):
        raise PortError(f"Le port {port} est deja utilise sur 127.0.0.1.")

    return port


def _is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) != 0
