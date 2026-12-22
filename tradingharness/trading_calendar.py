"""Trading calendar of the swing scheduler (T15 prerequisite): which days the CME equity-index futures trade, when the session ends, and the UTC instants
of the daily decision time and order window.

No date is typed in here. Holidays, holiday-short sessions and early closes come from the RULES of ``tradingharness.cme_calendar.holiday_rules`` (Easter,
nth weekday, observed weekend holidays, Thanksgiving) and wall-clock to UTC conversion comes from ``tradingharness.timeutil`` (the US/Eastern offset table), so
daylight saving is handled by the same code the intraday engine already uses. ``tests/swing/test_trading_calendar.py`` pins the rules against dates that
are known independently (2024-11-28/29, 2025-04-18, 2024-03-10, ...).

Session kinds (``SessionInfo.kind``):

* ``closed``        weekend, or a full-day closure (New Year, Good Friday, Christmas, 2012-10-29/30, 2018-12-05);
* ``holiday_short`` the exchange holiday sessions that end at 13:00 ET (MLK, Presidents, Memorial, Juneteenth from 2022, Independence, Labor, Thanksgiving);
* ``early_close``   13:15 ET (day after Thanksgiving, Dec 24 and Jul 3 on Mon-Thu);
* ``regular``       ends 16:00 ET (the equity-index daily settlement, the research's RTH close).

Early-close handling of the daily schedule (``DayTimes``): an ORDER-WINDOW time that falls after the early close but not after the regular close is moved
earlier by the same amount as the close (so "15:50, ten minutes before the bell" stays ten minutes before the bell); a window time after the regular close
or before the early close (the usual 09:30) is unchanged. The decision time is never shifted: it must lie after the session close (the day's bar must be
complete) or the schedule is refused. With ``early_close_policy="skip"`` the day does not run at all.
Times that do not exist or occur twice on a daylight-saving change day are refused (a ScheduleError), never guessed.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional
from zoneinfo import ZoneInfo

from tradingharness.cme_calendar import holiday_rules
from tradingharness.timeutil import et_to_utc_ns, ord_from_date

FIRST_RELIABLE_DAY = _dt.date(2014, 3, 1)   # before this the rules table models a cash-hours window that was closed on holidays: not a futures calendar
__all__ = ["FIRST_RELIABLE_DAY", "ScheduleError", "SessionInfo", "DayTimes", "SwingCalendar", "REGULAR_CLOSE_MIN"]

REGULAR_CLOSE_MIN = 16 * 60            # 16:00 ET
_NS = 1_000_000_000


class ScheduleError(ValueError):
    pass


@dataclass(frozen=True)
class SessionInfo:
    day: _dt.date
    kind: str                           # closed | holiday_short | early_close | regular
    close_minute_et: Optional[int]      # ET minute of day at which the session ends (None when closed)

    @property
    def trading(self) -> bool:
        return self.kind != "closed"


@dataclass(frozen=True)
class DayTimes:
    decision_day: _dt.date
    order_day: _dt.date
    decision_ns: int
    window_start_ns: int
    window_end_ns: int
    session_close_ns: int               # the decision day's session end (the bar of that day is final after it)
    shifted: bool                       # an early-close shift moved at least one time


@lru_cache(maxsize=None)
def _rules(year: int):
    return holiday_rules(year)


def _utc_ns(day: _dt.date, t: _dt.time, tz: str) -> int:
    z = ZoneInfo(tz)
    base = _dt.datetime(day.year, day.month, day.day, t.hour, t.minute, t.second)
    a, b = base.replace(tzinfo=z, fold=0), base.replace(tzinfo=z, fold=1)
    ua, ub = a.astimezone(_dt.timezone.utc), b.astimezone(_dt.timezone.utc)
    if ua.astimezone(z).replace(tzinfo=None) != base:
        raise ScheduleError(f"{base} {tz} does not exist on {day} (daylight-saving change): pick another time")
    if ua != ub:
        raise ScheduleError(f"{base} {tz} occurs twice on {day} (daylight-saving change): pick another time")
    return int(ua.timestamp()) * _NS


class SwingCalendar:
    """Rule-derived CME equity-index session calendar. ``extra_closed`` / ``extra_early`` are explicit USER overrides for unscheduled events (not shipped)."""

    def __init__(self, extra_closed=(), extra_early: Optional[dict] = None) -> None:
        self.extra_closed = frozenset(extra_closed)
        self.extra_early = dict(extra_early or {})           # {date: close minute ET}

    # ------------------------------------------------------------------ sessions
    def session(self, day: _dt.date) -> SessionInfo:
        if day < FIRST_RELIABLE_DAY:
            raise ScheduleError(f"{day}: the holiday rules are only reliable from {FIRST_RELIABLE_DAY} (earlier holiday sessions were cash-hours-closed)")
        if day.weekday() >= 5 or day in self.extra_closed:
            return SessionInfo(day, "closed", None)
        closed, short = _rules(day.year)
        if day in closed:
            return SessionInfo(day, "closed", None)
        if day in self.extra_early:
            return SessionInfo(day, "early_close", int(self.extra_early[day]))
        last_bar_open = short.get(day)
        if last_bar_open is None:
            return SessionInfo(day, "regular", REGULAR_CLOSE_MIN)
        close = last_bar_open + 1                            # last bar-open minute + 1 = the minute the session ends
        return SessionInfo(day, "holiday_short" if close in (690, 780) else "early_close", close)

    def is_trading_day(self, day: _dt.date) -> bool:
        return self.session(day).trading

    def next_trading_day(self, day: _dt.date) -> _dt.date:
        d = day + _dt.timedelta(days=1)
        while not self.is_trading_day(d):
            d += _dt.timedelta(days=1)
        return d

    def prev_trading_day(self, day: _dt.date) -> _dt.date:
        d = day - _dt.timedelta(days=1)
        while not self.is_trading_day(d):
            d -= _dt.timedelta(days=1)
        return d

    def trading_days_between(self, a: _dt.date, b: _dt.date) -> int:
        """Number of trading days d with a < d <= b (0 when b <= a)."""
        n, d = 0, a
        while d < b:
            d += _dt.timedelta(days=1)
            n += self.is_trading_day(d)
        return n

    def close_ns(self, day: _dt.date) -> int:
        s = self.session(day)
        if not s.trading:
            raise ScheduleError(f"{day} is not a trading day")
        return et_to_utc_ns(ord_from_date(day), s.close_minute_et)

    def regular_close_ns(self, day: _dt.date) -> int:
        return et_to_utc_ns(ord_from_date(day), REGULAR_CLOSE_MIN)

    # ------------------------------------------------------------------ daily schedule
    def _at(self, day: _dt.date, t: _dt.time, tz: str) -> tuple:
        """UTC ns of wall-clock ``t`` (zone ``tz``) on the session day ``day``, early-close shifted. Returns (ns, shifted)."""
        ns = _utc_ns(day, t, tz)
        s = self.session(day)
        if s.kind in ("early_close", "holiday_short"):
            close, reg = self.close_ns(day), self.regular_close_ns(day)
            if close < ns <= reg:
                return ns - (reg - close), True
        return ns, False

    def day_times(self, decision_day: _dt.date, decision_time: _dt.time, window_start: _dt.time, window_end: _dt.time, tz: str,
                  early_close_policy: str = "shift") -> Optional[DayTimes]:
        """UTC instants of the decision time on ``decision_day`` and of the order window on its order day (the same day when the window starts after the
        decision time, else the next trading day). None when the day does not run (not a trading day, or an early close under policy "skip")."""
        if early_close_policy not in ("shift", "skip"):
            raise ScheduleError("early_close_policy must be 'shift' or 'skip'")
        if not window_start < window_end:
            raise ScheduleError("order window start must be before its end")
        s = self.session(decision_day)
        if not s.trading:
            return None
        order_day = decision_day if window_start > decision_time else self.next_trading_day(decision_day)
        if early_close_policy == "skip" and (s.kind != "regular" or self.session(order_day).kind != "regular"):
            return None
        dec = _utc_ns(decision_day, decision_time, tz)           # the decision time is never shifted: it must be after the (early) close
        if order_day == decision_day:                              # a same-day window lies after the decision, which lies after the close: nothing to shift
            ws, we, sh2, sh3 = _utc_ns(order_day, window_start, tz), _utc_ns(order_day, window_end, tz), False, False
        else:
            ws, sh2 = self._at(order_day, window_start, tz)
            we, sh3 = self._at(order_day, window_end, tz)
        close = self.close_ns(decision_day)
        if dec < close:
            raise ScheduleError(f"decision time {decision_time} on {decision_day} is before the session close: the day's bar would be incomplete")
        if not dec < ws < we:
            raise ScheduleError("need decision time < window start < window end after shifting")
        return DayTimes(decision_day, order_day, dec, ws, we, close, sh2 or sh3)
