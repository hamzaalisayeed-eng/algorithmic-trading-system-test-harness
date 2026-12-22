"""CME equity-index futures session calendar from a documented rules table (RTH windows of the research: bar-open 09:30-16:00 ET).

Interface: anything exposing ``day(date_ord)``, ``legacy_session_after``, ``valid_session_after``, ``first_date``, ``last_date``
is a calendar for the engine (:class:`tradingharness.session_calendar.SessionCalendar` is the concrete class; ``cme_equity_calendar`` builds
one). A 24-hour product (MBT/BTC, a later task) supplies its own constructor returning the same class or a subclass.

Rules (derived from CME holiday schedules and CHECKED against every session of the three worlds, see
``tradingharness/scripts/paper_calendar_validate.py`` and the report):

* closed all day: New Year's Day (Sunday -> Monday; Saturday -> none), Good Friday, Christmas Day (Sunday -> Monday, Saturday -> Friday), and the
  unscheduled closures 2012-10-29/30 (Hurricane Sandy) and 2018-12-05 (national day of mourning);
* holiday sessions (MLK, Presidents' Day, Memorial Day, Juneteenth from 2022, Independence Day, Labor Day, Thanksgiving; weekend
  holidays observed on the Friday/Monday): the RTH window ends at 11:30 ET (last bar-open 11:29) until 2012-10; the cash-hours
  window is closed on those days from 2012-11 to 2014-02; from 2014-03 the window ends at 13:00 (last bar-open 12:59);
* early close at 13:15 (last bar-open 13:14): the day after Thanksgiving, December 24 (Mon-Thu), July 3 (Mon-Thu);
* the Sunday Globex open is 18:00 ET Sunday (belongs to Monday's trading date); the maintenance break is 17:00-18:00 ET.
"""

from __future__ import annotations

import datetime as dt

from tradingharness.session_calendar import SessionCalendar

__all__ = ["holiday_rules", "cme_equity_calendar", "GLOBEX_OPEN_MIN", "GLOBEX_CLOSE_MIN"]

GLOBEX_OPEN_MIN = 18 * 60       # 18:00 ET (Sunday evening open as well)
GLOBEX_CLOSE_MIN = 17 * 60
LAST_BAR_1130, LAST_BAR_1300, LAST_BAR_1315 = 689, 779, 794
_UNSCHEDULED = (dt.date(2012, 10, 29), dt.date(2012, 10, 30), dt.date(2018, 12, 5))


def _nth(y, m, wd, n):
    d = dt.date(y, m, 1)
    d += dt.timedelta(days=(wd - d.weekday()) % 7 + 7 * (n - 1))
    return d


def _last(y, m, wd):
    d = dt.date(y, m + 1, 1) - dt.timedelta(days=1) if m < 12 else dt.date(y, 12, 31)
    return d - dt.timedelta(days=(d.weekday() - wd) % 7)


def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mo = (h + l - 7 * m + 114) // 31
    return dt.date(y, mo, ((h + l - 7 * m + 114) % 31) + 1)


def _observed(d: dt.date) -> dt.date | None:
    return d - dt.timedelta(days=1) if d.weekday() == 5 else d + dt.timedelta(days=1) if d.weekday() == 6 else d


def holiday_rules(year: int):
    """(closed dates, {holiday date: last RTH bar-open minute or None when the cash-hours window is closed}) for one year."""

    closed = set()
    ny = dt.date(year, 1, 1)
    if ny.weekday() == 6:
        closed.add(ny + dt.timedelta(days=1))
    elif ny.weekday() < 5:
        closed.add(ny)
    closed.add(_easter(year) - dt.timedelta(days=2))
    xm = dt.date(year, 12, 25)
    closed.add(xm + dt.timedelta(days=1) if xm.weekday() == 6 else xm - dt.timedelta(days=1) if xm.weekday() == 5 else xm)
    closed |= {d for d in _UNSCHEDULED if d.year == year}
    hol = [_nth(year, 1, 0, 3), _nth(year, 2, 0, 3), _last(year, 5, 0), _nth(year, 9, 0, 1), _nth(year, 11, 3, 4),
           _observed(dt.date(year, 7, 4))]
    if year >= 2022:
        hol.append(_observed(dt.date(year, 6, 19)))
    short = {}
    for d in hol:
        if d < dt.date(2012, 11, 1):
            short[d] = LAST_BAR_1130
        elif d < dt.date(2014, 3, 1):
            closed.add(d)
        else:
            short[d] = LAST_BAR_1300
    early = {_nth(year, 11, 3, 4) + dt.timedelta(days=1): LAST_BAR_1315}
    for d in (dt.date(year, 12, 24), dt.date(year, 7, 3)):
        if d.weekday() < 4 and d not in short and d not in closed:
            early[d] = LAST_BAR_1315
    short.update(early)
    return closed, short


def cme_equity_calendar(start: dt.date, end: dt.date, halted_legacy_last: bool = False) -> SessionCalendar:
    """``halted_legacy_last=True`` (the live path): the legacy last bar of an early-close day is the last RTH bar (see ``from_rules``)."""

    closed, early = set(), {}
    for y in range(start.year, end.year + 1):
        c, e = holiday_rules(y)
        closed |= c
        early.update(e)
    return SessionCalendar.from_rules(start, end, holidays=closed, early_close_last_min=early, halted_legacy_last=halted_legacy_last)
