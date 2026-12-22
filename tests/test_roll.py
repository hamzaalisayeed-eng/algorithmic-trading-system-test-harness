"""Swing T11: contract roll scheduler (dates equal the repo's roll.py, resumable execution through the fake incl. disconnects, stop moved, bounded deferral)."""
import datetime as dt
import json

import pytest

from tradingharness.orders import TIF
from tradingharness.clock import day_close_ns
from tradingharness.ledger import Intent, IntentLedger, working_stops
from tradingharness.roll import HeldContract, RollManager, RollRule, TimeWindow, next_roll, next_trading_day, trading_days_before
from tradingharness.stops import StopManager, StopPolicy
from tests.swing_helpers import HOUR, Rec, buy, flat_bars, mk
from tests.test_stops import alias_contracts

OLD, NEW = "MESH4", "MESM4"
EXP = dt.date(2024, 3, 15)                       # third Friday of March 2024
D0 = dt.date(2024, 1, 2)


# ------------------------------------------------------------------------------------------------ dates
def test_weekday_helpers():
    assert trading_days_before(dt.date(2024, 3, 15), 5) == dt.date(2024, 3, 8)
    assert trading_days_before(dt.date(2024, 3, 11), 1) == dt.date(2024, 3, 8)       # skips the weekend
    assert next_trading_day(dt.date(2024, 3, 8)) == dt.date(2024, 3, 11)










# ------------------------------------------------------------------------------------------------ execution on the fake
class Rig:
    def __init__(self, tmp_path, monkeypatch, n=60, qty=2, spread=None, rule=None, bars_old=None, bars_new=None):
        alias_contracts(monkeypatch)
        self.bars_old = bars_old or flat_bars(n, 5000.0, D0, contract=OLD)
        self.bars_new = bars_new or flat_bars(n, 5010.0, D0, contract=NEW)
        self.b = mk({OLD: self.bars_old, NEW: self.bars_new})
        self.ledger = IntentLedger(tmp_path / "l.json")
        self.audit = Rec()
        self.stops = StopManager(self.b, self.ledger, StopPolicy(), self.b.clock, self.audit)
        self.spread = spread
        self.mgr = RollManager(self.b, self.ledger, self.stops, rule or RollRule(), self.b.clock, self.audit,
                               spread_ticks=(lambda s: self.spread(s)) if spread else None)
        self.qty, self.i, self.nf = qty, 0, 0
        self.results = []
        self.held_days = []                       # (day, symbol, qty) at every end-of-day mark

    def start(self):
        self.ledger.set(OLD, Intent(OLD, self.qty, 4900.0, D0, "turn_of_month", "FAKE-" + OLD, 0, EXP, "MES"))
        self.b.submit(buy("entry", self.qty, sym=OLD))

    def pump(self):
        for f in self.b.inner.fills[self.nf:]:
            self.stops.on_fill(f)
        self.nf = len(self.b.inner.fills)

    def day(self, faults=None):
        bar = self.bars_old[self.i]
        close = day_close_ns(bar.day)
        self.b.advance_to(close)
        self.b.advance_to(close + HOUR)
        if faults:
            faults(self, bar.day)
        if not self.b.connected:
            self.b.advance_to(close + 2 * HOUR)
        if self.b.connected:
            self.pump()
        win = TimeWindow(close + HOUR // 2, close + 4 * HOUR)
        if self.b.connected:
            for p in self.mgr.plan(bar.day):
                self.results.append((bar.day, p, self.mgr.execute(p, win)))
        if self.b.connected:
            self.pump()
            for s, p in self.b.server_positions().items():
                self.held_days.append((bar.day, s, p.qty))
        self.i += 1

    def run(self, until, faults=None):
        while self.bars_old[self.i].day <= until:
            self.day(faults)

    def statuses(self):
        return [(d.isoformat(), r.status) for d, _, r in self.results]


def test_clean_roll_two_lots_moves_everything_and_never_reaches_expiry(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    r.start()
    r.run(dt.date(2024, 3, 22))
    pos = r.b.server_positions()
    assert {s: p.qty for s, p in pos.items()} == {NEW: 2}, pos
    it = r.ledger.get()
    assert list(it) == [NEW] and it[NEW].held_qty == 2 and it[NEW].target_qty == 2
    assert (it[NEW].strategy, it[NEW].opened_day, it[NEW].expiry, it[NEW].root) == ("turn_of_month", D0, dt.date(2024, 6, 21), "MES")     # identity moves unchanged
    (st,) = working_stops(r.b.server_open_orders(), NEW)
    assert st.qty == 2 and st.tif is TIF.GTC and st.stop_price == 4900.0 + 10.0              # old stop shifted by the observed basis (+10)
    assert working_stops(r.b.server_open_orders(), OLD) == [] and r.stops.naked_positions() == []
    assert [x for x in r.statuses() if x[1] == "done"] and r.statuses()[0][0] == "2024-03-08"       # first roll day by the fallback rule
    # no end-of-day mark holds a contract within the hard deadline of its expiry, and no mark is ever short
    assert all(q > 0 for _, _, q in r.held_days)
    assert all(not (s == OLD and d > dt.date(2024, 3, 13)) for d, s, q in r.held_days)
    fills = [(f.symbol, f.side, f.qty, f.reason) for f in r.b.inner.fills]
    assert fills.count((NEW, 1, 2, "market")) == 1 and fills.count((OLD, -1, 2, "market")) == 1


def test_resubmitting_in_the_same_window_never_doubles_orders(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    r.start()
    r.run(dt.date(2024, 3, 7))
    close = day_close_ns(dt.date(2024, 3, 8))
    r.b.advance_to(close + HOUR)
    p = r.mgr.plan(dt.date(2024, 3, 8))[0]
    win = TimeWindow(close, close + 4 * HOUR)
    for _ in range(4):
        r.mgr.execute(p, win)
    opens = [o for o in r.b.inner._orders.values() if o.client_id.startswith("roll-") and o.client_id.endswith("-open")]
    assert len(opens) == 1 and opens[0].qty == 2


def test_outside_the_order_window_nothing_happens(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    r.start()
    r.run(dt.date(2024, 3, 7))
    close = day_close_ns(dt.date(2024, 3, 8))
    r.b.advance_to(close + 6 * HOUR)
    p = r.mgr.plan(dt.date(2024, 3, 8))[0]
    res = r.mgr.execute(p, TimeWindow(close, close + 4 * HOUR))
    assert res.status == "outside_window" and not [o for o in r.b.inner._orders if o.startswith("roll-")]


def test_disconnect_mid_roll_resumes_and_ends_consistent(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    r.start()

    def faults(rig, day):
        if day == dt.date(2024, 3, 11):                                  # the new leg is open, the old leg is about to close: link goes down over the close
            rig.b.disconnect_for(6 * 3600)

    r.run(dt.date(2024, 3, 22), faults)
    assert {s: p.qty for s, p in r.b.server_positions().items()} == {NEW: 2}
    assert list(r.ledger.get()) == [NEW] and r.stops.naked_positions() == []
    day, last = r.statuses()[-1]
    assert last == "done" and day <= "2024-03-13" and "2024-03-11" not in [d for d, _ in r.statuses()]        # skipped while down, finished before the deadline
    assert len(working_stops(r.b.server_open_orders(), NEW)) == 1 and working_stops(r.b.server_open_orders(), OLD) == []
    assert r.ledger.get_meta(f"roll:{OLD}") == {}


def test_restart_between_legs_resumes_from_the_ledger_and_broker(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    r.start()
    r.run(dt.date(2024, 3, 8))                                           # the open leg was sent on the 8th
    # the process dies and restarts: brand-new ledger object, stop manager, roll manager over the same files and broker
    r.ledger = IntentLedger(tmp_path / "l.json")
    r.stops = StopManager(r.b, r.ledger, StopPolicy(), r.b.clock, r.audit)
    r.mgr = RollManager(r.b, r.ledger, r.stops, RollRule(), r.b.clock, r.audit)
    r.run(dt.date(2024, 3, 22))
    assert {s: p.qty for s, p in r.b.server_positions().items()} == {NEW: 2} and r.stops.naked_positions() == []
    assert list(r.ledger.get()) == [NEW]


def test_wide_spread_defers_once_then_rolls_when_it_normalises(tmp_path, monkeypatch):
    calls = []

    def spread(sym):
        calls.append(sym)
        return 9.0 if len(calls) == 1 else 1.0

    r = Rig(tmp_path, monkeypatch, spread=spread)
    r.start()
    r.run(dt.date(2024, 3, 22))
    st = r.statuses()
    assert st[0] == ("2024-03-08", "deferred") and any(s == "done" for _, s in st)
    assert {s: p.qty for s, p in r.b.server_positions().items()} == {NEW: 2}


def test_persistently_wide_spread_is_bounded_and_ends_flat(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch, spread=lambda s: 9.0)
    r.start()
    r.run(dt.date(2024, 3, 22))
    st = [s for _, s in r.statuses()]
    assert st[0] == "deferred" and st[1] == "flattened"
    assert "flattened" in st and "done" not in st
    assert r.b.server_positions() == {} and r.ledger.get() == {} and r.b.server_open_orders() == []
    assert r.ledger.get_meta(f"roll:{OLD}") == {}
    assert all(not (s == OLD and d > dt.date(2024, 3, 13)) for d, s, q in r.held_days)        # never carried into the expiry window


def test_old_leg_closed_by_something_else_mid_roll_ends_flat_without_reentry(tmp_path, monkeypatch):
    """Between the legs the old contract is closed by someone else (its own stop, or a manual flatten): the roll must not leave the new leg open."""
    r = Rig(tmp_path, monkeypatch)
    r.start()
    r.run(dt.date(2024, 3, 11))                                          # new leg open, the roll's close order for the old leg is working
    assert r.b.get_order("roll-MESH4-2024-03-08-close") is not None
    r.b.cancel("roll-MESH4-2024-03-08-close")
    r.b.flatten(OLD)                                                      # stands in for the old stop having filled first
    r.run(dt.date(2024, 3, 22))
    assert r.b.server_positions() == {} and r.ledger.get() == {}, (r.b.server_positions(), r.ledger.get(), r.statuses())
    assert r.b.server_open_orders() == [] and r.ledger.get_meta(f"roll:{OLD}") == {}
    assert "stopped_during_roll" in [s for _, s in r.statuses()]
    assert not [d for d, s, q in r.held_days if q < 0]


def test_unknown_expiry_is_logged_not_skipped_silently(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    r.ledger.set(OLD, Intent(OLD, 1, 4900.0, D0, "x", "", 1, None, "MES"))
    assert r.mgr.plan(dt.date(2024, 3, 8)) == []
    assert r.audit.of("roll", event="unknown_expiry")


def test_plan_is_deterministic_for_the_same_state(tmp_path, monkeypatch):
    runs = []
    for k in (0, 1):
        sub = tmp_path / str(k)
        sub.mkdir()
        r = Rig(sub, monkeypatch)
        r.start()
        r.run(dt.date(2024, 3, 22))
        runs.append(json.dumps(r.b.snapshot(), sort_keys=True))
    assert runs[0] == runs[1]


def test_execute_while_disconnected_is_blocked_and_changes_nothing(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    r.start()
    r.run(dt.date(2024, 3, 7))
    close = day_close_ns(dt.date(2024, 3, 8))
    r.b.advance_to(close + HOUR)
    p = r.mgr.plan(dt.date(2024, 3, 8))[0]
    before = json.dumps(r.b.snapshot(), sort_keys=True), r.ledger.get()
    r.b.disconnect()
    res = r.mgr.execute(p, TimeWindow(close, close + 4 * HOUR))
    assert res.status == "blocked"
    r.b.reconnect()
    assert not [o for o in r.b.inner._orders if o.startswith("roll-")]
    assert r.ledger.get() == before[1] and r.ledger.get_meta(f"roll:{OLD}") is None
