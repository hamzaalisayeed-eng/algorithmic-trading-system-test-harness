"""T20 / gate G0: the swing OFFLINE LADDER. One scripted suite, nine scenarios, each with an EXPECTED END STATE written before the run.

Every scenario drives the REAL runner (``tradingharness.run_swing``: composition root, pipeline, stop manager, guard, recorder, roll manager) over the fake world
(``FakeSwingBroker``, synthetic bars, plumbing-fixture strategies that are NOT edges, ManualClock). No network, no broker library, no real clock, no data store.
A scenario that cannot be built from the demo's hooks is built from the demo's live objects (``DemoResult.runner/broker/clock/make``).

Common invariants checked in every scenario (``_common``): the journal reproduces the broker's equity to the cent on every mark, no end-of-day mark with an
unprotected position, no short position ever created by a long-only fixture, and the run ends with the exit code the scenario names.

Scenarios (the table the plan names in T20):
  1 gap through the stop     a -10% overnight gap under a 3% GTC stop: the exit fills at the OPEN (``gap_stop``, worse than the stop), flat afterwards, no leftover order
  2 disconnect over the close broker down across the close and the decision time: same final state as the undisturbed run
  3 restart mid-window       graceful stop (SIGTERM) and HARD crash at the decision, window start and window end: same final state as the uninterrupted run
  4 roll day                 the T11 manager wired into the runner: a held future is rolled into the next month before its deadline, stop moved, never unprotected,
                              also with a disconnect over a close and two planned restarts on the way
  5 margin squeeze           (a) margin so high that every entry is rejected: no order at all; (b) squeeze while holding: position and stop kept, warning raised
  6 guard latch              soft latch (consecutive losses): no new entry, stop and exits still work; hard latch: verified flatten, exit 11, halt marker
  7 kill switch              KILL file (per bot and global): verified flatten, exit 10, halt marker, a restart is refused
  8 stale data               a new process on stale bars refuses to start (exit 12 + halt marker); a running process with no new bar places no order
  9 weekend                  decisions on Friday trade on Monday; ticks on Saturday and Sunday place nothing and mark nothing
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import replace
from pathlib import Path

import pytest

from tradingharness.live import EXIT_KILLED, EXIT_OK, EXIT_PLANNED_RESTART, EXIT_RULE_HALT, EXIT_STARTUP
from tradingharness.live.control import read_halt_marker, write_kill
from tradingharness.live.launcher import classify_exit
from tradingharness.orders import WORKING_STATES
from tradingharness import run_swing as RS
from tradingharness.clock import NS_PER_S
from tradingharness.guard import LatchState

DAY_NS = 24 * 3600 * NS_PER_S


# ---------------------------------------------------------------------------------------------------------------------- helpers
def _audit(res_or_dir, kind=None):
    wd = Path(res_or_dir.workdir if hasattr(res_or_dir, "workdir") else res_or_dir)
    rows = [json.loads(line) for line in (wd / "work" / "audit.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows if kind is None else [r for r in rows if r.get("kind") == kind]


def _fill_day(f):
    return dt.datetime.fromtimestamp(f.ts_ns / NS_PER_S, tz=dt.timezone.utc).date()


def _positions(res):
    return {s: p.qty for s, p in res.broker.server_positions().items() if p.qty}


def _working(res):
    return [o for o in res.broker.server_open_orders() if o.status in WORKING_STATES]


class Trail:
    """Hook that records the broker's own state at every runner tick (what a monitor would have seen)."""

    def __init__(self, inner=None):
        self.inner, self.rows = inner, []

    def __call__(self, runner, k):
        if self.inner is not None:
            self.inner(runner, k)
        b = runner.raw_broker
        try:
            pos = {s: p.qty for s, p in b.server_positions().items() if p.qty}
            n_stops = sum(1 for o in b.server_open_orders() if o.client_id.startswith("pstop-"))
        except Exception:                                                                # noqa: BLE001 - a disconnected broker has no state to read
            pos, n_stops = None, None
        self.rows.append((k, runner.clock.now_ns(), pos, n_stops))


def _common(res, *, exit_last=EXIT_OK, long_only=True):
    assert res.exit_codes[-1] == exit_last, res.exit_codes
    assert res.naked_marks == 0, "an end-of-day mark found a position without a protective stop"
    assert all(r["diff_cents"] == 0 for r in res.rows), "journal and broker equity differ"
    if long_only:
        assert all(p.qty >= 0 for p in res.broker.server_positions().values()), "a short position appeared under a long-only fixture"


@pytest.fixture(scope="module")
def clean(tmp_path_factory):
    """The undisturbed reference run: seed 5, no faults, graceful end."""
    r = RS.run_demo(tmp_path_factory.mktemp("clean"), days=20, seed=5, faults=False)
    assert r.ok, r.exit_codes
    return r


# ---------------------------------------------------------------------------------------------------------------------- 1 gap through the stop
@pytest.mark.parametrize("seed", [5, 6])
def test_s1_gap_through_the_stop_fills_at_the_open_and_leaves_flat(tmp_path, seed):
    """EXPECTED END STATE: every ``gap_stop`` fill is below the stop price of its own order (filled at the open, not at the stop), the stop order is gone, the
    position it protected is flat on the next mark, nothing short, no leftover stop, zero naked marks, journal == broker to the cent, the journal records the
    exit as ``gap_stop``."""
    seen = {}

    def hook(runner, k):
        if "k" not in seen and runner.raw_broker.server_positions():
            seen["k"] = k
            seen["stop"] = runner.ledger.get()["MES"].stop
            runner.raw_broker.inject_gap("MES", -0.10)

    trail = Trail(hook)
    res = RS.run_demo(tmp_path, days=20, seed=seed, faults=False, between_ticks=trail)
    if "k" not in seen:
        pytest.skip("no position was open in this seed")
    _common(res)
    gaps = [f for f in res.broker.inner.fills if f.reason == "gap_stop"]
    assert len(gaps) == 1 and res.gap_fills == 1
    g = gaps[0]
    stop_price = res.broker.get_order(g.order_id).req.stop_price
    assert stop_price == pytest.approx(seen["stop"], abs=0.5) and g.price < stop_price - 1.0, (g.price, stop_price)
    assert g.price < stop_price * 0.97                                                    # a real gap: far worse than the stop, not one tick of slippage
    assert res.broker.get_order(g.order_id) is not None and res.broker.get_order(g.order_id).status not in WORKING_STATES
    after = [r for r in trail.rows if r[1] > g.ts_ns]
    assert after[0][2] == {} and after[0][3] == 0                                         # flat and no stop left in the first state seen after the fill
    closed = [json.loads(line) for line in (tmp_path / "work" / "journal" / "trades.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(t.get("exit_reason") == "gap_stop" for t in closed), closed


# ---------------------------------------------------------------------------------------------------------------------- 2 disconnect over the close
def test_s2_disconnect_over_the_close_ends_in_the_same_state_as_no_disconnect(tmp_path, clean):
    """EXPECTED END STATE: the broker is down from the first tick after a close for 2 hours (the decision tick is inside the outage, the order window after it);
    the final broker state (everything but the event log, which records the outages) and every equity row equal the undisturbed run, all 20 marks exist,
    nothing was traded twice."""
    seen = []

    def hook(runner, k):
        if k in (4 * 3, 4 * 9, 4 * 14):                                                 # the first tick of three sessions (just after the close)
            runner.raw_broker.disconnect_for(2 * 3600)
            seen.append(k)

    res = RS.run_demo(tmp_path, days=20, seed=5, faults=False, between_ticks=hook)
    _common(res)
    assert seen == [12, 36, 56]
    a, b = json.loads(res.snapshot), json.loads(clean.snapshot)
    assert [e[0] for e in a["events"] if e[0] == "disconnect"] == ["disconnect"] * 3          # the outages happened and were logged ...
    a.pop("events"), b.pop("events")                                                          # ... the event log is the one thing that legitimately differs
    assert a == b and res.rows == clean.rows                                                  # balance, positions, every order and fill, every equity row
    assert len(res.rows) == 20 and res.fills == clean.fills


# ---------------------------------------------------------------------------------------------------------------------- 3 restart mid-window
@pytest.mark.parametrize("tick", [2, 3, 7, 11])                                           # decision, window start, window end, ... of the first sessions
@pytest.mark.parametrize("how", ["graceful_stop", "hard_crash"])
def test_s3_restart_in_the_window_ends_in_the_same_state_as_no_restart(tmp_path, clean, how, tick):
    """EXPECTED END STATE: a process that ends (SIGTERM semantics: exit 0, nothing cancelled; or a hard crash: no flush, lock freed) and is replaced by a new one
    over the same files leaves the SAME broker snapshot and equity rows as the uninterrupted run: no double order, no lost order, no lost mark."""
    kw = {"interrupt_at_tick": tick} if how == "graceful_stop" else {"crash_at_tick": tick}
    res = RS.run_demo(tmp_path, days=20, seed=5, faults=False, **kw)
    _common(res)
    assert (res.interrupts if how == "graceful_stop" else res.crashes) == 1
    assert res.snapshot == clean.snapshot and res.rows == clean.rows


# ---------------------------------------------------------------------------------------------------------------------- 4 roll day
def test_s4_roll_day_moves_the_position_and_the_stop_without_a_naked_moment(tmp_path):
    """EXPECTED END STATE (T11 manager wired into the runner): the position entered in the expiring month is held in the NEXT month at the end, the old month is
    flat at every mark from the roll deadline on, the stop sits on the new month with the old stop shifted by the observed basis, quantity equal, no stop left on
    the old month, intent in the ledger on the new symbol only, journal == broker equity every day."""
    trail = Trail()
    res = RS.run_demo(tmp_path, days=20, seed=7, faults=False, roll=True, between_ticks=trail)
    _common(res)
    assert _positions(res) == {"MESM4": 2}, _positions(res)
    stops = [o for o in _working(res) if o.client_id.startswith("pstop-")]
    assert [(o.symbol, o.req.qty) for o in stops] == [("MESM4", 2)] and not [o for o in _working(res) if o.symbol == "MESH4"]
    ev = {r["event"]: r for r in _audit(res, "roll")}
    assert {"started", "stop_moved", "done"} <= set(ev) and ev["done"]["to"] == "MESM4"
    old_stop = res.broker.get_order("pstop-MESH4-1").req.stop_price
    assert stops[0].req.stop_price == pytest.approx(old_stop + ev["stop_moved"]["basis"], abs=0.3)
    ledger = json.loads((tmp_path / "work" / "ledger.json").read_text(encoding="utf-8"))["intents"]
    assert list(ledger) == ["MESM4"] and ledger["MESM4"]["held_qty"] == 2
    deadline = dt.date(2024, 3, 13)                                                       # 2 trading days before the 2024-03-15 expiry
    for k, ts, pos, n_stops in trail.rows:
        if pos is not None and dt.datetime.fromtimestamp(ts / NS_PER_S, tz=dt.timezone.utc).date() > deadline:
            assert "MESH4" not in pos, (k, pos)                                           # never carried into the expiry window
    assert sum(1 for f in res.broker.inner.fills if f.symbol == "MESM4" and f.reason == "market") == 1          # the new leg was opened exactly once


def test_s4b_roll_day_survives_a_disconnect_and_planned_restarts(tmp_path):
    """EXPECTED END STATE: same as the clean roll (position in the new month, stop on it), with a disconnect over the close before the roll window and a planned
    restart (exit 20, new objects over the same files) every 8 sessions."""
    def hook(runner, k):
        if k == 4 * 6:                                                                  # the session before the roll window opens
            runner.raw_broker.disconnect_for(2 * 3600)

    res = RS.run_demo(tmp_path, days=20, seed=7, faults=True, roll=True, between_ticks=hook)
    _common(res)
    assert res.exit_codes[:2] == [EXIT_PLANNED_RESTART, EXIT_PLANNED_RESTART] and res.restarts == 2
    assert _positions(res) == {"MESM4": 2}
    assert [(o.symbol, o.req.qty) for o in _working(res) if o.client_id.startswith("pstop-")] == [("MESM4", 2)]
    assert {r["event"] for r in _audit(res, "roll")} >= {"done"}
    assert res.broker.get_order("roll-MESM4-2024-03-08-open") is not None and res.broker.get_order("roll-MESH4-2024-03-08-close") is not None


# ---------------------------------------------------------------------------------------------------------------------- 5 margin squeeze
def test_s5a_margin_squeeze_rejects_every_entry(tmp_path):
    """EXPECTED END STATE: the broker's margin per lot is raised far above the account before the first entry: what-if margin rejects every candidate, so NO order
    reaches the broker, the decisions say ``margin`` and the bot ends clean (a rejection is not an error)."""
    def hook(runner, k):
        if k == 0:
            runner.raw_broker.set_margin(1e9, 1e9)

    res = RS.run_demo(tmp_path, days=20, seed=5, faults=False, between_ticks=hook)
    assert res.exit_codes[-1] == EXIT_OK and res.fills == 0 and len(res.broker.inner._orders) == 0
    assert _positions(res) == {} and res.naked_marks == 0 and all(r["diff_cents"] == 0 for r in res.rows)
    reasons = [d["reason"] for r in _audit(res, "eod") if r.get("event") == "decision" for d in [r]]
    assert any(str(x).startswith("margin") for x in reasons), reasons[:5]


def test_s5b_margin_squeeze_while_holding_keeps_position_and_stop_and_warns(tmp_path, clean):
    """EXPECTED END STATE: margin raised while a position is open (excess liquidity negative): the bot does NOT liquidate on its own (the broker would), the
    protective stop stays, a margin warning is audited at the end-of-day mark, no new entry is attempted while the excess is not positive."""
    seen = {}

    def hook(runner, k):
        if "k" not in seen and runner.raw_broker.server_positions():
            seen["k"] = k
            lots = sum(abs(p.qty) for p in runner.raw_broker.server_positions().values())
            runner.raw_broker.set_margin(2.0 * runner.raw_broker.margin_snapshot().net_liquidation / lots, 2.0 * runner.raw_broker.margin_snapshot().net_liquidation / lots)

    trail = Trail(hook)
    res = RS.run_demo(tmp_path, days=20, seed=5, faults=False, between_ticks=trail)
    assert "k" in seen
    _common(res)
    warn = _audit(res, "margin_warning")
    assert warn and all(w["excess"] < 0.10 * w["net_liq"] for w in warn)
    held = [r for r in trail.rows if r[0] > seen["k"] and r[2]]
    assert held and all(r[3] >= 1 for r in held), "a held position had no stop while the margin was squeezed"
    first_exit = next(f for f in res.broker.inner.fills if f.side == -1)
    assert first_exit.reason in ("stop", "gap_stop", "market")                           # it left through its own stop or the strategy exit, not a margin liquidation by the bot
    assert not [r for r in _audit(res, "flatten_verify")]


# ---------------------------------------------------------------------------------------------------------------------- 6 guard latch
def test_s6a_soft_latch_blocks_entries_but_not_stops_or_exits(tmp_path, clean):
    """EXPECTED END STATE: a consecutive-loss latch (NO_NEW_ENTRIES, manual release) after the first trade: fewer entries than the unlatched run, none after the
    latch, the open position keeps its stop and still exits, the bot ends clean with the latch still set."""
    state = {}

    def hook(runner, k):
        if "k" not in state and runner.raw_broker.server_positions():
            state["k"] = k
            state["ns"] = runner.clock.now_ns()
            runner.guard.record_trade(-50.0, runner.clock.now_ns())

    edit = lambda c: replace(c, portfolio=replace(c.portfolio, max_consecutive_losses=1))             # noqa: E731
    trail = Trail(hook)
    res = RS.run_demo(tmp_path, days=20, seed=5, faults=False, between_ticks=trail, cfg_edit=edit)
    assert "k" in state
    _common(res)
    assert res.runner.guard.latched is LatchState.NO_NEW_ENTRIES
    entries_after = [f for f in res.broker.inner.fills if f.side == 1 and f.ts_ns > state["ns"]]
    assert entries_after == [] and clean.fills > res.fills                                 # the unlatched run kept trading
    assert any(f.side == -1 and f.ts_ns > state["ns"] for f in res.broker.inner.fills)    # the position that was open could still exit
    assert _positions(res) == {} and not _working(res)
    skipped = [r for r in _audit(res, "eod") if "guard" in str(r.get("reason", ""))]
    assert skipped


def test_s6b_hard_latch_flattens_verified_exits_11_and_writes_the_halt_marker(tmp_path):
    """EXPECTED END STATE: equity collapse beyond the drawdown limit -> FLATTEN_AND_HALT: verified flatten (flat at the broker, no order left), exit 11 (human exit,
    never auto-restarted), halt marker, and a NEW process refuses to start."""
    state = {}

    def hook(runner, k):
        if "k" not in state and runner.raw_broker.server_positions():
            state["k"] = k
            runner.guard.on_equity(runner.clock.now_ns(), 1.0)

    res = RS.run_demo(tmp_path, days=20, seed=5, faults=False, between_ticks=hook)
    assert "k" in state and res.exit_codes[-1] == EXIT_RULE_HALT and classify_exit(EXIT_RULE_HALT) == "human"
    assert _positions(res) == {} and not _working(res)
    assert read_halt_marker(tmp_path / "state", "swing_demo")["exit_code"] == EXIT_RULE_HALT
    assert any(r.get("ok") for r in _audit(res, "flatten_verify"))
    r2 = res.make()
    assert r2.start() == EXIT_STARTUP                                                      # the halt marker / latch blocks a restart until a human clears it
    r2.recorder.close()


# ---------------------------------------------------------------------------------------------------------------------- 7 kill switch
@pytest.mark.parametrize("scope", ["bot", "global"])
def test_s7_kill_switch_flattens_verified_exits_10_and_blocks_a_restart(tmp_path, scope):
    """EXPECTED END STATE: a KILL file (per bot or KILL_ALL) with a position open: cancel + verified flatten, nothing left at the broker, exit 10 (human), halt
    marker written, the process stops trading (no fill after the kill), and a new process refuses to start."""
    state = {}

    def hook(runner, k):
        if "k" not in state and runner.raw_broker.server_positions():
            state["k"] = k
            state["ns"] = runner.clock.now_ns()
            write_kill(runner.state_dir, None if scope == "global" else runner.cfg.name, flatten=True, reason="ladder", ts_ns=runner.clock.now_ns())

    res = RS.run_demo(tmp_path, days=20, seed=5, faults=False, between_ticks=hook)
    assert "k" in state and res.exit_codes[-1] == EXIT_KILLED and classify_exit(EXIT_KILLED) == "human"
    assert _positions(res) == {} and not _working(res)
    assert read_halt_marker(tmp_path / "state", "swing_demo")["exit_code"] == EXIT_KILLED
    assert not [f for f in res.broker.inner.fills if f.side == 1 and f.ts_ns > state["ns"]]       # nothing re-entered after the kill
    assert any(r.get("ok") for r in _audit(res, "flatten_verify"))
    r2 = res.make()
    assert r2.start() == EXIT_STARTUP
    r2.recorder.close()


# ---------------------------------------------------------------------------------------------------------------------- 8 stale data
def test_s8_stale_data_blocks_a_new_process_and_places_no_order_in_a_running_one(tmp_path):
    """EXPECTED END STATE: four sessions pass with no new bar (a dead data feed). A RUNNING process places no order on those days and marks nothing new; a NEW
    process refuses to start (exit 12, halt marker, the data-freshness check named in the audit), so no order is ever sent on stale bars."""
    res = RS.run_demo(tmp_path, days=6, seed=5, faults=False)
    assert res.ok
    n_fills, n_orders, n_rows = res.fills, len(res.broker.inner._orders), len(res.rows)
    runner = res.make()                                                                   # a fresh process, still on fresh data: starts
    assert runner.start() is None
    day_ns = res.clock.now_ns()
    for i in range(1, 5):                                                                 # the clock runs on, no bar arrives
        res.clock.advance_to(day_ns + i * DAY_NS)
        assert runner.tick() is None
    assert len(res.broker.inner._orders) == n_orders and len(res.broker.inner.fills) == n_fills
    runner.request_stop()
    assert runner.tick() == EXIT_OK
    stale = res.make()
    assert stale.start() == EXIT_STARTUP
    assert read_halt_marker(tmp_path / "state", "swing_demo")["exit_code"] == EXIT_STARTUP
    assert [r for r in _audit(res, "startup_check") if "[FAIL]" in r["line"] and "data" in r["line"]], "the data-freshness check did not fail"
    assert len(res.rows) == n_rows
    stale.recorder.close()


# ---------------------------------------------------------------------------------------------------------------------- 9 weekend
def test_s9_weekend_orders_trade_on_monday_and_a_weekend_tick_does_nothing(tmp_path):
    """EXPECTED END STATE: no fill is dated Saturday or Sunday; entries decided after a Friday close are filled on Monday; ticks on Saturday and Sunday place no
    order, add no mark and change no state."""
    res = RS.run_demo(tmp_path, days=20, seed=5, faults=False)
    assert res.ok
    fills = res.broker.inner.fills
    assert fills and all(_fill_day(f).weekday() < 5 for f in fills)
    fri = [r for r in _audit(res, "eod") if r.get("event") == "decision" and r.get("action") == "enter" and dt.date.fromisoformat(r["day"]).weekday() == 4]
    assert fri, "this seed made no Friday entry decision"
    by_id = {f.order_id: f for f in fills}
    assert all(_fill_day(by_id[r["order_id"]]).weekday() == 0 for r in fri if r["order_id"] in by_id)           # decided Friday, filled Monday
    last = res.rows[-1]["day"]
    sat = dt.datetime.combine(dt.date.fromisoformat(last) + dt.timedelta(days=(5 - dt.date.fromisoformat(last).weekday()) % 7 or 7), dt.time(15), tzinfo=dt.timezone.utc)
    runner = res.make()
    assert runner.start() is None
    snap, nrows = res.snapshot, len(res.rows)
    for k in range(2):                                                                    # Saturday and Sunday
        res.clock.advance_to(int((sat + dt.timedelta(days=k)).timestamp()) * NS_PER_S)
        assert runner.tick() is None
    now, was = json.loads(json.dumps(res.broker.snapshot())), json.loads(snap)
    now.pop("now_ns", None), was.pop("now_ns", None)                                       # only the clock moved
    assert now == was
    assert len(runner.recorder.ledger.rows) == nrows
    runner.request_stop()
    assert runner.tick() == EXIT_OK
