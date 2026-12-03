from __future__ import annotations

from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nodock.config import Settings
from nodock.models import App
from nodock.services.jobs import append_log
from nodock.services.paths import app_root, deploy_plans_dir, ensure_inside, remove_inside, remove_tree
from nodock.services.pm2 import delete_process


async def delete_app(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    log_path: Path,
) -> None:
    async with session_factory() as db:
        app = await db.get(App, app_id)
        if app is None:
            append_log(log_path, "Application deja absente de la base.\n")
            return
        app_name = app.name
        pm2_name = app.pm2_name
        app.status = "deleting"
        await db.commit()

    try:
        await _remove_app(settings, session_factory, app_id, app_name, pm2_name, log_path)
    except Exception as exc:
        # A failed delete must not leave the app stuck in "deleting": PM2 may already be gone, so flag it.
        append_log(log_path, f"[erreur] Suppression echouee: {exc}\n")
        async with session_factory() as db:
            app = await db.get(App, app_id)
            if app is not None and app.status == "deleting":
                app.status = "crashed"
                await db.commit()
        raise


async def _remove_app(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    app_id: int,
    app_name: str,
    pm2_name: str | None,
    log_path: Path,
) -> None:
    if pm2_name:
        try:
            append_log(log_path, f"Suppression PM2: {pm2_name}\n")
            await delete_process(settings, pm2_name, log_path)
        except Exception as exc:
            append_log(log_path, f"[warning] Suppression PM2 ignoree: {exc}\n")

    root = app_root(settings, app_name)
    ensure_inside(root, settings.apps_dir)
    if root.exists():
        append_log(log_path, f"Suppression fichiers: {root}\n")
        remove_app_root(root, settings.apps_dir)
    else:
        append_log(log_path, f"Dossier app deja absent: {root}\n")
    remove_inside(deploy_plans_dir(settings, app_name), settings.data_dir)

    async with session_factory() as db:
        app = await db.get(App, app_id)
        if app is not None:
            append_log(log_path, f"Suppression base de donnees: {app.name}\n")
            await db.delete(app)
            await db.commit()


def remove_app_root(root: Path, apps_dir: Path) -> None:
    resolved_root = root.resolve()
    resolved_apps_dir = apps_dir.resolve()
    ensure_inside(resolved_root, resolved_apps_dir)
    if resolved_root == resolved_apps_dir:
        raise ValueError("Refus de supprimer le dossier apps racine.")
    if root.is_symlink():
        root.unlink()
        return
    remove_tree(root)
