"""Exchange session schedule for the paper engine (schedule only - never prices).

``SessionCalendar`` answers: which ET dates are sessions, the first/last RTH bar-open minute of each under both
flags, and "the date N legacy sessions after D". In a replay it is DERIVED from the timestamps of the history being
replayed (a stand-in for the published CME holiday calendar, which is known in advance and carries no price
information); live use (task 5.3) must supply the real schedule through :meth:`SessionCalendar.from_rules`.

Flags (both exposed everywhere):

* correct  : bar-OPEN minute in ``[09:30, 16:00)``  (Round 9 / X2 ``is_rth``)
* legacy   : bar-OPEN minute in ``(09:30, 16:00]``  (Round 8 ``add_session_columns``: the bar stamped 16:00 is
  "the last bar", the bar stamped 09:30 is outside). Several legs were found with it.

A *valid* correct-flag session has at least 60 RTH bars (the research's rule); a *legacy* session is any date with
at least one legacy-flag bar.
"""

from __future__ import annotations

import bisect
import datetime as _dt
from typing import Iterable, Optional

import numpy as np

from tradingharness.timeutil import NS_PER_MIN, _table, date_from_ord, ord_from_date
from tradingharness.bar_types import DayInfo

__all__ = ["SessionCalendar", "RTH_OPEN_MIN", "RTH_CLOSE_MIN", "MIN_RTH_BARS"]

RTH_OPEN_MIN = 570      # 09:30
RTH_CLOSE_MIN = 960     # 16:00
MIN_RTH_BARS = 60


class SessionCalendar:
    def __init__(self, days: dict[int, DayInfo]):
        self._days = days
        self._leg_dates = sorted(d for d, i in days.items() if i.leg_idx >= 0)
        self._valid_dates = sorted(d for d, i in days.items() if i.valid)
        self.first_date = min(days) if days else None
        self.last_date = max(days) if days else None

    # ---------------------------------------------------------------- lookups
    def day(self, date_ord: int) -> Optional[DayInfo]:
        return self._days.get(date_ord)

    def __len__(self) -> int:
        return len(self._days)

    def legacy_session_after(self, date_ord: int, n: int) -> Optional[int]:
        """ET date ordinal of the legacy session ``n`` sessions after ``date_ord`` (None if beyond the calendar)."""

        i = bisect.bisect_left(self._leg_dates, date_ord)
        if i >= len(self._leg_dates) or self._leg_dates[i] != date_ord:
            return None
        j = i + n
        return self._leg_dates[j] if j < len(self._leg_dates) else None

    def valid_session_after(self, date_ord: int, n: int) -> Optional[int]:
        i = bisect.bisect_left(self._valid_dates, date_ord)
        if i >= len(self._valid_dates) or self._valid_dates[i] != date_ord:
            return None
        j = i + n
        return self._valid_dates[j] if j < len(self._valid_dates) else None

    # ---------------------------------------------------------------- builders
    @classmethod
    def from_ts_ns(cls, ts_ns: np.ndarray) -> "SessionCalendar":
        """Derive the schedule from sorted bar-open timestamps (UTC ns, int64). Uses timestamps only."""

        ts = np.asarray(ts_ns, dtype=np.int64)
        trans, offs = _table()
        idx = np.searchsorted(np.asarray(trans, dtype=np.int64), ts, side="right")
        off = np.asarray(offs, dtype=np.int64)[idx]
        mloc = ts // NS_PER_MIN + off
        minute = mloc % 1440
        date = mloc // 1440
        cor = (minute >= RTH_OPEN_MIN) & (minute < RTH_CLOSE_MIN)
        leg = (minute > RTH_OPEN_MIN) & (minute <= RTH_CLOSE_MIN)
        days: dict[int, DayInfo] = {}
        c_by: dict[int, tuple[int, int, int]] = {}
        l_by: dict[int, tuple[int, int]] = {}
        if cor.any():
            d, m = date[cor], minute[cor]
            ud, st = np.unique(d, return_index=True)
            en = np.r_[st[1:], len(d)] - 1
            for a, b, x in zip(st, en, ud):
                c_by[int(x)] = (int(m[a:b + 1].min()), int(m[a:b + 1].max()), int(b - a + 1))
        if leg.any():
            d, m = date[leg], minute[leg]
            ud, st = np.unique(d, return_index=True)
            en = np.r_[st[1:], len(d)] - 1
            for a, b, x in zip(st, en, ud):
                l_by[int(x)] = (int(m[a:b + 1].min()), int(m[a:b + 1].max()))
        all_dates = sorted(set(c_by) | set(l_by))
        si = li = 0
        for dd in all_dates:
            f, l, n = c_by.get(dd, (-1, -1, 0))
            lf, ll = l_by.get(dd, (-1, -1))
            valid = n >= MIN_RTH_BARS
            days[dd] = DayInfo(dd, f, l, n, valid, lf, ll, si if valid else -1, li if ll >= 0 else -1)
            si += 1 if valid else 0
            li += 1 if ll >= 0 else 0
        return cls(days)

    @classmethod
    def from_rules(cls, start: _dt.date, end: _dt.date, holidays: Iterable[_dt.date] = (),
                   early_close_last_min: Optional[dict[_dt.date, int]] = None,
                   halted_legacy_last: bool = False) -> "SessionCalendar":
        """A schedule from explicit rules (the live-use constructor; 5.3 supplies the real holiday list).

        Weekdays are sessions unless listed in ``holidays``; the last correct-flag bar-open is 15:59 (959) unless an
        early close overrides it (``{date: last bar-open minute}``). The legacy last stamp is the correct one + 1.
        """

        hol = set(holidays)
        early = early_close_last_min or {}
        days: dict[int, DayInfo] = {}
        si = 0
        d = start
        while d <= end:
            if d.weekday() < 5 and d not in hol:
                last = early.get(d, RTH_CLOSE_MIN - 1)
                n = last - RTH_OPEN_MIN + 1
                o = ord_from_date(d)
                # default (5.2 behaviour, pinned by its tests): legacy last stamp = correct last + 1 on every day. With
                # ``halted_legacy_last`` (5.3, used by the live path): on a halted early-close day no bar is stamped after the last RTH bar,
                # so the legacy last bar IS the last RTH bar (found by the 5.3 rules-calendar parity re-run)
                leg_last = last if (halted_legacy_last and last != RTH_CLOSE_MIN - 1) else last + 1
                days[o] = DayInfo(o, RTH_OPEN_MIN, last, n, True, RTH_OPEN_MIN + 1, leg_last, si, si)
                si += 1
            d += _dt.timedelta(days=1)
        return cls(days)

    def describe(self) -> str:  # pragma: no cover - debugging aid
        if not self._days:
            return "SessionCalendar(empty)"
        return (f"SessionCalendar({len(self._days)} dates, {date_from_ord(self.first_date)}.."
                f"{date_from_ord(self.last_date)}, valid={len(self._valid_dates)}, legacy={len(self._leg_dates)})")
