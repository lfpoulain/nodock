"""Suggest aqua packages from the deployed code: well-known binaries the code calls.

A cheap, bounded scan (text files under 200 KB, at most 500 files) looks for calls such as
`subprocess.run(["ffmpeg", ...])`, `spawn("jq")` or a shell line starting with `rg`. Nothing is added
without the user's click.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

# Command found in code -> package of the standard aqua registry.
KNOWN_BINARIES: dict[str, str] = {
    "ffmpeg": "Tyrrrz/FFmpegBin",
    "ffprobe": "Tyrrrz/FFmpegBin",
    "ffplay": "Tyrrrz/FFmpegBin",
    "jq": "jqlang/jq",
    "yq": "mikefarah/yq",
    "yt-dlp": "yt-dlp/yt-dlp",
    "rg": "BurntSushi/ripgrep",
    "fd": "sharkdp/fd",
    "age": "FiloSottile/age",
    "sops": "getsops/sops",
    "gh": "cli/cli",
    "mc": "minio/mc",
    "restic": "restic/restic",
    "rclone": "rclone/rclone",
}
# Short names that are also ordinary words or keys ("age": 3): only strong evidence counts for them.
AMBIGUOUS = frozenset({"age", "fd", "mc", "gh", "rg"})

MAX_FILES = 500
MAX_FILE_BYTES = 200 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
SKIP_DIRS = frozenset({
    ".git", "node_modules", "venv", ".venv", "env", "__pycache__", "dist", "build", "vendor", "site-packages",
    ".tox", ".mypy_cache", ".next", "target", "data", "aqua", "logs",
})
CODE_SUFFIXES = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".bash", ".zsh", ".rb", ".php", ".go", ".rs", ".yml", ".yaml", ".toml",
    ".cfg", ".ini", ".service", ".mk",
})
CODE_NAMES = frozenset({"package.json", "makefile", "dockerfile", "procfile", "justfile", "taskfile.yml", ".envrc"})
SHELL_SUFFIXES = frozenset({".sh", ".bash", ".zsh", ".mk", ".service", ".envrc"})
SHELL_NAMES = frozenset({"makefile", "dockerfile", "procfile", "justfile", ".envrc"})
SCRIPT_CONFIG_SUFFIXES = frozenset({".yml", ".yaml", ".toml"})
SCRIPT_CONFIG_NAMES = frozenset({"package.json", "makefile", "procfile", "justfile"})

_NAMES = "|".join(re.escape(name) for name in sorted(KNOWN_BINARIES, key=len, reverse=True))
_CALLERS = (
    r"which|spawn|spawnSync|execFile|execFileSync|exec|execSync|run|call|check_call|check_output|Popen|system|popen|"
    r"getoutput|create_subprocess_exec|create_subprocess_shell|shell|Command|command|find_executable|has_command"
)
# call("jq" ...), run(["jq", ...]), exec('jq .a file'), Command::new("jq"), exec.Command("jq")
_CALL_RE = re.compile(rf"(?:{_CALLERS})(?:::new)?\s*\(\s*\[?\s*[fbru]*[\"'`]({_NAMES})(?=[\s\"'`])")
# "jq", 'ffmpeg -i x', `rclone sync` anywhere in code
_QUOTED_RE = re.compile(rf"[\"'`]({_NAMES})(?=[\s\"'`])")
# "build": "rg foo" in package.json, scripts and task files: a string that starts with the command and has arguments
_SCRIPT_STRING_RE = re.compile(rf"[\"'`]({_NAMES})[ \t]+[^\"'`\n]")
# shell line: command at the start of a line or after | ; & ( ` $( then do, optionally behind sudo/exec/RUN
_SHELL_RE = re.compile(
    rf"(?:^|[|;&(`]|\$\(|\bthen\b|\bdo\b)\s*(?:(?:sudo|exec|command|RUN|time|nice)\s+)*({_NAMES})(?=\s|$|[;&|)`])", re.MULTILINE
)


def _is_shell_file(path: Path) -> bool:
    return path.suffix.lower() in SHELL_SUFFIXES or path.name.lower() in SHELL_NAMES


def _is_script_config(path: Path) -> bool:
    return path.suffix.lower() in SCRIPT_CONFIG_SUFFIXES or path.name.lower() in SCRIPT_CONFIG_NAMES


def commands_in_text(text: str, path: Path) -> set[str]:
    """Well-known commands called in one file (see the module docstring for what counts as a call)."""
    found: set[str] = set()
    for match in _CALL_RE.finditer(text):
        found.add(match.group(1))
    for match in _QUOTED_RE.finditer(text):
        if match.group(1) not in AMBIGUOUS:
            found.add(match.group(1))
    if _is_script_config(path):
        for match in _SCRIPT_STRING_RE.finditer(text):
            found.add(match.group(1))
    if _is_shell_file(path):
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        for match in _SHELL_RE.finditer(code):
            found.add(match.group(1))
    return found


def _candidate_files(current: Path):
    for directory, dir_names, file_names in os.walk(current):
        dir_names[:] = sorted(name for name in dir_names if name not in SKIP_DIRS and not name.startswith(".git"))
        for file_name in sorted(file_names):
            path = Path(directory) / file_name
            if path.suffix.lower() in CODE_SUFFIXES or file_name.lower() in CODE_NAMES:
                yield path


def scan_commands(current: Path) -> dict[str, str]:
    """Well-known commands called by the code in `current`, with the first file that calls each.

    Bounded: at most MAX_FILES files, each under MAX_FILE_BYTES, MAX_TOTAL_BYTES in all.
    """
    found: dict[str, str] = {}
    scanned = total = 0
    if not current.is_dir():
        return found
    for path in _candidate_files(current):
        if scanned >= MAX_FILES or total >= MAX_TOTAL_BYTES:
            break
        try:
            if path.is_symlink() or not path.is_file():
                continue
            size = path.stat().st_size
            if size == 0 or size >= MAX_FILE_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        scanned += 1
        total += len(data)
        if b"\0" in data[:2048]:
            continue
        for command in commands_in_text(data.decode("utf-8", errors="replace"), path):
            found.setdefault(command, path.relative_to(current).as_posix())
    return found


def suggest_tools(
    current: Path,
    *,
    packages: Sequence[object] = (),
    system_names: Sequence[str] = (),
    registry_names: Sequence[str] = (),
    package_commands: Mapping[str, Sequence[str]] | None = None,
) -> list[dict[str, object]]:
    """Packages to suggest for the code in `current`: one per package, with the commands that led to it.

    Skipped: packages already declared (`packages` items have a `name`), commands already provided by a declared
    package (`package_commands`) or by a server binary (`system_names`), and packages the registry does not know
    (checked only when `registry_names` is available).
    """
    declared = {str(getattr(package, "name", package)) for package in packages}
    provided = {command for commands in (package_commands or {}).values() for command in commands} | set(system_names)
    known = set(registry_names)
    suggestions: dict[str, dict[str, object]] = {}
    for command, source in sorted(scan_commands(current).items()):
        package = KNOWN_BINARIES[command]
        if package in declared or command in provided or (known and package not in known):
            continue
        entry = suggestions.setdefault(package, {"package": package, "commands": [], "source": source})
        entry["commands"].append(command)  # type: ignore[union-attr]
    return list(suggestions.values())
