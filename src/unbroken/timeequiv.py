"""Treating "the current time" as the same value across runs.

A response recorded on Monday says ``"created_at": "2026-12-14T10:00:03Z"``.
The same request replayed on Friday says ``"2026-12-18T16:41:55Z"``. Both mean
"now", so they shouldn't be reported as a change. A fixed date from seed data
(``"2024-05-01"``) never moves, so it compares literally.

The rule: if two values differ, find every timestamp in each, require the
surrounding text to be identical, and compare each timestamp by its distance
from the moment its request was made. The same distance (within two minutes;
plain dates by whole days) means the same behaviour. That also covers values
like "expires in 30 days".
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime

TOLERANCE_SECONDS = 120.0
DATE_TOLERANCE_SECONDS = 0.0  # dates compare by whole days, in UTC or local terms

_ISO = (
    r"\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d{1,9})?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?)?"
)
_HTTP = (
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{1,2}[ -]"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[ -]\d{2,4} "
    r"\d{2}:\d{2}:\d{2} (?:GMT|UTC|[+-]\d{4})"
)
TIME_RE = re.compile(rf"(?<![\w.])(?:{_HTTP}|{_ISO})(?![\w])")


def parse_time(text: str) -> datetime | date | None:
    text = text.strip()
    if text[:1].isalpha():
        try:
            return parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
    if len(text) == 10:
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    cleaned = text.replace(",", ".")
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    match = re.match(r"^(.*?)(\.\d+)?([+-]\d{2}(?::?\d{2})?)?$", cleaned)
    if match:
        head, frac, tz = match.groups()
        if frac:  # Python 3.10 only accepts exactly 3 or 6 fractional digits
            frac = "." + frac[1:7].ljust(6, "0")
        if tz and ":" not in tz:
            tz = f"{tz[:3]}:{tz[3:] or '00'}"
        cleaned = f"{head}{frac or ''}{tz or ''}"
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError:
        return None


def _offsets(value: datetime | date, at: datetime) -> list[float | None]:
    """Seconds between ``value`` and ``at`` in two frames: UTC and local wall time.

    Naive values could be either (``datetime.utcnow()`` vs ``datetime.now()``), so
    both readings are kept and compared frame by frame.
    """
    at_utc = at.astimezone(timezone.utc)
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            seconds = (value - at).total_seconds()
            return [seconds, seconds]
        return [
            (value - at_utc.replace(tzinfo=None)).total_seconds(),
            (value - at.replace(tzinfo=None)).total_seconds(),
        ]
    return [
        float((value - at_utc.date()).days * 86_400),
        float((value - at.date()).days * 86_400),
    ]


def _same_moment(a: datetime | date, at_a: datetime, b: datetime | date, at_b: datetime) -> bool:
    if type(a) is not type(b):
        return False
    if (
        isinstance(a, datetime)
        and isinstance(b, datetime)
        and (a.tzinfo is None) != (b.tzinfo is None)
    ):
        return False
    tolerance = DATE_TOLERANCE_SECONDS if not isinstance(a, datetime) else TOLERANCE_SECONDS
    for off_a, off_b in zip(_offsets(a, at_a), _offsets(b, at_b)):
        if off_a is not None and off_b is not None and abs(off_a - off_b) <= tolerance:
            return True
    return False


def strings_equivalent(a: str, at_a: datetime | None, b: str, at_b: datetime | None) -> bool:
    if a == b:
        return True
    if at_a is None or at_b is None:
        return False
    found_a = list(TIME_RE.finditer(a))
    if not found_a:
        return False
    found_b = list(TIME_RE.finditer(b))
    if len(found_a) != len(found_b):
        return False
    pos_a = pos_b = 0
    for ma, mb in zip(found_a, found_b):
        if a[pos_a : ma.start()] != b[pos_b : mb.start()]:
            return False
        if ma.group() != mb.group():
            ta, tb = parse_time(ma.group()), parse_time(mb.group())
            if ta is None or tb is None or not _same_moment(ta, at_a, tb, at_b):
                return False
        pos_a, pos_b = ma.end(), mb.end()
    return a[pos_a:] == b[pos_b:]


def _epoch_seconds(value: float) -> float | None:
    magnitude = abs(value)
    if 1e9 <= magnitude < 1e10:
        return float(value)
    if 1e12 <= magnitude < 1e13:
        return value / 1000.0
    return None


def numbers_equivalent(a: float, at_a: datetime | None, b: float, at_b: datetime | None) -> bool:
    if a == b:
        return True
    if at_a is None or at_b is None:
        return False
    sa, sb = _epoch_seconds(a), _epoch_seconds(b)
    if sa is None or sb is None:
        return False
    if (abs(a) >= 1e12) != (abs(b) >= 1e12):  # seconds became milliseconds: a real change
        return False
    return abs((sa - at_a.timestamp()) - (sb - at_b.timestamp())) <= TOLERANCE_SECONDS


def parse_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def now_local() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def format_at(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds")


__all__ = [
    "TIME_RE",
    "format_at",
    "now_local",
    "numbers_equivalent",
    "parse_at",
    "parse_time",
    "strings_equivalent",
]
