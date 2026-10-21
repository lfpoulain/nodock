from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from nodock.config import Settings, ensure_layout


class Base(DeclarativeBase):
    pass


def create_engine(settings: Settings) -> AsyncEngine:
    ensure_layout(settings)
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{settings.db_path}",
        future=True,
        echo=False,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_db(engine: AsyncEngine) -> None:
    from nodock import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(_upgrade_database)


def _upgrade_database(connection) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    config.attributes["connection"] = connection
    command.upgrade(config, "head")
