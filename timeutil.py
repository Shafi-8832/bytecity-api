"""Timestamp parsing and Dhaka-clock helpers.

All timestamps in the contest are whole-second Bangladesh time
(``YYYY-MM-DDTHH:MM:SS+06:00``).  Anything that does not parse is a malformed
timestamp and therefore ``INVALID_FIELD``.
"""

import re
from datetime import datetime, date, timedelta, timezone

DHAKA = timezone(timedelta(hours=6))

_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})?$"
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_ts(value):
    """Return an aware ``datetime``, or ``None`` if *value* is not a timestamp."""
    if not isinstance(value, str) or not _TS_RE.match(value):
        return None
    text = value.replace("Z", "+00:00").replace("z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=DHAKA)
    return parsed


def parse_date(value):
    """Return a ``date``, or ``None`` if *value* is not a ``YYYY-MM-DD`` date."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def dhaka(moment):
    return moment.astimezone(DHAKA)


def hour_key(moment):
    """The Dhaka-clock hour a moment falls in, as a (date, hour) pair."""
    local = dhaka(moment)
    return (local.date(), local.hour)


def full_minutes_between(earlier, later):
    """Whole minutes from *earlier* to *later*, rounded down."""
    return int((later - earlier).total_seconds() // 60)
