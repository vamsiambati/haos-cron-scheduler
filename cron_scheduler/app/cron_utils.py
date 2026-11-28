"""Pure-Python 5-field cron expression parser, interval alias helper, and slug utilities."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Set

try:
    from zoneinfo import ZoneInfo  # Python 3.9+
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

CRON_MACROS: Dict[str, str] = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}

EVERY_RE = re.compile(r"^@every\s+(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours)$", re.IGNORECASE)

MONTH_NAMES: Dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

DOW_NAMES: Dict[str, int] = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}


def slugify_name(name: str) -> str:
    """Convert a job name to a Home Assistant safe entity slug."""
    slug = re.sub(r"[^a-z0-9]+", "_", (name or "job").lower()).strip("_")
    return slug[:60] or "job"


def expand_cron_alias(raw: str) -> str:
    """Expand @hourly/@daily/@every 5m aliases into standard 5-field cron."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("Cron expression cannot be empty")
    low = cleaned.lower()
    if low in CRON_MACROS:
        return CRON_MACROS[low]
    m = EVERY_RE.match(low)
    if m:
        amount = int(m.group(1))
        unit = m.group(2)[0]
        if amount <= 0:
            raise ValueError("@every interval must be positive")
        if unit == "m":
            if amount > 59:
                raise ValueError("@every minute intervals above 59m must use hours or standard cron")
            return f"*/{amount} * * * *"
        if amount > 23:
            raise ValueError("@every hour intervals above 23h must use standard cron")
        return f"0 */{amount} * * *"
    return cleaned


def get_tz(tz_name: str):
    """Return a tzinfo object for an IANA timezone name."""
    name = (tz_name or "UTC").strip()
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    try:
        import pytz  # Optional fallback if zoneinfo/tzdata is unavailable

        return pytz.timezone(name)
    except Exception as exc:
        raise ValueError(f"Unknown timezone: {tz_name!r}") from exc


def _parse_token_value(token: str, min_val: int, max_val: int, names: Dict[str, int], is_dow: bool) -> int:
    low = token.strip().lower()
    if low in names:
        val = names[low]
    else:
        try:
            val = int(low)
        except ValueError as exc:
            raise ValueError(f"Invalid cron value: {token!r}") from exc
    if is_dow and val == 7:
        val = 0
    if val < min_val or val > max_val:
        raise ValueError(f"Cron value {val} out of range [{min_val}, {max_val}]")
    return val


def _parse_field(field: str, min_val: int, max_val: int, names: Dict[str, int], is_dow: bool = False) -> Set[int]:
    field = field.strip()
    if not field:
        raise ValueError("Empty cron field")

    result: Set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Invalid empty list item in {field!r}")

        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            try:
                step = int(step_str)
            except ValueError as exc:
                raise ValueError(f"Invalid cron step: {step_str!r}") from exc
            if step <= 0:
                raise ValueError(f"Cron step must be positive: {step}")
        else:
            base = part

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            start_s, end_s = base.split("-", 1)
            start = _parse_token_value(start_s, min_val, max_val, names, is_dow)
            end = _parse_token_value(end_s, min_val, max_val, names, is_dow)
            if start > end:
                raise ValueError(f"Cron range start > end: {base!r}")
        else:
            val = _parse_token_value(base, min_val, max_val, names, is_dow)
            if "/" in part:
                start, end = val, max_val
            else:
                result.add(val)
                continue

        result.update(range(start, end + 1, step))

    if not result:
        raise ValueError(f"Cron field matched no values: {field!r}")
    return result


@dataclass(frozen=True)
class CronSchedule:
    """Compiled 5-field cron expression."""

    expression: str
    minutes: Set[int]
    hours: Set[int]
    days_of_month: Set[int]
    months: Set[int]
    days_of_week: Set[int]
    dom_wildcard: bool
    dow_wildcard: bool

    @classmethod
    def parse(cls, expr: str) -> "CronSchedule":
        expanded = expand_cron_alias(expr)
        parts = expanded.split()
        if len(parts) != 5:
            raise ValueError(
                f"Expected 5 cron fields (minute hour day month weekday) or a macro (@hourly/@daily/@every 5m), got {len(parts)}"
            )

        min_f, hour_f, dom_f, mon_f, dow_f = parts
        return cls(
            expression=expr.strip(),
            minutes=_parse_field(min_f, 0, 59, {}),
            hours=_parse_field(hour_f, 0, 23, {}),
            days_of_month=_parse_field(dom_f, 1, 31, {}),
            months=_parse_field(mon_f, 1, 12, MONTH_NAMES),
            days_of_week=_parse_field(dow_f, 0, 6, DOW_NAMES, is_dow=True),
            dom_wildcard=dom_f.strip() == "*",
            dow_wildcard=dow_f.strip() == "*",
        )

    def matches(self, dt: datetime) -> bool:
        """Return True if the localized datetime matches this cron schedule (minute precision)."""
        if dt.minute not in self.minutes or dt.hour not in self.hours or dt.month not in self.months:
            return False

        cron_dow = (dt.weekday() + 1) % 7
        dom_ok = dt.day in self.days_of_month
        dow_ok = cron_dow in self.days_of_week

        if not self.dom_wildcard and not self.dow_wildcard:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def next_run_after(self, after: datetime, tz_name: str = "UTC") -> datetime:
        """Compute the next localized datetime strictly after `after` (at least next minute)."""
        tz = get_tz(tz_name)
        if after.tzinfo is None:
            localized = after.replace(tzinfo=timezone.utc).astimezone(tz)
        else:
            localized = after.astimezone(tz)

        candidate = localized.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = candidate + timedelta(days=366 * 4)

        while candidate < limit:
            if candidate.month not in self.months:
                if candidate.month == 12:
                    candidate = candidate.replace(year=candidate.year + 1, month=1, day=1, hour=0, minute=0)
                else:
                    candidate = candidate.replace(month=candidate.month + 1, day=1, hour=0, minute=0)
                continue

            cron_dow = (candidate.weekday() + 1) % 7
            dom_ok = candidate.day in self.days_of_month
            dow_ok = cron_dow in self.days_of_week
            day_ok = (dom_ok or dow_ok) if (not self.dom_wildcard and not self.dow_wildcard) else (dom_ok and dow_ok)
            if not day_ok:
                candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
                continue

            if candidate.hour not in self.hours:
                candidate = (candidate + timedelta(hours=1)).replace(minute=0)
                continue

            if candidate.minute in self.minutes:
                return candidate

            candidate += timedelta(minutes=1)

        raise ValueError(f"Cron expression {self.expression!r} has no upcoming run within 4 years")


def next_n_runs(expr: str, tz_name: str = "UTC", count: int = 5, start: datetime | None = None) -> List[datetime]:
    """Validate a cron expression and return the next `count` scheduled datetimes."""
    sched = CronSchedule.parse(expr)
    current = start or datetime.now(timezone.utc)
    runs: List[datetime] = []
    for _ in range(count):
        nxt = sched.next_run_after(current, tz_name)
        runs.append(nxt)
        current = nxt
    return runs
