"""Fast integer-only UTC <-> US/Eastern helpers for the paper engine hot loop.

Everything is integer arithmetic on nanoseconds since the epoch (UTC) plus a precomputed table of the
US/Eastern UTC-offset changes, so no per-bar ``pandas``/``zoneinfo`` object is created.

Definitions
-----------
* ``et_minute``  - ET minute of day (0..1439) of a bar-OPEN timestamp.
* ``et_date``    - ET calendar date as a day ordinal since 1970-01-01 (``int``).
* trading date   - ``et_date + 1`` for bars opening at 18:00 ET or later (the Globex session that opens at
  18:00 ET belongs to the next calendar day's trading date; the same convention as the research worlds).
"""

from __future__ import annotations

import bisect
import datetime as _dt
from functools import lru_cache
from zoneinfo import ZoneInfo

__all__ = ["NS_PER_MIN", "NS_PER_DAY", "et_parts", "trading_date", "et_to_utc_ns", "date_from_ord", "ord_from_date",
           "iso_utc", "offset_minutes_at"]

NS_PER_MIN = 60_000_000_000
NS_PER_DAY = 86_400_000_000_000
_ET = ZoneInfo("America/New_York")
_UTC = _dt.timezone.utc
_EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_UTC)
TRADING_DAY_START_MIN = 18 * 60


@lru_cache(maxsize=1)
def _table() -> tuple[tuple[int, ...], tuple[int, ...]]:
    """(transition instants in UTC ns, offset minutes in force from each instant). Index 0 is "before the first"."""

    def off(ts: _dt.datetime) -> int:
        return int(ts.astimezone(_ET).utcoffset().total_seconds() // 60)

    start = _dt.datetime(2000, 1, 1, tzinfo=_UTC)
    trans: list[int] = []
    offs: list[int] = [off(start)]
    day = start
    prev = offs[0]
    for _ in range(366 * 45):
        nxt = day + _dt.timedelta(days=1)
        o = off(nxt)
        if o != prev:
            lo, hi = day, nxt                       # bisect the hour of the change
            while (hi - lo) > _dt.timedelta(minutes=1):
                mid = lo + (hi - lo) / 2
                mid = mid.replace(second=0, microsecond=0)
                if mid <= lo:
                    break
                if off(mid) == prev:
                    lo = mid
                else:
                    hi = mid
            trans.append(int((hi - _EPOCH) // _dt.timedelta(microseconds=1)) * 1000)
            offs.append(o)
            prev = o
        day = nxt
    return tuple(trans), tuple(offs)


def offset_minutes_at(ts_ns: int) -> int:
    trans, offs = _table()
    return offs[bisect.bisect_right(trans, ts_ns)]


def et_parts(ts_ns: int) -> tuple[int, int]:
    """``(et_minute_of_day, et_date_ordinal)`` of a UTC nanosecond timestamp."""

    trans, offs = _table()
    m = ts_ns // NS_PER_MIN + offs[bisect.bisect_right(trans, ts_ns)]
    return m % 1440, m // 1440


def trading_date(et_minute: int, et_date: int) -> int:
    return et_date + 1 if et_minute >= TRADING_DAY_START_MIN else et_date


def et_to_utc_ns(et_date: int, et_minute: int) -> int:
    """UTC ns of ET wall-clock ``(date ordinal, minute of day)``. Valid for non-ambiguous local times (all RTH minutes)."""

    local = (et_date * 1440 + et_minute) * NS_PER_MIN
    for off in (-240, -300):                          # EDT then EST: first one that is consistent with the table
        t = local - off * NS_PER_MIN
        if offset_minutes_at(t) == off:
            return t
    raise ValueError("nonexistent ET local time")


def date_from_ord(d: int) -> _dt.date:
    return _dt.date.fromordinal(d + 719163)


def ord_from_date(d: _dt.date) -> int:
    return d.toordinal() - 719163


def iso_utc(ts_ns: int) -> str:
    """``YYYY-MM-DDTHH:MM:SSZ`` of a minute-resolution UTC timestamp (deterministic, no locale)."""

    s = ts_ns // 1_000_000_000
    d = _EPOCH + _dt.timedelta(seconds=s)
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")
