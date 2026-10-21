from __future__ import annotations

import re
from pathlib import Path

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,159}$")
MAX_ENV_TEXT_BYTES = 64 * 1024
RESERVED_RUNTIME_KEYS = {
    "PORT",
    "NODOCK_APP_NAME",
    "NODOCK_APP_ROOT",
    "NODOCK_APP_CURRENT",
    "NODOCK_APP_DATA",
    "NODOCK_APP_LOGS",
    "NODOCK_RUNTIME_TYPE",
    "NODOCK_RUNTIME_VERSION",
}
# Escapes understood inside double quotes. quote_env_value only produces these.
_DOUBLE_QUOTE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_ESCAPE_RE = re.compile(r"\\(.)", re.DOTALL)


class EnvParseError(ValueError):
    pass


def is_reserved_env_key(key: str) -> bool:
    return key.strip() in RESERVED_RUNTIME_KEYS


def validate_env_key(key: str) -> str:
    clean_key = key.strip()
    if is_reserved_env_key(clean_key):
        if clean_key == "PORT":
            raise EnvParseError("PORT est reserve par Nodock. Modifie le champ Port NoDock de l'app.")
        raise EnvParseError(f"{clean_key} est reserve par Nodock et genere automatiquement.")
    if not ENV_KEY_RE.fullmatch(clean_key):
        raise EnvParseError(
            f"Nom de variable invalide: {key!r}. Utilise lettres, chiffres et underscore, sans commencer par un chiffre."
        )
    return clean_key


def parse_env_text(text: str, *, skip_reserved: bool = False, errors: list[str] | None = None) -> dict[str, str]:
    """Parse KEY=value lines.

    ``skip_reserved`` silently drops NoDock-owned keys (files written by NoDock or a repository);
    user input keeps the default so the reason is reported. When ``errors`` is given, invalid lines
    are skipped and described there instead of raising (used to display a damaged file).
    """

    if len(text.encode("utf-8")) > MAX_ENV_TEXT_BYTES:
        raise EnvParseError("Le bloc de variables est trop volumineux.")

    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()
        try:
            if "=" not in stripped:
                raise EnvParseError(f"Ligne {line_number}: format attendu KEY=value.")
            raw_key, raw_value = stripped.split("=", 1)
            if skip_reserved and is_reserved_env_key(raw_key.strip()):
                continue
            key = validate_env_key(raw_key)
            if key in values:
                raise EnvParseError(f"Variable dupliquee: {key}.")
        except EnvParseError as exc:
            if errors is None:
                raise
            errors.append(str(exc))
            continue
        values[key] = _parse_env_value(raw_value.strip())
    return values


def env_values_from_rows(keys: list[str], values: list[str]) -> dict[str, str]:
    """Validate editor rows (one key and one value per row); blank rows are ignored."""

    result: dict[str, str] = {}
    for index, raw_key in enumerate(keys):
        value = values[index] if index < len(values) else ""
        if not raw_key.strip():
            if value:
                raise EnvParseError("Une valeur n'a pas de nom de variable.")
            continue
        key = validate_env_key(raw_key)
        if key in result:
            raise EnvParseError(f"Variable dupliquee: {key}.")
        result[key] = value
    if len(render_env_text(result).encode("utf-8")) > MAX_ENV_TEXT_BYTES:
        raise EnvParseError("Le bloc de variables est trop volumineux.")
    return result


def render_env_text(values: dict[str, str]) -> str:
    if not values:
        return ""
    return "\n".join(f"{key}={quote_env_value(value)}" for key, value in sorted(values.items())) + "\n"


def render_runtime_env_file(values: dict[str, str], port: int, system_values: dict[str, str] | None = None) -> str:
    runtime_values = {"PORT": str(port), **(system_values or {})}
    lines = []
    for key, value in sorted(runtime_values.items()):
        if key in RESERVED_RUNTIME_KEYS:
            lines.append(f"{key}={quote_env_value(value)}")
    for key, value in sorted(values.items()):
        if key in RESERVED_RUNTIME_KEYS:
            continue
        lines.append(f"{key}={quote_env_value(value)}")
    return "\n".join(lines) + "\n"


def read_env_example(project_dir: Path) -> dict[str, str]:
    example_path = project_dir / ".env.example"
    if not example_path.exists():
        return {}
    return parse_env_text(example_path.read_text(encoding="utf-8"), skip_reserved=True)


def nodock_runtime_env(
    *,
    app_name: str,
    root: Path,
    current: Path,
    logs: Path,
    port: int | None,
    runtime_type: str | None,
    runtime_version: str | None,
) -> dict[str, str]:
    values = {
        "NODOCK_APP_NAME": app_name,
        "NODOCK_APP_ROOT": str(root),
        "NODOCK_APP_CURRENT": str(current),
        "NODOCK_APP_DATA": str(root / "data"),
        "NODOCK_APP_LOGS": str(logs),
        "NODOCK_RUNTIME_TYPE": runtime_type or "",
        "NODOCK_RUNTIME_VERSION": runtime_version or "",
    }
    if port is not None:
        values["PORT"] = str(port)
    return values


def _parse_env_value(value: str) -> str:
    value = _strip_inline_comment(value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        if value[0] == "'":
            return inner
        # One pass, so an escaped backslash followed by "n" stays a backslash and an "n".
        return _ESCAPE_RE.sub(lambda match: _DOUBLE_QUOTE_ESCAPES.get(match.group(1), match.group(0)), inner)
    return value


def _strip_inline_comment(value: str) -> str:
    quote: str | None = None
    escaped = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char in ("'", '"'):
            if quote == char:
                quote = None
            elif quote is None:
                quote = char
            continue
        if char == "#" and quote is None and (index == 0 or value[index - 1].isspace()):
            return value[:index]
    return value


def quote_env_value(value: str) -> str:
    if value == "":
        return ""
    needs_quotes = any(char.isspace() for char in value) or any(char in value for char in ('"', "'", "#", "\\"))
    if not needs_quotes:
        return value
    escaped = value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    escaped = escaped.replace('"', '\\"')
    return f'"{escaped}"'
