from __future__ import annotations

import re
import shutil
from pathlib import Path

from nodock.config import Settings

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,78}[a-z0-9]$")


def validate_slug(value: str) -> str:
    value = value.strip().lower()
    if not SLUG_RE.fullmatch(value):
        raise ValueError("Le nom doit contenir seulement lettres minuscules, chiffres et tirets.")
    return value


def app_root(settings: Settings, app_name: str) -> Path:
    name = validate_slug(app_name)
    root = (settings.apps_dir / name).resolve()
    ensure_inside(root, settings.apps_dir)
    return root


def ensure_inside(path: Path, parent: Path) -> None:
    resolved = path.resolve()
    parent_resolved = parent.resolve()
    if resolved != parent_resolved and parent_resolved not in resolved.parents:
        raise ValueError(f"Chemin hors du dossier autorise: {path}")


def normalize_relative_path(value: str, *, allow_empty: bool, error: str) -> str:
    """Return a clean POSIX path relative to an app folder, refusing escapes and Git internals."""
    raw = (value or "").strip().replace("\\", "/")
    if raw.startswith("/") or has_windows_drive(raw):
        raise ValueError(error)
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if (not parts and not allow_empty) or ".." in parts or ".git" in parts:
        raise ValueError(error)
    return "/".join(parts)


def has_windows_drive(value: str) -> bool:
    return len(value) >= 2 and value[0].isalpha() and value[1] == ":"


def remove_inside(path: Path, parent: Path) -> None:
    """Remove a file, a symlink (never its target) or a tree located inside parent; missing is fine."""
    if path.is_symlink():
        ensure_inside(path.parent, parent)
        path.unlink()
        return
    ensure_inside(path, parent)
    if path.is_dir():
        remove_tree(path)
    elif path.exists():
        path.unlink()


def remove_tree(path: Path) -> None:
    """shutil.rmtree, and for a folder of an app that it made read-only for its group (an explicit
    chmod 755 by a build tool), the same removal done as the apps user through nodock-runner."""
    try:
        shutil.rmtree(path)
    except PermissionError:
        from nodock.services.jobs import remove_as_app

        if not remove_as_app(path):
            raise


def deploy_plans_dir(settings: Settings, app_name: str) -> Path:
    """Prepared deploys of an app. Private to NoDock: Git runs in these checkouts, and a repository
    config an app could write there (core.fsmonitor, hooks...) would run code as NoDock."""
    return settings.data_dir / "deploy-plans" / validate_slug(app_name)


def read_app_text(path: Path, root: Path) -> str:
    """Read a file of an app folder, refusing a link that leads outside it (to NoDock's secrets)."""
    ensure_inside(path, root)
    return path.read_text(encoding="utf-8")


def share_with_apps(settings: Settings, path: Path) -> None:
    """Give files NoDock put in an app folder to the apps group, writable: the app (user nodock-apps)
    installs, builds and writes its data there. No-op without the isolation (NODOCK_APPS_GROUP)."""
    if not settings.apps_group or not path.exists():
        return
    import grp
    import os
    import stat

    gid = grp.getgrnam(settings.apps_group).gr_gid
    me = os.getuid()

    def fix(target: str, is_dir: bool) -> None:
        try:
            info = os.lstat(target)
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode) or info.st_uid != me:
            return  # links are never followed; the app's own files are already its own
        mode = stat.S_IMODE(info.st_mode) | stat.S_IRGRP | stat.S_IWGRP
        if is_dir:
            mode |= stat.S_IXGRP | stat.S_ISGID
        elif info.st_mode & stat.S_IXUSR:
            mode |= stat.S_IXGRP
        try:
            if info.st_gid != gid:
                os.chown(target, -1, gid, follow_symlinks=False)
        except OSError:
            pass
        if mode == stat.S_IMODE(info.st_mode):
            return
        try:
            os.chmod(target, mode)
        except PermissionError:
            # A sandbox may refuse setgid (systemd RestrictSUIDSGID): the group access still matters,
            # and atomic_write_text also shares files written in a folder of the apps group.
            try:
                os.chmod(target, mode & ~stat.S_ISGID)
            except OSError:
                pass
        except OSError:
            pass

    fix(str(path), path.is_dir() and not path.is_symlink())
    if path.is_dir() and not path.is_symlink():
        for directory, dirnames, filenames in os.walk(path):
            for name in dirnames:
                fix(os.path.join(directory, name), True)
            for name in filenames:
                fix(os.path.join(directory, name), False)
