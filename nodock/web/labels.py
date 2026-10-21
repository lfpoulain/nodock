"""French UI labels and the Jinja filters that format values for display.

The labels are the single source for status words: templates use them through the `ui_labels`
global and the macros of `_macros.html`, scripts through `window.NODOCK_LABELS` (`NoDock.labels`).
UI text stays French without accents (project convention).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from nodock.services.run_mode import RUN_MODE_LABELS

# Process status of an app (display status, see helpers.app_state).
STATUS_LABELS: dict[str, str] = {
    "running": "en marche",
    "starting": "demarrage",
    "stopped": "arrete",
    "crashed": "plante",
    "finished": "termine",
    "scheduled": "planifie",
    "deploying": "deploy en cours",
    "deleting": "suppression",
    "draft": "jamais deploye",
}
# Shown after "planifie" on a cron app: "planifie (prochaine execution 14:30)".
NEXT_RUN_LABEL = "prochaine execution"
# Statuses whose badge carries a pulsing dot.
STATUS_DOTS = frozenset({"running", "starting", "deploying"})

JOB_LABELS: dict[str, str] = {
    "queued": "en attente",
    "running": "en cours",
    "success": "reussi",
    "failed": "echoue",
    "cancelled": "annule",
}
JOB_DOTS = frozenset({"queued", "running"})

# Language of an app (deployed, or prepared before a first deploy).
RUNTIME_LABELS: dict[str, str] = {
    "python": "Python",
    "node": "Node",
    "static": "Site statique",
    "auto": "Auto",
}

# Result of the last deploy, shown apart from the process status (SPEC S11).
DEPLOY_RESULT_LABELS: dict[str, str] = {
    "success": "reussi",
    "failed": "echoue",
    "running": "en cours",
}
ROLLED_BACK_SUFFIX = " - version precedente restauree"

# Deployment.trigger values.
TRIGGER_LABELS: dict[str, str] = {
    "manual": "Deploy",
    "git-update": "Deploy",
    "manual-clean-data": "Deploy (donnees effacees)",
    "restore": "Restauration",
}

# Snapshot.trigger values.
SNAPSHOT_TRIGGER_LABELS: dict[str, str] = {
    "manual": "manuelle",
    "pre-deploy": "avant deploy",
    "pre-restore": "avant restauration",
}

# State of a variable or field compared with the deployed version: (label, chip kind).
CHANGE_LABELS: dict[str, tuple[str, str]] = {
    "added": ("nouveau", "new"),
    "changed": ("modifie", "pending"),
    "removed": ("supprime", "danger"),
    "unchanged": ("inchange", "muted"),
}
CHANGE_ALIASES = {
    "new": "added",
    "nouveau": "added",
    "modifie": "changed",
    "supprime": "removed",
    "inchange": "unchanged",
}

# Scope of a form: what it changes and when (SPEC S1).
SCOPE_LABELS: dict[str, tuple[str, str]] = {
    "next": ("Au prochain deploy", "pending"),
    "now": ("Applique immediatement", "ok"),
}

# Keys whose values are typed into password fields and masked by default.
SECRET_KEY_PATTERN = r"KEY|TOKEN|SECRET|PASS|PWD|PRIVATE|CREDENTIAL"
SECRET_KEY_RE = re.compile(SECRET_KEY_PATTERN, re.IGNORECASE)

# Exposed to every template as `ui_labels` and to scripts as `window.NODOCK_LABELS`.
UI_LABELS: dict[str, object] = {
    "status": STATUS_LABELS,
    "next_run": NEXT_RUN_LABEL,
    "run_mode": RUN_MODE_LABELS,
    "status_dots": sorted(STATUS_DOTS),
    "job": JOB_LABELS,
    "job_dots": sorted(JOB_DOTS),
    "runtime": RUNTIME_LABELS,
    "deploy_result": DEPLOY_RESULT_LABELS,
    "rolled_back_suffix": ROLLED_BACK_SUFFIX,
    "trigger": TRIGGER_LABELS,
    "snapshot_trigger": SNAPSHOT_TRIGGER_LABELS,
    "change": {key: label for key, (label, _kind) in CHANGE_LABELS.items()},
    "scope": {key: label for key, (label, _kind) in SCOPE_LABELS.items()},
    "secret_key_pattern": SECRET_KEY_PATTERN,
}

SHORT_TIME_FORMAT = "%d/%m %H:%M"
FULL_TIME_FORMAT = "%d/%m/%Y %H:%M:%S"
CLOCK_TIME_FORMAT = "%H:%M"
EMPTY_VALUE = "-"


def status_label(status: str, next_run: object = None) -> str:
    """The French word of a display status; a scheduled app adds when it runs next (`localtime` format)."""
    label = STATUS_LABELS.get(status, status or "inconnu")
    if status == "scheduled" and next_run:
        return f"{label} ({NEXT_RUN_LABEL} {localtime(next_run)})"
    return label


def exit_code_label(code: object) -> str:
    """`code 0 (succes)` / `code 3 (echec)` for the exit code PM2 recorded; `-` when unknown."""
    if isinstance(code, bool) or not isinstance(code, int):
        return EMPTY_VALUE
    return f"code {code} (succes)" if code == 0 else f"code {code} (echec)"


def is_secret_key(key: str) -> bool:
    return bool(SECRET_KEY_RE.search(key or ""))


def change_state(state: str) -> str:
    """Canonical change state (added, changed, removed, unchanged) from a code or a French word."""
    clean = (state or "").strip().lower()
    return CHANGE_ALIASES.get(clean, clean)


def to_local_datetime(value: object) -> datetime | None:
    """A datetime in the server's local timezone. The database stores naive UTC values (SPEC S13)."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone()


def change_chip_info(state: str) -> tuple[str, str]:
    """(label, chip kind) of a variable or field state, for the `change_chip` macro."""
    return CHANGE_LABELS.get(change_state(state), (state or EMPTY_VALUE, "muted"))


def isotime(value: object) -> str:
    """Jinja filter: ISO 8601 timestamp with the server's UTC offset, for the `datetime` attribute."""
    local = to_local_datetime(value)
    return local.isoformat(timespec="seconds") if local else ""


def localtime(value: object, fmt: str = "short") -> str:
    """Jinja filter: `dd/mm HH:MM` (short), `dd/mm/YYYY HH:MM:SS` (full) or `HH:MM` (time), in server local time."""
    local = to_local_datetime(value)
    if local is None:
        return EMPTY_VALUE
    return local.strftime({"full": FULL_TIME_FORMAT, "time": CLOCK_TIME_FORMAT}.get(fmt, SHORT_TIME_FORMAT))


def duration(value: object) -> str:
    """Jinja filter: `42 s`, `3 min 5 s`, `1 h 2 min`."""
    if isinstance(value, timedelta):
        value = value.total_seconds()
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return EMPTY_VALUE
    seconds = int(round(value))
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds} s" if seconds else f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def filesize(value: object) -> str:
    """Jinja filter: `512 octets`, `12,4 Mo` (binary units, French decimal comma)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return EMPTY_VALUE
    if value < 1024:
        return f"{int(value)} octet" if int(value) <= 1 else f"{int(value)} octets"
    size = float(value)
    for unit in ("Ko", "Mo", "Go"):
        size /= 1024
        if size < 1024:
            break
    else:
        size /= 1024
        unit = "To"
    return f"{size:.1f} {unit}".replace(".", ",")
