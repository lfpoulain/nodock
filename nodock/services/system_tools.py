from __future__ import annotations

import os
import shutil
from pathlib import Path

from nodock.services.jobs import append_log
from nodock.services.paths import ensure_inside, remove_tree
from nodock.services.tool_config import SystemTool


def ensure_system_tools(
    *,
    root: Path,
    tools: tuple[SystemTool, ...],
    env: dict[str, str],
    log_path: Path,
) -> dict[str, str]:
    if not tools:
        _remove_system_tools(root)
        return env

    bin_dir = root / "tools" / "bin"
    ensure_inside(bin_dir, root)
    bin_dir.mkdir(parents=True, exist_ok=True)
    _clear_managed_links(bin_dir)

    for tool in tools:
        target = _resolve_tool(tool, env)
        _validate_tool(tool, target)
        link_path = bin_dir / tool.name
        ensure_inside(link_path, root)
        _link_tool(target, link_path)
        append_log(log_path, f"Outil systeme {tool.name}: {target}\n")

    next_env = dict(env)
    next_env["PATH"] = _prepend_path(next_env.get("PATH", ""), bin_dir)
    return next_env


def _resolve_tool(tool: SystemTool, env: dict[str, str]) -> Path:
    if tool.path:
        return Path(tool.path).expanduser().resolve()
    command = tool.command or tool.name
    resolved = shutil.which(command, path=env.get("PATH"))
    if not resolved:
        raise RuntimeError(f"Outil systeme introuvable: {command}. Renseigne un chemin absolu dans tools.system.")
    return Path(resolved).resolve()


def _validate_tool(tool: SystemTool, target: Path) -> None:
    if not target.exists():
        raise RuntimeError(f"Outil systeme {tool.name} introuvable: {target}")
    if not target.is_file():
        raise RuntimeError(f"Outil systeme {tool.name} invalide: {target} n'est pas un fichier.")
    if not os.access(target, os.X_OK):
        raise RuntimeError(f"Outil systeme {tool.name} non executable: {target}")


def _link_tool(target: Path, link_path: Path) -> None:
    if link_path.exists() or link_path.is_symlink():
        link_path.unlink()
    link_path.symlink_to(target)


def _clear_managed_links(bin_dir: Path) -> None:
    for child in bin_dir.iterdir():
        if child.is_dir() and not child.is_symlink():
            remove_tree(child)
        else:
            child.unlink(missing_ok=True)


def _remove_system_tools(root: Path) -> None:
    tools_dir = root / "tools"
    ensure_inside(tools_dir, root)
    if tools_dir.exists():
        remove_tree(tools_dir)


def _prepend_path(current: str, bin_dir: Path) -> str:
    bin_value = str(bin_dir)
    parts = [part for part in current.split(os.pathsep) if part and part != bin_value]
    return os.pathsep.join([bin_value, *parts])
