"""Turn muse.ai's "Weekly limit resets on Dec 27" into a point in time."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH_DAY = re.compile(r"\b([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})\b")
_DAY_MONTH = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3})[a-z]*\b")
_CJK = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_CLOCK = re.compile(r"\b(\d{1,2}):(\d{2})\s*([AP]M)?|\b(\d{1,2})\s*([AP]M)\b", re.IGNORECASE)
_MAX_AHEAD = timedelta(days=14)
_MAX_PAST = timedelta(days=2)


def _month_day(text: str) -> tuple[int, int] | None:
    if m := _CJK.search(text):
        return int(m.group(1)), int(m.group(2))
    for pattern, month, day in ((_MONTH_DAY, 1, 2), (_DAY_MONTH, 2, 1)):
        for m in pattern.finditer(text):
            if (name := m.group(month).lower()) in _MONTHS:
                return _MONTHS.index(name) + 1, int(m.group(day))
    return None


def _clock(text: str) -> tuple[int, int]:
    m = _CLOCK.search(text)
    if not m:
        return 0, 0
    hour, minute = int(m.group(1) or m.group(4)), int(m.group(2) or 0)
    half = (m.group(3) or m.group(5) or "").upper()
    if half:
        hour = hour % 12 + (12 if half == "PM" else 0)
    return hour, minute


def reset_time(text: str | None, now: float) -> float | None:
    """Unix time of a weekly reset such as ``Dec 27``: the start of that day in local time
    unless the text gives a clock time. The page shows no year, so the nearest one is
    taken. None when unreadable or implausible for a weekly limit."""
    found = _month_day(text or "")
    if found is None:
        return None
    today = datetime.fromtimestamp(now)
    hour, minute = _clock(text or "")
    for year in (today.year, today.year + 1, today.year - 1):
        try:
            when = datetime(year, *found, hour, minute)
        except ValueError:  # Feb 30, 25:00, ...
            continue
        if today - _MAX_PAST <= when <= today + _MAX_AHEAD:
            return when.timestamp()
    return None
