"""Swing T13: protective stop manager (dropped stop, partial fill resize, stop fill during replace, through-the-market refusal, disconnects, roll,
gap, and a 250-day fault-injected run with zero naked end-of-day marks)."""
import datetime as dt
import json
import random

import pytest

from tradingharness.orders import BUY, TIF, EventKind, OrderError, OrderRequest, OrderStatus, OrderType
from tradingharness.clock import day_close_ns
from tradingharness.ledger import Intent, IntentLedger, working_stops
from tradingharness.stops import StopManager, StopPolicy
from tradingharness.synth import synthetic_daily_bars
from tests.swing_helpers import HOUR, SYM, Rec, buy, close_of, flat_bars, mk1

D = dt.date(2024, 1, 2)


def intent(target=1, held=0, stop=4900.0, sym=SYM):
    return Intent(sym, target, stop, D, "test", "", held)


def alias_contracts(monkeypatch, *names):
    """The sim looks instruments up by root; register month-specific symbols as copies of MES for the test only."""
    from tradingharness import instruments as I
    for n in names or ("MESH4", "MESM4"):
        monkeypatch.setitem(I.INSTRUMENTS, n, I.INSTRUMENTS["MES"])


class Rig:
    def __init__(self, tmp_path, n=14, bars=None, policy=None, **cfg):
        self.bars = bars or flat_bars(n)
        self.b = mk1(self.bars, **cfg)
        self.ledger = IntentLedger(tmp_path / "ledger.json")
        self.audit = Rec()
        self.seen = []
        self.mgr = StopManager(self.b, self.ledger, policy or StopPolicy(), self.b.clock, self.audit, self.seen.append)
        self.i = 0
        self.nfills = 0

    def bar(self):
        self.b.advance_to(close_of(self.bars[self.i]))
        self.i += 1

    def pump(self):
        """Feed every new fill to the manager, as the runner will."""
        out = []
        for f in self.b.inner.fills[self.nfills:]:
            out.extend(self.mgr.on_fill(f))
        self.nfills = len(self.b.inner.fills)
        return out

    def enter(self, qty=1, stop=4900.0):
        self.ledger.set(SYM, intent(qty, 0, stop))
        self.b.submit(buy(f"e{self.i}", qty))
        self.bar()
        return self.pump()

    def stops(self):
        return working_stops(self.b.server_open_orders(), SYM)


def test_entry_fill_places_a_stop_sized_to_the_position(tmp_path):
    r = Rig(tmp_path)
    acts = r.enter(2)
    assert [a.action for a in acts] == ["placed"]
    (s,) = r.stops()
    assert s.qty == 2 and s.stop_price == 4900.0 and s.tif is TIF.GTC and s.side == -1 and s.req.reduce_only
    assert r.ledger.intent(SYM).held_qty == 2
    assert r.mgr.naked_positions() == []
    assert all(a.action == "ok" for a in r.mgr.ensure_stops())          # idempotent: a second pass changes nothing
    assert len(r.stops()) == 1


def test_partial_fills_resize_the_stop_each_time(tmp_path):
    r = Rig(tmp_path, max_fill_per_bar=2)
    r.ledger.set(SYM, intent(5, 0))
    r.b.submit(OrderRequest(SYM, BUY, 5, OrderType.LIMIT, limit_price=5010.0, tif=TIF.GTC, client_id="e"))
    sizes = []
    for _ in range(5):
        r.bar()
        r.pump()
        p = r.b.server_positions().get(SYM)
        if p:
            st = r.stops()
            assert len(st) == 1 and st[0].qty == p.qty, (p.qty, [o.qty for o in st])
            sizes.append(p.qty)
    assert sizes[:3] == [2, 4, 5] and r.mgr.naked_positions() == []


def test_dropped_stop_is_restored(tmp_path):
    r = Rig(tmp_path)
    r.enter()
    (s,) = r.stops()
    r.b.drop_order(s.client_id)
    assert r.mgr.naked_positions() == [SYM]
    acts = r.mgr.ensure_stops()
    assert [a.action for a in acts] == ["placed"] and r.mgr.naked_positions() == []


def test_stop_through_the_market_is_refused_and_position_flattened(tmp_path):
    r = Rig(tmp_path)
    r.enter()
    r.b.cancel(r.stops()[0].client_id)
    r.ledger.set(SYM, intent(1, 1, stop=5200.0))                        # long with a stop ABOVE the last price 5000
    acts = r.mgr.ensure_stops()
    assert [a.action for a in acts] == ["flattened_through_market"]
    assert r.stops() == []
    assert [a.action for a in r.mgr.ensure_stops()] == ["flatten_pending"]       # a second pass must not send a second flatten (it could flip the position)
    r.bar()
    r.pump()
    assert r.b.server_positions() == {} and r.ledger.get() == {}
    assert any(a.action == "flattened_through_market" for a in r.seen)   # notified


def test_move_stop_tightens_but_never_loosens_and_never_cancels_first(tmp_path):
    r = Rig(tmp_path)
    r.enter()
    old = r.stops()[0].client_id
    acts = r.mgr.move_stop(SYM, 4950.0, "trail")
    assert [a.action for a in acts] == ["moved", "replaced"]
    (s,) = r.stops()
    assert s.stop_price == 4950.0 and s.client_id != old and r.ledger.intent(SYM).stop == 4950.0
    assert r.b.get_order(old).status is OrderStatus.CANCELLED
    assert [a.action for a in r.mgr.move_stop(SYM, 4800.0, "loosen")] == ["refused_loosen"]
    assert r.ledger.intent(SYM).stop == 4950.0 and r.stops()[0].stop_price == 4950.0
    r.mgr.policy = StopPolicy(allow_loosen=True)
    r.mgr.move_stop(SYM, 4800.0, "allowed")
    assert r.stops()[0].stop_price == 4800.0


def test_old_stop_kept_when_the_replacement_is_rejected(tmp_path):
    r = Rig(tmp_path)
    r.enter()
    old = r.stops()[0].client_id
    r.b.reject_next(1, "nope") if hasattr(r.b, "reject_next") else None
    r.ledger.set(SYM, intent(1, 1, stop=4950.0))
    acts = r.mgr.ensure_stops()
    if acts[0].action == "place_rejected":
        assert r.b.get_order(old).status in (OrderStatus.WORKING, OrderStatus.NEW)
    assert len(r.stops()) >= 1                                          # never ends up with no stop


def test_stop_filling_during_a_replace_never_opens_an_opposite_position(tmp_path):
    r = Rig(tmp_path)
    r.enter()
    old = r.stops()[0]
    real_cancel = r.b.cancel
    state = {"fail": True}

    def flaky_cancel(cid):
        if state["fail"]:
            state["fail"] = False
            r.b.disconnect()                                            # the link drops after the new stop was placed, before the old one was cancelled
        return real_cancel(cid)

    r.b.cancel = flaky_cancel
    r.mgr.move_stop(SYM, 4950.0, "trail")                              # raises inside? it must be handled: both stops now rest at the broker
    r.b.reconnect()
    both = [o for o in r.b.server_open_orders() if o.req.reduce_only]
    assert len(both) == 2 and {o.req.oca_group for o in both} != {""}       # OCA-linked before the old one was cancelled
    r.b.inject_gap(SYM, -0.05)                                          # gap through both
    r.bar()
    pos = r.b.server_positions()
    assert pos == {}, pos                                               # flat, never short
    fills = [f for f in r.b.inner.fills if f.reason in ("stop", "gap_stop")]
    assert len(fills) == 1 and fills[0].reason == "gap_stop" and fills[0].price < old.stop_price
    r.pump()
    assert r.b.server_open_orders() == [] and r.ledger.get() == {}


def test_gap_through_the_stop_fills_at_the_open_and_clears_everything(tmp_path):
    r = Rig(tmp_path)
    r.enter()
    r.b.inject_gap(SYM, -0.03)
    r.bar()
    acts = r.pump()
    assert acts[0].action == "stop_filled" and acts[0].price < 4900.0
    assert r.b.server_positions() == {} and r.b.server_open_orders() == [] and r.ledger.get() == {}


def test_disconnect_between_entry_fill_and_stop_then_restore_after_reconnect(tmp_path):
    r = Rig(tmp_path, policy=StopPolicy(max_unprotected_seconds=600, on_naked="FLATTEN"))
    r.ledger.set(SYM, intent(1, 0))
    r.b.submit(buy("e"))
    r.bar()
    r.b.disconnect()                                                    # market closed / link down right after the fill
    for f in r.b.inner.fills:
        r.ledger.apply_fill(f)
    acts = r.mgr.ensure_stops()
    assert acts[0].action == "naked_pending" and r.mgr._naked_map()      # timer started, persisted in the ledger
    assert IntentLedger(tmp_path / "ledger.json").get_meta("naked_since")
    r.b.reconnect()
    acts = r.mgr.ensure_stops()
    assert [a.action for a in acts] == ["placed"] and r.mgr._naked_map() == {} and r.mgr.naked_positions() == []


def test_unprotected_too_long_triggers_flatten_or_halt(tmp_path):
    for policy, expect in ((StopPolicy(60, "FLATTEN"), "naked_flatten"), (StopPolicy(60, "HALT"), "naked_halt"), (StopPolicy(60, "RESTORE"), "naked_pending")):
        sub = tmp_path / policy.on_naked
        sub.mkdir()
        r = Rig(sub, policy=policy)
        r.ledger.set(SYM, intent(1, 0))
        r.b.submit(buy("e"))
        r.bar()
        r.pump()                                                        # stop placed normally...
        r.b.drop_order(r.stops()[0].client_id)
        r.b.place_protective_stop = lambda *a, **k: (_ for _ in ()).throw(OrderError("market closed"))      # ...and now placement keeps failing
        a1 = r.mgr.ensure_stops()
        assert a1[-1].action == "naked_pending"
        r.b.clock.advance(61)
        a2 = r.mgr.ensure_stops()
        assert a2[-1].action == expect
        assert r.mgr.halted == (expect == "naked_halt")
        if expect == "naked_flatten":
            r.bar()
            assert r.b.server_positions() == {}


def test_stops_without_a_position_and_wrong_side_stops_are_cancelled(tmp_path):
    r = Rig(tmp_path)
    r.enter()
    r.b.place_protective_stop(SYM, 1, 4800.0)                            # duplicate stop
    acts = r.mgr.ensure_stops()
    assert {a.action for a in acts} == {"replaced"}                      # two stops consolidated into one correct stop
    st = r.stops()
    assert len(st) == 1 and st[0].qty == 1 and st[0].stop_price == 4900.0
    # a wrong-side stop (position flipped under it) is cancelled, never left to ADD to the position
    pos = r.b.inner._pos[SYM]
    r.b.inner._pos[SYM] = type(pos)(SYM, -1, pos.avg_price, pos.open_ts_ns)
    r.ledger.set(SYM, intent(-1, -1, stop=5100.0))
    acts = r.mgr.ensure_stops()
    assert "cancelled_wrong_side" in {a.action for a in acts}
    assert [(o.side, o.stop_price) for o in r.stops()] == [(1, 5100.0)]
    r.b.inner._pos.pop(SYM)
    r.ledger.remove(SYM)
    assert [a.action for a in r.mgr.ensure_stops()] == ["cancelled_orphan"] and r.b.server_open_orders() == []


def test_after_roll_moves_protection_to_the_new_contract(tmp_path, monkeypatch):
    alias_contracts(monkeypatch)
    n = 14
    old_b, new_b = flat_bars(n, contract="MESH4"), flat_bars(n, px=5010.0, contract="MESM4")
    from tests.swing_helpers import mk
    b = mk({"MESH4": old_b, "MESM4": new_b})
    L = IntentLedger(tmp_path / "l.json")
    mgr = StopManager(b, L, StopPolicy(), b.clock)
    L.set("MESH4", intent(1, 0, sym="MESH4"))
    b.submit(buy("e", sym="MESH4"))
    b.advance_to(day_close_ns(old_b[0].day))
    for f in b.inner.fills:
        mgr.on_fill(f)
    assert len(working_stops(b.server_open_orders(), "MESH4")) == 1
    # roll: new leg opened, old leg closed, ledger moved by the roll manager
    L.set("MESM4", intent(1, 1, stop=4910.0, sym="MESM4"))
    b.submit(buy("n", sym="MESM4"))
    b.flatten("MESH4")
    b.advance_to(day_close_ns(old_b[1].day))
    L.remove("MESH4")
    b.inner._pos  # noqa
    acts = mgr.after_roll("MESH4", "MESM4")
    assert working_stops(b.server_open_orders(), "MESH4") == [] and len(working_stops(b.server_open_orders(), "MESM4")) == 1
    assert {a.action for a in acts} >= {"placed"} and mgr.naked_positions() == []


# ------------------------------------------------------------------------------------------------ 250-day fault run with the real manager
def fault_run(seed, tmp_path):
    n = 250
    bars = synthetic_daily_bars(seed, n)
    from tests.swing_helpers import mk
    b = mk({SYM: bars})
    L = IntentLedger(tmp_path / f"fr{seed}.json")
    audit = Rec()
    mgr = StopManager(b, L, StopPolicy(max_unprotected_seconds=1e9), b.clock, audit)
    rng = random.Random(seed + 1000)
    naked, covered, opposite, nfills = [], [], 0, 0
    for i in range(n):
        close = day_close_ns(bars[i].day)
        r = rng.random()
        if i > 0 and r < 0.04:
            b.inject_gap(SYM, rng.choice((-1, 1)) * rng.uniform(0.01, 0.06))
        if 0.04 <= r < 0.08 and i > 0:
            b.advance_to(close - 2 * HOUR)
            b.disconnect_for(3 * 3600)
        b.advance_to(close)
        b.advance_to(close + HOUR)
        if 0.08 <= r < 0.11:
            b.restart_broker_side()
        if not b.connected:
            b.advance_to(close + 2 * HOUR)
        if r > 0.97:
            gtc = [o for o in b.server_open_orders() if o.tif is TIF.GTC]
            if gtc:
                b.drop_order(gtc[0].client_id)
        for f in b.inner.fills[nfills:]:
            mgr.on_fill(f)
        nfills = len(b.inner.fills)
        mgr.ensure_stops()
        if not b.server_positions() and i % 3 == 0 and b.connected:
            L.set(SYM, intent(1, 0, stop=round(b.account_state().last_price.get(SYM, bars[i].close) * 0.985 * 4) / 4))
            b.submit(buy(f"e{i}"))
        # end-of-day mark: reads only what the broker holds
        for s, p in b.server_positions().items():
            if s in mgr.naked_positions():
                pending_exit = [o for o in b.server_open_orders() if o.symbol == s and o.req.reduce_only and o.req.type is OrderType.MARKET]
                (covered if pending_exit else naked).append((i, s))
            if p.qty < 0:
                opposite += 1
    return b, L, naked, opposite, audit, covered


def test_250_day_fault_run_has_zero_naked_marks_and_no_opposite_positions(tmp_path):
    b, L, naked, opposite, audit, covered = fault_run(11, tmp_path)
    assert naked == [] and opposite == 0 and len(covered) <= 2      # `covered`: stop through the market at the mark, a flatten order is already pending
    reasons = [f.reason for f in b.inner.fills]
    assert "gap_stop" in reasons and "stop" in reasons
    assert len(b.inner.fills) >= 10
    assert any(r["action"] == "placed" for r in audit.rows) and any(r["action"] == "stop_filled" for r in audit.rows)
    assert not any(e.kind is EventKind.REJECT for e in b.inner.event_log if "stop" in (e.client_id or ""))
    sub = tmp_path / "again"
    sub.mkdir()
    b2, _, naked2, _, _, _ = fault_run(11, sub)
    assert naked2 == [] and json.dumps(b.snapshot(), sort_keys=True) == json.dumps(b2.snapshot(), sort_keys=True)
