from __future__ import annotations

from pathlib import Path

from nodock.services.paths import ensure_inside

MAX_LOG_BYTES = 250_000


def tail_text(path: Path, *, max_bytes: int = MAX_LOG_BYTES) -> str:
    if not path.exists():
        return ""
    if not path.is_file():
        return ""

    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > max_bytes:
            handle.seek(-max_bytes, 2)
            prefix = b"[log truncated]\n"
        else:
            prefix = b""
        data = prefix + handle.read()
    return data.decode("utf-8", errors="replace")


def safe_tail(path: Path, parent: Path, *, max_bytes: int = MAX_LOG_BYTES) -> str:
    ensure_inside(path, parent)
    return tail_text(path, max_bytes=max_bytes)


def app_log_path(app_root: Path, stream: str) -> Path:
    match stream:
        case "stdout":
            return app_root / "logs" / "stdout.log"
        case "stderr":
            return app_root / "logs" / "stderr.log"
        case _:
            raise ValueError("Stream log invalide.")


def combined_app_logs(app_root: Path) -> str:
    stdout = safe_tail(app_log_path(app_root, "stdout"), app_root)
    stderr = safe_tail(app_log_path(app_root, "stderr"), app_root)
    parts: list[str] = []
    if stdout:
        parts.append("== stdout ==\n" + stdout)
    if stderr:
        parts.append("== stderr ==\n" + stderr)
    return "\n\n".join(parts)

