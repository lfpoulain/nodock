"""Reconcile the database index with the authoritative local configuration."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import Settings
from nodock.models import App
from nodock.services.app_config import read_app_config, sync_app_cache_from_config
from nodock.services.paths import app_root
from nodock.services.jobs import redact_text


async def reconcile_app_configs(settings: Settings, db: AsyncSession) -> None:
    for app in (await db.execute(select(App))).scalars():
        app_name = app.name
        try:
            config = read_app_config(app_root(settings, app.name), app)
            # A damaged app must not prevent every other app from being loaded.
            async with db.begin_nested():
                sync_app_cache_from_config(app, config)
                await db.flush()
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Configuration %s non synchronisee: %s", app_name, redact_text(str(exc))
            )
    await db.commit()
