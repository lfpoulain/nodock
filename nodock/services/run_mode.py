"""Run mode of an app (``start.mode``) and the 5-field cron expressions of scheduled apps.

- ``service``: a long-running process that PM2 restarts when it crashes (the default);
- ``once``: a script that runs at each deploy / start and may exit; PM2 never restarts it;
- ``cron``: like ``once``, plus a run at every tick of ``start.cron`` (PM2 ``cron_restart``).

The cron reader accepts the classic fields ``minute hour day-of-month month day-of-week`` with
``*``, lists, ranges, steps and month/weekday names. It exists to validate the expression before
PM2 sees it and to tell the user when the next run happens.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

SERVICE = "service"
ONCE = "once"
CRON = "cron"
RUN_MODES = (SERVICE, ONCE, CRON)
DEFAULT_RUN_MODE = SERVICE
# How the modes are named in the UI (French, no accents).
RUN_MODE_LABELS: dict[str, str] = {
    SERVICE: "service (reste en marche)",
    ONCE: "une fois (script qui se termine)",
    CRON: "planifie (cron)",
}
RUN_MODE_CHOICES: tuple[tuple[str, str], ...] = (
    (SERVICE, "Service - reste en marche, redemarre s'il plante"),
    (ONCE, "Une fois - script qui se termine"),
    (CRON, "Planifie - script relance selon une planification"),
)

_FIELDS = (
    ("minute", 0, 59, None),
    ("heure", 0, 23, None),
    ("jour du mois", 1, 31, None),
    ("mois", 1, 12, {name: index for index, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}),
    ("jour de la semaine", 0, 7, {name: index for index, name in enumerate(
        ("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}),
)
_TOKEN_RE = re.compile(r"^[A-Za-z0-9*/,\-]+$")
# Longest search for the next run: covers a 29 February schedule.
_SEARCH_DAYS = 366 * 5 + 2


class CronError(ValueError):
    """A cron expression that cannot be used; the message is French and ready to show."""


def normalize_run_mode(value: object) -> str | None:
    """The canonical mode for a typed value, or None when it is not a known mode."""
    clean = str(value or "").strip().lower()
    return clean if clean in RUN_MODES else None


@dataclass(frozen=True)
class CronSchedule:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday ... 6 = Saturday

    def day_matches(self, day: datetime) -> bool:
        # PM2's cron requires the day of the month AND the weekday to match (not Vixie's "either").
        return day.month in self.months and day.day in self.days and (day.weekday() + 1) % 7 in self.weekdays

    def next_run(self, after: datetime) -> datetime | None:
        """First matching minute strictly after `after` (a naive local time), or None within five years."""
        start = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        day = start.replace(hour=0, minute=0)
        for offset in range(_SEARCH_DAYS):
            current = day + timedelta(days=offset)
            if not self.day_matches(current):
                continue
            for hour in sorted(self.hours):
                for minute in sorted(self.minutes):
                    candidate = current.replace(hour=hour, minute=minute)
                    if candidate >= start:
                        return candidate
        return None


def parse_cron(expression: str) -> CronSchedule:
    """Parse a 5-field cron expression; raise CronError with a French message when it is invalid."""
    text = str(expression or "").strip()
    if not text:
        raise CronError("la planification est vide.")
    parts = text.split()
    if len(parts) != len(_FIELDS):
        raise CronError(f"5 champs attendus (minute heure jour mois jour-semaine), {len(parts)} trouves.")
    values = [_parse_field(part, label, low, high, names) for part, (label, low, high, names) in zip(parts, _FIELDS)]
    weekdays = frozenset(day % 7 for day in values[4])
    return CronSchedule(minutes=values[0], hours=values[1], days=values[2], months=values[3], weekdays=weekdays)


def validate_cron(expression: str) -> str:
    """The expression with its fields separated by single spaces; raise CronError when invalid."""
    parse_cron(expression)
    return " ".join(str(expression).split())


def cron_problem(expression: str | None) -> str | None:
    """The reason an expression cannot be used, or None when it is valid."""
    try:
        parse_cron(expression or "")
    except CronError as exc:
        return str(exc)
    return None


def run_mode_problem(run_mode: str | None, cron: str | None, runtime_type: str | None = None) -> str | None:
    """Why a run mode cannot be deployed (French message), or None. A cron mode needs a usable schedule."""
    mode = run_mode or DEFAULT_RUN_MODE
    if mode not in RUN_MODES:
        return f"Type d'execution invalide: {mode}."
    if mode != SERVICE and runtime_type == "static":
        return "Un site statique est toujours un service: choisis le type d'execution service."
    if mode == CRON:
        problem = cron_problem(cron)
        if problem:
            return f"Planification (start.cron) invalide: {problem}"
    return None


def next_cron_run(expression: str | None, after: datetime | None = None) -> datetime | None:
    """Next run of a valid expression after `after` (default now), as an aware local datetime; None if unusable."""
    try:
        schedule = parse_cron(expression or "")
    except CronError:
        return None
    reference = (after or datetime.now().astimezone()).astimezone()
    following = schedule.next_run(reference.replace(tzinfo=None))
    return following.astimezone() if following else None


def _parse_field(text: str, label: str, low: int, high: int, names: dict[str, int] | None) -> frozenset[int]:
    if not _TOKEN_RE.match(text):
        raise CronError(f"{label}: caracteres non autorises dans '{text}'.")
    selected: set[int] = set()
    for item in text.split(","):
        if not item:
            raise CronError(f"{label}: element vide dans '{text}'.")
        base, slash, step_text = item.partition("/")
        step = 1
        if slash:
            if not step_text.isdigit() or int(step_text) < 1:
                raise CronError(f"{label}: pas invalide dans '{item}'.")
            step = int(step_text)
        if base == "*":
            start, end = low, high
            if label == "jour de la semaine":
                end = 6
        elif "-" in base:
            first, _, last = base.partition("-")
            start, end = _number(first, label, low, high, names), _number(last, label, low, high, names)
            if start > end:
                raise CronError(f"{label}: intervalle a l'envers dans '{item}'.")
        else:
            start = _number(base, label, low, high, names)
            end = high if slash else start
        selected.update(range(start, end + 1, step))
    return frozenset(selected)


def _number(token: str, label: str, low: int, high: int, names: dict[str, int] | None) -> int:
    if names and token.lower() in names:
        return names[token.lower()]
    if not token.isdigit():
        raise CronError(f"{label}: valeur inconnue '{token}'.")
    value = int(token)
    if not low <= value <= high:
        raise CronError(f"{label}: {value} hors de {low}-{high}.")
    return value
