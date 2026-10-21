from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nodock.config import Settings
from nodock.models import App
from nodock.services.app_config import read_app_config
from nodock.services.paths import app_root

APP_REFERENCE_FIELDS = ("url", "port", "host", "name")
APP_REFERENCE_HOST = "127.0.0.1"


def make_app_reference(app_name: str, field: str) -> str:
    return f"app:{app_name}:{field}"


async def app_reference_choices(
    db: AsyncSession,
    settings: Settings,
    *,
    exclude_app_id: int | None = None,
) -> list[dict[str, str]]:
    """Values of other apps that can be copied once into an env (they are not live references)."""

    result = await db.execute(select(App).order_by(App.name))
    choices: list[dict[str, str]] = []
    for app_row in result.scalars():
        if exclude_app_id is not None and app_row.id == exclude_app_id:
            continue
        try:
            config = read_app_config(app_root(settings, app_row.name), app_row)
            port, display_name = config.port or app_row.port, config.display_name
        except ValueError:
            port, display_name = app_row.port, None  # A damaged neighbour falls back to its DB cache.
        display_name = display_name or app_row.display_name or app_row.name
        base_label = display_name if display_name == app_row.name else f"{display_name} ({app_row.name})"
        values = {
            "host": APP_REFERENCE_HOST,
            "name": app_row.name,
        }
        if port is not None:
            values["port"] = str(port)
            values["url"] = f"http://{APP_REFERENCE_HOST}:{port}"
        for field in APP_REFERENCE_FIELDS:
            value = values.get(field)
            if value is None:
                continue
            choices.append(
                {
                    "ref": make_app_reference(app_row.name, field),
                    "label": f"{base_label} - {field.upper()}",
                    "value": value,
                }
            )
    return choices
