"""Swing T15: end-of-day pipeline and scheduler on the FakeSwingBroker. Synthetic data only; strategies are plumbing fixtures (no outcome statistics are asserted)."""
import datetime as dt
from datetime import time

import pytest

from tradingharness.config import DailySchedule, PortfolioLimits
from tradingharness.eod import EodPipeline, EodSettings, order_id
from tradingharness.guard import LatchState
from tradingharness.ledger import working_stops
from tradingharness.reference_strategies import IbsDip, TrendAtr, TurnOfMonth
from tradingharness.sizing import AccountSnapshot, size_position
from tradingharness.strategy import PositionState, SwingStrategy, TargetPosition
from tradingharness.trading_calendar import ScheduleError
from tests.eod_rig import BUDGET, CAL, MIN, SPEC, Rig, trading_bars
from tests.swing_helpers import buy


class Scripted(SwingStrategy):
    """Plumbing fixture: long (stop 5% below the close) from the history length ``enter`` until length ``leave``; a pure function of the history."""
    name = "scripted"

    def __init__(self, enter=3, leave=6):
        self.enter, self.leave = enter, leave

    def target(self, history, state):
        n = len(history)
        if self.enter <= n < self.leave:
            return TargetPosition(1, round(float(history["close"].iloc[-1]) * 0.95 * 4) / 4, 1.0, "scripted")
        return TargetPosition(0)


class HoldN(SwingStrategy):
    """Plumbing fixture that reads every field of the position state: long after a down close, exit after ``n`` held sessions or on a 0.4% gain over the
    entry price, tighten the stop to 1% under the close once 1% in profit."""
    name = "holdn"

    def __init__(self, n=3):
        self.n = n

    def target(self, history, state):
        c = float(history["close"].iloc[-1])
        if state.side == 1:
            if state.bars_held >= self.n or c > state.entry_price * 1.004:
                return TargetPosition(0)
            return TargetPosition(1, max(state.stop, round(c * 0.99 * 4) / 4) if c > state.entry_price * 1.01 else state.stop, 1.0, "hold")
        if len(history) >= 2 and c < float(history["close"].iloc[-2]):
            return TargetPosition(1, round(c * 0.98 * 4) / 4, 1.0, "dip")
        return TargetPosition(0)


def two_symbol_rig(tmp_path, **kw):
    bars = {"MES": trading_bars(3, 14), "MNQ": trading_bars(4, 14, contract="MNQH4", start_price=17000.0)}
    return Rig(tmp_path, bars, {"MES": Scripted(3, 6), "MNQ": Scripted(3, 8)}, **kw), bars


# ------------------------------------------------------------------------------------------------ basic flow and idempotency
def test_decide_then_wait_then_submit_then_done(tmp_path):
    r, bars = two_symbol_rig(tmp_path)
    d = bars["MES"][2].day                                    # history length 3: both go long
    for i in range(2):
        r.cycle(bars["MES"][i].day)
    r.bar(d)
    t = r.times(d)
    r.at(t.decision_ns - MIN)
    assert r.pipe.run_once(d).status == "not_due"
    r.at(t.decision_ns)
    rep = r.pipe.run_once(d)
    assert rep.status == "decided" and rep.new_orders == 0 and {x["action"] for x in rep.decisions} == {"enter"}
    assert r.n_orders() == 0 and r.pipe.state(d)["state"] == "decided"
    r.at(t.window_start_ns - MIN)
    assert r.pipe.run_once(d).status == "decided"
    r.at(t.window_start_ns)
    rep = r.pipe.run_once(d)
    assert rep.status == "submitted" and sorted(rep.orders) == sorted([order_id("scripted", d, "MES", "entry"), order_id("scripted", d, "MNQ", "entry")])
    assert r.ledger.intent("MES").target_qty > 0 and r.ledger.intent("MES").held_qty == 0 and r.ledger.intent("MES").opened_day == d
    assert r.pipe.state(d)["state"] == "done"


def test_running_twice_in_a_day_creates_no_new_orders(tmp_path):
    r, bars = two_symbol_rig(tmp_path)
    for i in range(3):
        r.cycle(bars["MES"][i].day)
    before_orders, before_snap = r.n_orders(), r.snap()
    assert before_orders == 2
    d = bars["MES"][2].day
    for _ in range(3):                                        # same day again, even inside the window
        rep = r.pipe.run_once(d)
        assert rep.status == "already_done" and rep.new_orders == 0
    r.build()
    assert r.pipe.run_once(d).new_orders == 0
    assert r.n_orders() == before_orders and r.snap() == before_snap


def test_entry_fill_gets_a_protective_stop_and_exit_clears_everything(tmp_path):
    r, bars = two_symbol_rig(tmp_path)
    for i in range(8):
        r.cycle(bars["MES"][i].day)
        assert r.stops.naked_positions() == []
        if i == 3:                                            # entered on the open of day index 3, stop placed by the next housekeeping
            for s in ("MES", "MNQ"):
                (st,) = working_stops(r.broker.server_open_orders(), s)
                assert st.qty == r.broker.server_positions()[s].qty and st.stop_price == r.ledger.intent(s).stop
    r.cycle(bars["MES"][8].day)
    assert r.broker.server_positions() == {} and r.ledger.get() == {} and working_stops(r.broker.server_open_orders(), "MES") == []
    ids = [f.order_id for f in r.broker.inner.fills]
    assert ids.count(order_id("scripted", bars["MES"][2].day, "MES", "entry")) == 1 and any("exit" in i for i in ids)


# ------------------------------------------------------------------------------------------------ restarts
def final_state(tmp_path, restart_idx=None, target_day_idx=2):
    r, bars = two_symbol_rig(tmp_path)
    for i in range(6):
        r.cycle(bars["MES"][i].day, restart_at=restart_idx if i == target_day_idx else None)
    return r


def test_restart_at_every_minute_of_the_window_gives_the_same_result(tmp_path):
    clean = final_state(tmp_path / "clean")
    ref = clean.snap()
    n_ticks = len(clean.tick_times(clean.bars["MES"][2].day))
    assert n_ticks >= 18
    for k in range(n_ticks + 1):
        d = tmp_path / f"r{k}"
        d.mkdir()
        r = final_state(d, restart_idx=k)
        assert r.snap() == ref, f"restart before tick {k} changed the outcome"
        assert r.ledger.get().keys() == clean.ledger.get().keys()


def test_restart_covers_every_minute_inside_the_window():
    from tests.eod_rig import Rig as _R
    import tempfile, pathlib
    with tempfile.TemporaryDirectory() as td:
        r, bars = two_symbol_rig(pathlib.Path(td))
        ticks = r.tick_times(bars["MES"][0].day)
        w = r.times(bars["MES"][0].day)
        inside = [t for t in ticks if w.window_start_ns <= t <= w.window_end_ns]
        assert len(inside) == 16 and all(b - a == MIN for a, b in zip(inside, inside[1:]))        # 09:30 .. 09:45 inclusive, minute by minute


class Crash(BaseException):
    """A process death (not an exception the pipeline may catch)."""


class CrashingBroker:
    def __init__(self, inner, state):
        self._i, self._s = inner, state

    def __getattr__(self, n):
        return getattr(self._i, n)

    def submit(self, req):
        if self._s["on"]:
            self._s["n"] += 1
            if self._s["n"] == self._s["at"] and self._s["when"] == "before":
                raise Crash()
            o = self._i.submit(req)
            if self._s["n"] == self._s["at"] and self._s["when"] == "after":
                raise Crash()
            return o
        return self._i.submit(req)


@pytest.mark.parametrize("at,when", [(1, "before"), (1, "after"), (2, "before"), (2, "after")])
def test_crash_between_orders_resumes_without_duplicates(tmp_path, at, when):
    clean = final_state(tmp_path / "clean")
    state = {"on": False, "n": 0, "at": at, "when": when}
    r, bars = two_symbol_rig(tmp_path / "crash", broker_wrap=lambda b: CrashingBroker(b, state))
    for i in range(2):
        r.cycle(bars["MES"][i].day)
    state["on"] = True
    d = bars["MES"][2].day
    r.bar(d)
    t = r.times(d)
    r.at(t.decision_ns)
    r.pipe.run_once(d)
    r.at(t.window_start_ns)
    with pytest.raises(Crash):
        r.pipe.run_once(d)
    state["on"] = False
    r.build()
    rep = r.pipe.run_once(d)
    assert rep.status == "submitted"
    assert r.n_orders() == 2
    r.cycle(bars["MES"][2].day, ticks=[t.window_end_ns + MIN])
    for i in range(3, 6):
        r.cycle(bars["MES"][i].day)
    assert r.snap() == clean.snap()


# ------------------------------------------------------------------------------------------------ missed window, downtime, catch-up
def test_missed_window_is_a_logged_skip_not_a_late_trade(tmp_path):
    r, bars = two_symbol_rig(tmp_path)
    for i in range(2):
        r.cycle(bars["MES"][i].day)
    d = bars["MES"][2].day
    r.bar(d)
    t = r.times(d)
    r.at(t.window_end_ns + MIN)                              # the process was down for the whole window (no plan was ever made)
    rep = r.pipe.run_once(d)
    assert rep.status == "skipped" and rep.detail == "missed_window" and rep.new_orders == 0
    assert r.n_orders() == 0 and r.ledger.get() == {}
    assert r.audit.of("eod", event="skip", reason="missed_window") and any("missed_window" in n for n in r.notes)
    assert r.pipe.run_once(d).status == "skipped" and r.n_orders() == 0          # stays skipped, no late catch-up on later ticks


def test_a_plan_made_but_not_executed_in_the_window_is_skipped_too(tmp_path):
    r, bars = two_symbol_rig(tmp_path)
    for i in range(2):
        r.cycle(bars["MES"][i].day)
    d = bars["MES"][2].day
    r.bar(d)
    t = r.times(d)
    r.at(t.decision_ns)
    assert r.pipe.run_once(d).status == "decided"
    r.at(t.window_end_ns + MIN)
    assert r.pipe.run_once(d).status == "skipped" and r.n_orders() == 0


def test_late_catchup_only_when_configured_and_only_until_the_order_day_close(tmp_path):
    r, bars = two_symbol_rig(tmp_path, settings=EodSettings(allow_late_catchup=True))
    for i in range(2):
        r.cycle(bars["MES"][i].day)
    d = bars["MES"][2].day
    r.bar(d)
    t = r.times(d)
    r.at(t.window_end_ns + 30 * MIN)
    assert r.pipe.run_once(d).status == "submitted" and r.n_orders() == 2
    r2, bars2 = two_symbol_rig(tmp_path / "late", settings=EodSettings(allow_late_catchup=True))
    for i in range(2):
        r2.cycle(bars2["MES"][i].day)
    r2.bar(d)
    r2.at(CAL.close_ns(t.order_day) + MIN)
    assert r2.pipe.run_once(d).status == "skipped" and r2.n_orders() == 0


def test_two_days_in_one_run_after_downtime_default_skips_the_stale_one(tmp_path):
    r, bars = two_symbol_rig(tmp_path)
    days = [b.day for b in bars["MES"]]
    for i in range(2):
        r.cycle(days[i])
        r.sched.tick()
    # downtime over days[2] and days[3]; the bot comes back after the decision time of days[4]
    for d in days[2:5]:
        r.bar(d)
    t4 = r.times(days[4])
    r.at(t4.decision_ns + 5 * MIN)
    reps = r.sched.tick()
    assert [x.day for x in reps] == days[2:5]
    assert [x.status for x in reps] == ["skipped", "skipped", "decided"]
    assert {x.detail for x in reps[:2]} == {"missed_window"} and r.n_orders() == 0
    assert len(r.audit.of("eod", event="skip", reason="missed_window")) == 2


def test_scheduler_runs_a_normal_week_one_day_at_a_time(tmp_path):
    r, bars = two_symbol_rig(tmp_path)
    days = [b.day for b in bars["MES"]]
    statuses = []
    for d in days[:5]:
        r.bar(d)
        t = r.times(d)
        for ns in (t.decision_ns + MIN, t.window_start_ns + MIN, t.window_end_ns + 5 * MIN):
            r.at(ns)
            statuses.extend((x.day, x.status) for x in r.sched.tick())
    assert (days[2], "decided") in statuses and (days[2], "submitted") in statuses
    assert [x for x in statuses if x[1] == "submitted"].count((days[2], "submitted")) == 1          # the third tick finds the day finished and does nothing
    assert all(s != "skipped" for _, s in statuses)


# ------------------------------------------------------------------------------------------------ calendar
def test_holiday_does_not_run_and_the_next_day_works(tmp_path):
    bars = {"MES": trading_bars(5, 6, start=dt.date(2025, 4, 10))}              # 2025-04-18 (Good Friday) is not in the bars
    r = Rig(tmp_path, bars, {"MES": Scripted(1, 99)})
    gf = dt.date(2025, 4, 18)
    assert r.pipe.run_once(gf).status == "no_trade_day" and r.n_orders() == 0
    assert gf not in [b.day for b in bars["MES"]]
    thu = dt.date(2025, 4, 17)
    t = r.times(thu)
    assert t.order_day == dt.date(2025, 4, 21)                                     # Thursday's orders go in on Monday
    r.cycle(thu)
    assert r.n_orders() == 1 and r.pipe.state(thu)["state"] == "done"


def test_early_close_window_is_shifted_and_orders_go_in_before_the_early_bell(tmp_path):
    sched = DailySchedule(time(16, 5), time(15, 50), time(15, 58), "America/New_York", "market_in_window")
    bars = {"MES": trading_bars(6, 10, start=dt.date(2024, 11, 20))}
    r = Rig(tmp_path, bars, {"MES": Scripted(1, 9)}, schedule=sched)
    days = [b.day for b in bars["MES"]]
    assert dt.date(2024, 11, 28) in days and dt.date(2024, 11, 29) in days
    wed = dt.date(2024, 11, 27)
    t = r.times(wed)
    assert t.order_day == dt.date(2024, 11, 28) and t.shifted                      # Thanksgiving: the session ends 13:00 ET
    assert t.window_end_ns < CAL.close_ns(t.order_day)
    for d in days[:days.index(wed)]:
        r.cycle(d, ticks=[r.times(d).decision_ns, r.times(d).window_start_ns])
    r.bar(wed)
    r.at(t.decision_ns)
    r.pipe.run_once(wed)
    r.at(t.window_start_ns - MIN)
    assert r.pipe.run_once(wed).status == "decided"
    r.at(t.window_start_ns)
    assert r.pipe.run_once(wed).status == "submitted"
    # the day after Thanksgiving closes at 13:15 ET: its window is 13:05-13:13 ET
    thu = dt.date(2024, 11, 28)
    t2 = r.times(thu)
    assert t2.order_day == dt.date(2024, 11, 29) and t2.window_start_ns < CAL.close_ns(t2.order_day) - 9 * MIN


def test_early_close_skip_policy_does_not_run_those_days(tmp_path):
    bars = {"MES": trading_bars(7, 6, start=dt.date(2024, 11, 22))}
    r = Rig(tmp_path, bars, {"MES": Scripted(1, 9)}, settings=EodSettings(early_close_policy="skip"))
    rep = r.pipe.run_once(dt.date(2024, 11, 27))                                   # its order day is Thanksgiving
    assert rep.status == "no_trade_day" and r.n_orders() == 0


def test_moc_style_is_refused_at_construction(tmp_path):
    r, _ = two_symbol_rig(tmp_path)
    sched = DailySchedule(time(17, 30), time(9, 30), time(9, 45), "America/New_York", "MOC")
    with pytest.raises(ScheduleError, match="MOC"):
        EodPipeline(broker=r.broker, ledger=r.ledger, stops=r.stops, guard=r.guard, calendar=CAL, schedule=sched, budget=BUDGET, symbols=r.pipe.symbols,
                    clock=r.clock)


def test_decision_time_before_the_close_is_refused_when_the_day_runs(tmp_path):
    sched = DailySchedule(time(15, 0), time(15, 5), time(15, 10), "America/New_York", "market_in_window")
    bars = {"MES": trading_bars(8, 4)}
    r = Rig(tmp_path, bars, {"MES": Scripted(1, 3)}, schedule=sched)
    with pytest.raises(ScheduleError, match="incomplete"):
        r.pipe.run_once(bars["MES"][0].day)


# ------------------------------------------------------------------------------------------------ refusals
class SkewedBroker:
    def __init__(self, inner, skew_s):
        self._i, self._k = inner, skew_s

    def __getattr__(self, n):
        return getattr(self._i, n)

    def health(self):
        from dataclasses import replace
        h = self._i.health()
        return replace(h, server_time_ns=h.server_time_ns + int(self._k * 1e9))


def test_clock_skew_refuses_the_tick_and_orders_nothing(tmp_path):
    r, bars = two_symbol_rig(tmp_path, broker_wrap=lambda b: SkewedBroker(b, 60))
    for i in range(2):
        r.cycle(bars["MES"][i].day)
    d = bars["MES"][2].day
    r.cycle(d)
    assert r.n_orders() == 0 and r.pipe.state(d) is None
    rep = r.pipe.run_once(d)
    assert rep.status == "refused_clock_skew" and "differs" in rep.detail
    assert any("clock" in n for n in r.notes)


def test_clock_skew_within_tolerance_is_fine(tmp_path):
    r, bars = two_symbol_rig(tmp_path, broker_wrap=lambda b: SkewedBroker(b, 2))
    for i in range(3):
        r.cycle(bars["MES"][i].day)
    assert r.n_orders() == 2


def test_disconnected_broker_blocks_without_state_and_resumes(tmp_path):
    r, bars = two_symbol_rig(tmp_path)
    for i in range(2):
        r.cycle(bars["MES"][i].day)
    d = bars["MES"][2].day
    r.bar(d)
    t = r.times(d)
    r.broker.disconnect()
    r.at(t.decision_ns)
    rep = r.pipe.run_once(d)
    assert rep.status == "blocked" and r.pipe.state(d) is None
    r.broker.reconnect()
    r.at(t.decision_ns + MIN)
    assert r.pipe.run_once(d).status == "decided"
    r.broker.disconnect()
    r.at(t.window_start_ns)
    assert r.pipe.run_once(d).status == "blocked" and r.n_orders() == 0 and r.pipe.state(d)["state"] == "decided"
    r.broker.reconnect()
    r.at(t.window_start_ns + MIN)
    assert r.pipe.run_once(d).status == "submitted" and r.n_orders() == 2


def test_reconcile_halt_skips_the_day_and_orders_nothing(tmp_path):
    r, bars = two_symbol_rig(tmp_path)
    for i in range(2):
        r.cycle(bars["MES"][i].day)
    r.broker.submit(buy("rogue", 1, "MES"))                       # a position nobody intended
    d = bars["MES"][2].day
    r.cycle(d)
    r.bar(d)
    st = r.pipe.state(d)
    assert st["state"] == "skipped" and st["reason"].startswith("halt_reconcile") and "extra_position" in st["reason"]
    assert r.n_orders() == 1                                      # only the rogue order


def test_latched_guard_blocks_entries_but_exits_pass(tmp_path):
    lim = PortfolioLimits(50.0, 60.0, 90.0, 1, 0, 100.0)
    r, bars = two_symbol_rig(tmp_path, limits=lim)
    r.guard.record_trade(-10.0, r.clock.now_ns())                 # one losing trade latches NO_NEW_ENTRIES (manual release, cooldown 0)
    assert r.guard.latched is LatchState.NO_NEW_ENTRIES
    for i in range(3):
        r.cycle(bars["MES"][i].day)
    assert r.n_orders() == 0
    assert all(x["reason"].startswith("guard") for x in r.pipe.state(bars["MES"][2].day)["decisions"])
    # exits are never blocked: a position opened before the latch is still closed by the strategy's flat target
    r2, bars2 = two_symbol_rig(tmp_path / "exit", limits=lim)
    for i in range(5):
        r2.cycle(bars2["MES"][i].day)
    assert r2.broker.server_positions() and r2.guard.latched is LatchState.NONE
    r2.guard.record_trade(-10.0, r2.clock.now_ns())
    for i in range(5, 9):
        r2.cycle(bars2["MES"][i].day)
    assert r2.broker.server_positions() == {} and r2.guard.latched is LatchState.NO_NEW_ENTRIES


def test_zero_size_is_a_reasoned_rejection_not_a_rounded_up_order(tmp_path):
    bars = {"MES": trading_bars(9, 5)}
    r = Rig(tmp_path, bars, {"MES": Scripted(1, 4)}, balance=5000.0)           # 1% of 5000 = 50 USD risk, a 5% stop on MES is far too wide
    r.cycle(bars["MES"][0].day)
    (dec,) = r.pipe.state(bars["MES"][0].day)["decisions"]
    assert dec["action"] == "none" and dec["reason"] == "size_zero: risk_too_small_for_1_lot" and r.n_orders() == 0


def test_bad_history_never_trades(tmp_path):
    bars = {"MES": trading_bars(10, 5)}
    r = Rig(tmp_path, bars, {"MES": Scripted(1, 4)})
    r.frames["MES"] = r.frames["MES"].iloc[:-3]                 # the provider is behind: its last bar is not the decision day
    r.build()
    r.cycle(bars["MES"][3].day)
    (dec,) = r.pipe.state(bars["MES"][3].day)["decisions"]
    assert dec["reason"].startswith("bad_history") and r.n_orders() == 0


# ------------------------------------------------------------------------------------------------ rolls (thin wiring, the manager itself is T11)
class StubRolls:
    def __init__(self, sym):
        self.sym, self.calls = sym, []

    def plan(self, today):
        from tradingharness.roll import RollPlan
        return [RollPlan("MES", self.sym, "MESM4", today, today, "deadline", today)]

    def execute(self, plan, window):
        from tradingharness.roll import RollResult
        self.calls.append((plan.from_symbol, window.start_ns, window.end_ns))
        return RollResult("nothing")


def test_symbol_under_roll_is_left_to_the_roll_manager_and_runs_inside_the_window(tmp_path):
    stub = StubRolls("MES")
    bars = {"MES": trading_bars(11, 5)}
    r = Rig(tmp_path, bars, {"MES": Scripted(1, 4)}, rolls_factory=lambda b, l, s: stub)
    d = bars["MES"][0].day
    r.cycle(d)
    assert r.n_orders() == 0 and r.pipe.state(d)["decisions"][0]["reason"] == "rolling"
    t = r.times(d)
    assert stub.calls and all(c == ("MES", t.window_start_ns, t.window_end_ns) for c in stub.calls)


# ------------------------------------------------------------------------------------------------ replay against a plain reference loop
def reference_run(bars, make_strategy, balance, spec, budget=BUDGET):
    """The simplest possible loop with the documented conventions: orders decided at the close of day i fill at the open of day i+1; a protective stop is
    working from the bar AFTER the entry bar (placed once the entry fill is booked) and fills at the stop, or at the open when the bar gaps through it; a
    market exit fills first, so a stop on the same bar is moot; a same-side target may only tighten the stop; an opposite target closes only."""
    strat, mult = make_strategy(), spec.multiplier
    import pandas as pd
    frame = pd.DataFrame({"open": [b.open for b in bars], "high": [b.high for b in bars], "low": [b.low for b in bars], "close": [b.close for b in bars],
                          "volume": [b.volume for b in bars]}, index=[b.day for b in bars])
    cash, pos, pending, fills = balance, None, None, []
    for i, bar in enumerate(bars):
        if pending is not None:
            kind, side, qty, stop, dec_i = pending
            pending = None
            if kind == "enter":
                pos = {"q": side * qty, "avg": bar.open, "stop": stop, "active": False, "dec": dec_i}
            else:
                cash += (bar.open - pos["avg"]) * (1 if pos["q"] > 0 else -1) * abs(pos["q"]) * mult
                pos = None
            fills.append((bar.day, side, qty, bar.open, "market"))
        if pos is not None and pos["active"] and pos["q"] > 0 and bar.low <= pos["stop"]:
            gap = bar.open < pos["stop"]
            px = bar.open if gap else pos["stop"]
            cash += (px - pos["avg"]) * pos["q"] * mult
            fills.append((bar.day, -1, pos["q"], px, "gap_stop" if gap else "stop"))
            pos = None
        if pos is not None and not pos["active"]:                      # the entry fill is booked: its stop is placed, unless it is already through the market
            pos["active"] = True
            if bar.close <= pos["stop"]:                               # StopManager: refuse the stop and flatten at the next open instead
                pending, pos["flat"] = ("exit", -1, abs(pos["q"]), None, i), True
                pos["active"] = False
        d = bar.day
        if not CAL.is_trading_day(d):
            continue
        if pos is not None and pos.get("flat"):                        # an exit is pending: the pipeline leaves the symbol alone until it has filled
            continue
        hist = frame.iloc[: i + 1]
        st = PositionState() if pos is None else PositionState(1, pos["avg"], bars[pos["dec"]].day, max(0, i - pos["dec"] - 1), pos["stop"])
        tgt = strat.target(hist, st)
        if tgt.side == 0:
            if pos is not None:
                pending = ("exit", -1, abs(pos["q"]), None, i)
        elif pos is None:
            sz = size_position(budget, AccountSnapshot(cash), spec, float(bar.close), tgt.stop, tgt.side)
            if sz.qty > 0:
                pending = ("enter", tgt.side, max(1, int(sz.qty * tgt.size_hint)), tgt.stop, i)
        elif tgt.stop > pos["stop"]:
            pos["stop"] = tgt.stop
    return fills, cash, pos


@pytest.mark.parametrize("name,factory", [("turn_of_month", TurnOfMonth), ("ibs_dip", IbsDip), ("trend_atr", TrendAtr), ("holdn", HoldN)])
@pytest.mark.parametrize("seed", [1, 2])
def test_250_day_replay_through_the_pipeline_equals_the_reference_loop(tmp_path, name, factory, seed):
    bars = trading_bars(seed, 250)
    assert len(bars) == 250 and all(CAL.is_trading_day(b.day) for b in bars)
    r = Rig(tmp_path, {"MES": bars}, {"MES": factory()})
    naked = 0
    for b in bars:
        r.cycle(b.day, ticks=[r.times(b.day).decision_ns, r.times(b.day).window_start_ns, r.times(b.day).window_end_ns])
        for sym in r.stops.naked_positions():                                  # a position whose stop was already through the market is flattened instead:
            covered_by_exit = any(EodPipeline._exit_pending(o, sym) for o in r.broker.server_open_orders())      # that mark is covered by the pending exit
            naked += 0 if covered_by_exit else 1
    ref_fills, ref_cash, ref_pos = reference_run(bars, factory, 200_000.0, SPEC["MES"])
    got = [(dt.datetime.fromtimestamp(f.ts_ns / 1e9, tz=dt.timezone.utc).date(), f.side, f.qty, f.price, f.reason) for f in r.broker.inner.fills]
    assert got == [(d, s, q, p, why) for d, s, q, p, why in ref_fills]
    assert abs(r.broker.inner.balance - ref_cash) < 1e-6
    held = r.broker.server_positions()
    assert (0 if "MES" not in held else held["MES"].qty) == (0 if ref_pos is None else ref_pos["q"])
    assert naked == 0 and len(ref_fills) >= 2, (name, seed, len(ref_fills))
    r2 = Rig(tmp_path / "again", {"MES": bars}, {"MES": factory()})
    for b in bars:
        r2.cycle(b.day, ticks=[r2.times(b.day).decision_ns, r2.times(b.day).window_start_ns, r2.times(b.day).window_end_ns])
    assert r2.snap() == r.snap()                                                       # byte-identical rerun
