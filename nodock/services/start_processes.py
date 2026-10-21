from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class StartProcess:
    name: str
    command: str


def parse_start_processes(raw: Any) -> tuple[StartProcess, ...]:
    """Parse ``start.processes``; names must stay unique once normalized (they become PM2 names)."""

    if raw is None:
        return ()
    raw_values = [raw] if isinstance(raw, str) else raw
    if not isinstance(raw_values, list):
        raise ValueError("start.processes doit etre une liste de {name, command}.")

    entries: list[tuple[str | None, str]] = []
    for item in raw_values:
        if isinstance(item, str):
            name, command = None, item.strip()
        elif isinstance(item, dict):
            command = str(item.get("command") or "").strip()
            raw_name = str(item.get("name") or "").strip()
            name = _clean_process_name(raw_name) if raw_name else None
        else:
            raise ValueError("start.processes: chaque entree doit etre une commande ou un objet {name, command}.")
        if command:
            entries.append((name, command))

    explicit = [name for name, _ in entries if name]
    duplicates = sorted({name for name in explicit if explicit.count(name) > 1})
    if duplicates:
        raise ValueError(f"start.processes: nom de process duplique: {', '.join(duplicates)}.")
    return _with_default_names(entries, set(explicit))


def start_processes_to_yaml(processes: tuple[StartProcess, ...]) -> list[dict[str, str]]:
    return [{"name": item.name, "command": item.command} for item in processes if item.command.strip()]


def start_processes_from_pairs(names: list[str], commands: list[str]) -> tuple[StartProcess, ...]:
    """Build processes from form rows; a repeated name gets a ``-2``/``-3`` suffix instead of clashing in PM2."""

    entries: list[tuple[str | None, str]] = []
    used: set[str] = set()
    for index, command in enumerate(commands):
        clean_command = str(command or "").strip()
        if not clean_command:
            continue
        raw_name = names[index] if index < len(names) else ""
        name = _clean_process_name(raw_name) if str(raw_name or "").strip() else None
        if name:
            name = _unique_name(name, used)
            used.add(name)
        entries.append((name, clean_command))
    return _with_default_names(entries, used)


def _with_default_names(entries: list[tuple[str | None, str]], used: set[str]) -> tuple[StartProcess, ...]:
    taken = set(used)
    processes: list[StartProcess] = []
    for index, (name, command) in enumerate(entries, start=1):
        if not name:
            name = _unique_name(f"process-{index}", taken)
            taken.add(name)
        processes.append(StartProcess(name=name, command=command))
    return tuple(processes)


def _unique_name(name: str, taken: set[str]) -> str:
    candidate = name
    suffix = 2
    while candidate in taken:
        candidate = f"{name}-{suffix}"
        suffix += 1
    return candidate


def _clean_process_name(value: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(value or "").strip()).strip("-").lower()
    return clean or "process"
