"""Swing T15 prerequisite: the trading calendar. Rules are pinned against dates known independently of the code (CME/NYSE holiday facts) and the UTC
instants against zoneinfo (a different implementation from the repo's own offset table)."""
import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from tradingharness.trading_calendar import REGULAR_CLOSE_MIN, ScheduleError, SwingCalendar

D = dt.date
CAL = SwingCalendar()
ET, UTC = ZoneInfo("America/New_York"), dt.timezone.utc


def utc_of(day, hh, mm):
    return int(dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=ET).astimezone(UTC).timestamp()) * 10**9


@pytest.mark.parametrize("day,kind,close", [
    (D(2024, 11, 27), "regular", 960), (D(2024, 11, 28), "holiday_short", 780), (D(2024, 11, 29), "early_close", 795),
    (D(2025, 4, 18), "closed", None), (D(2024, 3, 29), "closed", None), (D(2023, 4, 7), "closed", None), (D(2026, 4, 3), "closed", None),
    (D(2024, 12, 24), "early_close", 795), (D(2024, 12, 25), "closed", None), (D(2024, 7, 3), "early_close", 795), (D(2024, 7, 4), "holiday_short", 780),
    (D(2023, 7, 3), "early_close", 795), (D(2023, 7, 4), "holiday_short", 780),
    (D(2026, 7, 3), "holiday_short", 780),                     # Jul 4 2026 is a Saturday: observed on Friday
    (D(2022, 12, 26), "closed", None), (D(2023, 1, 2), "closed", None),     # Christmas / New Year on a Sunday: observed Monday
    (D(2021, 12, 24), "closed", None),                         # Christmas on a Saturday: observed Friday
    (D(2024, 1, 1), "closed", None), (D(2024, 1, 15), "holiday_short", 780), (D(2024, 2, 19), "holiday_short", 780),
    (D(2024, 5, 27), "holiday_short", 780), (D(2024, 9, 2), "holiday_short", 780),
    (D(2024, 6, 19), "holiday_short", 780), (D(2021, 6, 18), "regular", 960),           # Juneteenth is a CME holiday from 2022 only
    (D(2022, 6, 20), "holiday_short", 780),
    (D(2023, 12, 24), "closed", None),                         # a Sunday
    (D(2024, 3, 9), "closed", None), (D(2024, 3, 11), "regular", 960),
    (D(2018, 12, 5), "closed", None),                          # national day of mourning
])
def test_known_sessions(day, kind, close):
    s = CAL.session(day)
    assert (s.kind, s.close_minute_et) == (kind, close)
    assert s.trading == (kind != "closed")


def test_every_year_has_the_expected_closures_and_no_weekend_trading():
    for y in range(2015, 2031):
        days = [D(y, 1, 1) + dt.timedelta(days=i) for i in range((D(y, 12, 31) - D(y, 1, 1)).days + 1)]
        closed_weekdays = [d for d in days if d.weekday() < 5 and not CAL.is_trading_day(d)]
        assert 2 <= len(closed_weekdays) <= 4, (y, closed_weekdays)         # New Year (not when on Saturday), Good Friday, Christmas
        assert all(not CAL.is_trading_day(d) for d in days if d.weekday() >= 5)
        shorts = [d for d in days if CAL.session(d).kind == "holiday_short"]
        assert 6 <= len(shorts) <= 8, (y, shorts)


def test_good_friday_is_two_days_before_easter_for_the_2019_2026_years():
    easter = {2019: D(2019, 4, 21), 2020: D(2020, 4, 12), 2021: D(2021, 4, 4), 2022: D(2022, 4, 17), 2023: D(2023, 4, 9), 2024: D(2024, 3, 31),
              2025: D(2025, 4, 20), 2026: D(2026, 4, 5)}           # published Western Easter dates
    for y, e in easter.items():
        assert not CAL.is_trading_day(e - dt.timedelta(days=2))
        assert CAL.is_trading_day(e - dt.timedelta(days=3))


def test_navigation():
    assert CAL.next_trading_day(D(2024, 11, 27)) == D(2024, 11, 28)
    assert CAL.next_trading_day(D(2024, 11, 29)) == D(2024, 12, 2)
    assert CAL.next_trading_day(D(2025, 4, 17)) == D(2025, 4, 21)           # over Good Friday and the weekend
    assert CAL.prev_trading_day(D(2025, 4, 21)) == D(2025, 4, 17)
    assert CAL.prev_trading_day(D(2024, 1, 2)) == D(2023, 12, 29)           # over New Year's Day
    assert CAL.trading_days_between(D(2025, 4, 16), D(2025, 4, 22)) == 3     # 17, 21, 22
    assert CAL.trading_days_between(D(2025, 4, 22), D(2025, 4, 16)) == 0


def test_close_instants_follow_daylight_saving_against_zoneinfo():
    for d, hh, mm in [(D(2024, 3, 8), 16, 0), (D(2024, 3, 11), 16, 0), (D(2024, 11, 1), 16, 0), (D(2024, 11, 4), 16, 0),
                      (D(2024, 11, 28), 13, 0), (D(2024, 11, 29), 13, 15), (D(2024, 7, 3), 13, 15)]:
        assert CAL.close_ns(d) == utc_of(d, hh, mm), d
    # 2024-03-10 (spring forward, a Sunday): the Friday close is 21:00 UTC, the Monday close 20:00 UTC
    assert CAL.close_ns(D(2024, 3, 8)) == utc_of(D(2024, 3, 8), 16, 0) == int(dt.datetime(2024, 3, 8, 21, tzinfo=UTC).timestamp()) * 10**9
    assert CAL.close_ns(D(2024, 3, 11)) == int(dt.datetime(2024, 3, 11, 20, tzinfo=UTC).timestamp()) * 10**9
    assert CAL.close_ns(D(2024, 11, 4)) == int(dt.datetime(2024, 11, 4, 21, tzinfo=UTC).timestamp()) * 10**9      # after 2024-11-03 fall back


def test_close_of_a_closed_day_is_an_error():
    with pytest.raises(ScheduleError):
        CAL.close_ns(D(2025, 4, 18))


T = dt.time
EX = dict(tz="America/New_York")


def test_example_schedule_across_the_dst_change_and_a_weekend():
    # decision Fri 2024-03-08 17:30 ET (EST, 22:30 UTC); window Mon 2024-03-11 09:30-09:45 ET (EDT, 13:30-13:45 UTC)
    t = CAL.day_times(D(2024, 3, 8), T(17, 30), T(9, 30), T(9, 45), **EX)
    assert t.order_day == D(2024, 3, 11) and not t.shifted
    assert t.decision_ns == utc_of(D(2024, 3, 8), 17, 30) and t.window_start_ns == utc_of(D(2024, 3, 11), 9, 30)
    assert t.window_end_ns == utc_of(D(2024, 3, 11), 9, 45) and t.session_close_ns == CAL.close_ns(D(2024, 3, 8))
    assert (t.window_start_ns - t.decision_ns) // (60 * 10**9) == 63 * 60


def test_holiday_and_good_friday_are_skipped_or_moved():
    assert CAL.day_times(D(2025, 4, 18), T(17, 30), T(9, 30), T(9, 45), **EX) is None
    t = CAL.day_times(D(2025, 4, 17), T(17, 30), T(9, 30), T(9, 45), **EX)         # Thursday before Good Friday: orders on Monday
    assert t.order_day == D(2025, 4, 21)
    assert CAL.day_times(D(2024, 11, 30), T(17, 30), T(9, 30), T(9, 45), **EX) is None        # Saturday


def test_early_close_shifts_only_window_times_that_would_pass_the_close():
    # a pre-bell window (15:50-15:58 ET) on the order day: moved to stay 10-2 minutes before the bell
    t = CAL.day_times(D(2024, 11, 27), T(16, 5), T(15, 50), T(15, 58), **EX)          # order day Thu 11-28, closes 13:00
    assert t.order_day == D(2024, 11, 28) and t.shifted
    assert (t.window_start_ns, t.window_end_ns) == (utc_of(D(2024, 11, 28), 12, 50), utc_of(D(2024, 11, 28), 12, 58))
    t = CAL.day_times(D(2024, 11, 28), T(16, 5), T(15, 50), T(15, 58), **EX)          # Fri 11-29 closes 13:15
    assert (t.window_start_ns, t.window_end_ns) == (utc_of(D(2024, 11, 29), 13, 5), utc_of(D(2024, 11, 29), 13, 13))
    t = CAL.day_times(D(2024, 11, 26), T(16, 5), T(15, 50), T(15, 58), **EX)          # regular order day 11-27: untouched
    assert not t.shifted and t.window_start_ns == utc_of(D(2024, 11, 27), 15, 50)
    # the morning window of the example schedule is before every early close: untouched
    t = CAL.day_times(D(2024, 11, 27), T(17, 30), T(9, 30), T(9, 45), **EX)
    assert not t.shifted and t.window_start_ns == utc_of(D(2024, 11, 28), 9, 30)


def test_skip_policy_drops_days_touching_an_early_close():
    assert CAL.day_times(D(2024, 11, 27), T(17, 30), T(9, 30), T(9, 45), early_close_policy="skip", **EX) is None      # order day is Thanksgiving
    assert CAL.day_times(D(2024, 11, 29), T(17, 30), T(9, 30), T(9, 45), early_close_policy="skip", **EX) is None      # decision day is an early close
    assert CAL.day_times(D(2024, 11, 26), T(17, 30), T(9, 30), T(9, 45), early_close_policy="skip", **EX) is not None


def test_decision_before_the_close_is_refused():
    with pytest.raises(ScheduleError, match="incomplete"):
        CAL.day_times(D(2024, 3, 8), T(15, 45), T(15, 46), T(15, 55), **EX)             # a same-day MOC style would read a partial bar
    CAL.day_times(D(2024, 11, 29), T(14, 0), T(14, 5), T(14, 10), **EX)                 # early close day: 14:00 is after the 13:15 close, fine


def test_dst_nonexistent_and_ambiguous_wall_times_are_refused():
    with pytest.raises(ScheduleError, match="does not exist"):
        CAL._at(D(2024, 3, 10), T(2, 30), "America/New_York")
    with pytest.raises(ScheduleError, match="twice"):
        CAL._at(D(2024, 11, 3), T(1, 30), "America/New_York")


def test_other_zone_gives_the_same_instants():
    a = CAL.day_times(D(2024, 3, 8), T(17, 30), T(9, 30), T(9, 45), **EX)
    b = CAL.day_times(D(2024, 3, 8), T(16, 30), T(8, 30), T(8, 45), tz="America/Chicago")
    assert (a.decision_ns, a.window_start_ns, a.window_end_ns) == (b.decision_ns, b.window_start_ns, b.window_end_ns)


def test_user_overrides_are_explicit_and_respected():
    c = SwingCalendar(extra_closed=[D(2024, 8, 14)], extra_early={D(2024, 8, 15): 14 * 60})
    assert not c.is_trading_day(D(2024, 8, 14)) and CAL.is_trading_day(D(2024, 8, 14))
    assert c.session(D(2024, 8, 15)).kind == "early_close" and c.close_ns(D(2024, 8, 15)) == utc_of(D(2024, 8, 15), 14, 0)


def test_regular_close_constant():
    assert REGULAR_CLOSE_MIN == 960


def test_dates_before_the_reliable_range_are_refused():
    with pytest.raises(ScheduleError, match="reliable"):
        CAL.session(D(2014, 1, 20))
