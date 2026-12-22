"""Swing T8: FakeSwingBroker (determinism, gaps, GTC persistence, restarts, disconnects, partial fills, 250-day fault run)."""

import datetime as dt
import json
import random

import pytest

from tradingharness.orders import BUY, SELL, TIF, EventKind, OrderRequest, OrderStatus, OrderType
from tradingharness.broker import SwingBroker
from tradingharness.clock import ManualClock, day_close_ns
from tradingharness.fake_broker import FakeBrokerConfig, FakeSwingBroker
from tradingharness.synth import synthetic_daily_bars
from tradingharness.types import DailyBar
from tests.conformance import CHECKS, run_suite

SYM = "MES"
D0 = dt.date(2024, 1, 2)


def flat_bars(n, px=5000.0, start=D0):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(DailyBar(d, px, px + 5, px - 5, px, px, 1000, "MESH4"))
        d += dt.timedelta(days=1)
    return out


def mk(bars, **cfg):
    return FakeSwingBroker({SYM: bars}, FakeBrokerConfig(**cfg), ManualClock(day_close_ns(bars[0].day) - 3600 * 10**9 * 30))


def buy(cid, qty=1):
    return OrderRequest(SYM, BUY, qty, OrderType.MARKET, client_id=cid)


# ------------------------------------------------------------------------------------------------ conformance
class ConfHarness:
    caps = {"disconnect", "swing", "restart", "oca"}

    def __init__(self):
        self.broker = FakeSwingBroker({}, FakeBrokerConfig(), ManualClock(0))
        self.d = dt.date(2023, 1, 2)

    def step(self, o, h, l, c=None):
        c = o if c is None else c
        while self.d.weekday() >= 5:
            self.d += dt.timedelta(days=1)
        self.broker.push_bar("MNQ", DailyBar(self.d, o, h, l, c, c, 1, "MNQH3"))
        self.d += dt.timedelta(days=1)

    def disconnect(self):
        self.broker.disconnect()

    def reconnect(self):
        self.broker.reconnect()

    def restart(self):
        self.broker.restart_broker_side()


def test_conformance_suite_green():
    res = run_suite(ConfHarness)
    assert {r.name for r in res} == set(CHECKS)
    assert [(r.name, r.detail) for r in res if r.status != "pass"] == []


def test_is_a_swingbroker():
    assert isinstance(mk(flat_bars(3)), SwingBroker)


# ------------------------------------------------------------------------------------------------ determinism
def scenario(seed):
    bars = synthetic_daily_bars(seed, 60)
    b = mk(bars)
    rng = random.Random(seed)
    for i in range(60):
        b.advance_to(day_close_ns(bars[i].day) + 3600 * 10**9)
        pos = b.positions()
        if not pos and rng.random() < 0.3:
            b.submit(buy(f"e{i}"))
        elif pos:
            if not any(o.tif is TIF.GTC for o in b.open_orders()):
                p = next(iter(pos.values()))
                b.place_protective_stop(SYM, abs(p.qty), p.avg_price * 0.98)
        b.events()
    return b


def test_determinism_byte_identical():
    a, c = scenario(7).snapshot(), scenario(7).snapshot()
    assert json.dumps(a, sort_keys=True) == json.dumps(c, sort_keys=True)
    assert json.dumps(a, sort_keys=True) != json.dumps(scenario(8).snapshot(), sort_keys=True)
    assert a["fills"], "the scenario must actually trade"


# ------------------------------------------------------------------------------------------------ gaps
def test_gap_through_gtc_stop_fills_at_open_not_stop():
    bars = flat_bars(6)
    b = mk(bars)
    b.advance_to(day_close_ns(bars[0].day))
    b.submit(buy("e"))
    b.advance_to(day_close_ns(bars[1].day))                       # entry fills at the open of bar 1 (5000)
    assert b.positions()[SYM].qty == 1
    st = b.place_protective_stop(SYM, 1, 4950.0)
    b.inject_gap(SYM, -0.05)                                      # next open ~4750, far below the stop
    evs = b.advance_to(day_close_ns(bars[2].day))
    stop_fills = [e for e in evs if e.kind is EventKind.FILL and e.client_id == st.client_id]
    assert len(stop_fills) == 1
    assert stop_fills[0].reason == "gap_stop"
    assert stop_fills[0].price == pytest.approx(5000.0 * 0.95) and stop_fills[0].price < 4950.0
    assert not b.positions() and not b.open_orders()


def test_stop_inside_bar_fills_at_stop_price():
    bars = flat_bars(6)
    bars[2] = DailyBar(bars[2].day, 5000.0, 5005.0, 4900.0, 4950.0, 4950.0, 1, "MESH4")
    b = mk(bars)
    b.advance_to(day_close_ns(bars[0].day))
    b.submit(buy("e"))
    b.advance_to(day_close_ns(bars[1].day))
    st = b.place_protective_stop(SYM, 1, 4950.0)
    evs = b.advance_to(day_close_ns(bars[2].day))
    f = [e for e in evs if e.kind is EventKind.FILL and e.client_id == st.client_id][0]
    assert f.reason == "stop" and f.price == 4950.0


# ------------------------------------------------------------------------------------------------ GTC / DAY / restart
def test_gtc_persists_across_days_and_broker_restart_day_orders_do_not():
    bars = flat_bars(8)
    b = mk(bars)
    b.advance_to(day_close_ns(bars[0].day))
    b.submit(buy("e"))
    b.advance_to(day_close_ns(bars[1].day))
    st = b.place_protective_stop(SYM, 1, 4000.0)
    day_lim = b.submit(OrderRequest(SYM, SELL, 1, OrderType.LIMIT, limit_price=6000.0, reduce_only=True, client_id="tgt"))
    b.advance_to(day_close_ns(bars[2].day))
    assert day_lim.status is OrderStatus.EXPIRED                  # DAY order lived one session
    assert st.status is OrderStatus.WORKING
    day2 = b.submit(OrderRequest(SYM, SELL, 1, OrderType.LIMIT, limit_price=6000.0, reduce_only=True, client_id="tgt2"))
    before = b.session
    b.restart_broker_side()
    assert b.session == before + 1
    assert day2.status is OrderStatus.CANCELLED                   # DAY order does not survive a broker restart
    assert [o.client_id for o in b.server_open_orders()] == [st.client_id]
    assert b.server_positions()[SYM].qty == 1
    b.advance_to(day_close_ns(bars[5].day))
    assert [o.client_id for o in b.server_open_orders()] == [st.client_id]     # still there days later


def test_drop_order_is_silent():
    bars = flat_bars(5)
    b = mk(bars)
    b.advance_to(day_close_ns(bars[0].day))
    b.submit(buy("e"))
    b.advance_to(day_close_ns(bars[1].day))
    st = b.place_protective_stop(SYM, 1, 4000.0)
    b.events()
    b.drop_order(st.client_id)
    assert b.events() == [] and not b.server_open_orders()


# ------------------------------------------------------------------------------------------------ disconnect
def run_with_disconnect(down):
    bars = synthetic_daily_bars(3, 30)
    b = mk(bars)
    b.seen = []
    for i in range(30):
        if down and i == 10:
            b.seen += b.advance_to(day_close_ns(bars[i - 1].day) + 3600 * 10**9)
            b.disconnect_for(23 * 3600)                           # down over the close of bar 10
        b.seen += b.advance_to(day_close_ns(bars[i].day) + 3600 * 10**9)
        if b.connected:
            if i == 8:
                b.submit(buy("e"))
            if i == 9:
                b.place_protective_stop(SYM, 1, bars[i].close * 0.9)
    return b


def test_disconnect_over_a_close_equals_no_disconnect_state():
    a, c = run_with_disconnect(False), run_with_disconnect(True)
    assert c.connected
    sa, sc = a.snapshot(), c.snapshot()
    for k in ("balance", "positions", "orders", "fills", "cursor", "now_ns"):
        assert sa[k] == sc[k], k
    kinds = [e.kind for e in c.seen]
    assert kinds.count(EventKind.RECONNECT) >= 1


def test_events_queued_during_outage_are_delivered_or_lost_on_request():
    for lose in (False, True):
        bars = flat_bars(6)
        b = mk(bars)
        b.advance_to(day_close_ns(bars[0].day))
        b.submit(buy("e"))
        b.disconnect_for(36 * 3600, lose_events=lose)
        assert b.advance_to(day_close_ns(bars[1].day)) == []      # bar 1 fills the entry while down
        got = b.advance_to(day_close_ns(bars[3].day))             # past the resume time: queued events arrive now
        assert b.connected and b.positions()[SYM].qty == 1
        fills = [e for e in got + b.events() if e.kind is EventKind.FILL]
        assert len(fills) == (0 if lose else 1)


# ------------------------------------------------------------------------------------------------ partial fills
def test_partial_entry_fills_and_stop_sized_to_filled_qty():
    bars = flat_bars(8)
    b = mk(bars, max_fill_per_bar=2)
    b.advance_to(day_close_ns(bars[0].day))
    o = b.submit(OrderRequest(SYM, BUY, 5, OrderType.LIMIT, limit_price=5010.0, tif=TIF.GTC, client_id="e"))
    evs = b.advance_to(day_close_ns(bars[1].day))
    assert [e.kind for e in evs if e.kind in (EventKind.PARTIAL_FILL, EventKind.FILL)] == [EventKind.PARTIAL_FILL]
    assert o.status is OrderStatus.PARTIALLY_FILLED and b.positions()[SYM].qty == 2
    with pytest.raises(Exception):
        b.place_protective_stop(SYM, 5, 4000.0)                   # cannot protect more than is filled
    st = b.place_protective_stop(SYM, 2, 4000.0)
    b.advance_to(day_close_ns(bars[2].day))
    b.advance_to(day_close_ns(bars[3].day))
    assert o.status is OrderStatus.FILLED and o.filled_qty == 5 and o.avg_fill_price == 5010.0
    assert b.positions()[SYM].qty == 5
    assert st.qty == 2                                            # the protective stop is still sized to what it was placed for: a stop manager must resize


def test_margin_controls():
    bars = flat_bars(4)
    b = mk(bars)
    b.advance_to(day_close_ns(bars[0].day))
    b.submit(buy("e"))
    b.advance_to(day_close_ns(bars[1].day))
    b.set_margin(2000.0, 1800.0)
    ms = b.margin_snapshot()
    assert (ms.init_margin, ms.maint_margin) == (2000.0, 1800.0)
    big = b.what_if_margin(buy("w", 5))
    assert big.would_reject and big.reason == "insufficient_margin"
    assert not b.what_if_margin(buy("w2", 1)).would_reject


# ------------------------------------------------------------------------------------------------ 250-day fault run
def fault_run(seed):
    n = 250
    bars = synthetic_daily_bars(seed, n)
    b = mk(bars)
    rng = random.Random(seed + 1000)
    naked_marks, opposite = [], 0
    for i in range(n):
        close = day_close_ns(bars[i].day)
        # faults, all drawn from the seeded rng
        r = rng.random()
        if i > 0 and r < 0.04:
            b.inject_gap(SYM, rng.choice((-1, 1)) * rng.uniform(0.01, 0.06))
        if 0.04 <= r < 0.08 and i > 0:
            b.advance_to(close - 2 * 3600 * 10**9)
            b.disconnect_for(3 * 3600)                            # down across the 21:00 close, back at 22:00
        b.advance_to(close)
        b.advance_to(close + 3600 * 10**9)                        # 22:00: the bot's end-of-day routine runs here
        if 0.08 <= r < 0.11:
            b.restart_broker_side()
        if not b.connected:
            b.advance_to(close + 2 * 3600 * 10**9)
        if r > 0.97 and b.server_open_orders():
            gtc = [o for o in b.server_open_orders() if o.tif is TIF.GTC]
            if gtc:
                b.drop_order(gtc[0].client_id)
        evs = b.events()                                          # noqa: F841  (the routine below reads server state, as a reconciler would)
        pos = b.server_positions()
        stops = {o.symbol: o for o in b.server_open_orders() if o.tif is TIF.GTC and o.req.reduce_only}
        if not pos and i % 3 == 0:
            b.submit(buy(f"e{i}"))
        for s, p in pos.items():
            st = stops.get(s)
            if st is None or st.qty != abs(p.qty):
                if st is not None:
                    b.cancel(st.client_id)
                b.place_protective_stop(s, abs(p.qty), p.avg_price * (0.985 if p.qty > 0 else 1.015))
        # end-of-day mark
        pos = b.server_positions()
        stops = [o for o in b.server_open_orders() if o.tif is TIF.GTC and o.req.reduce_only]
        for s, p in pos.items():
            if not any(o.symbol == s and o.qty == abs(p.qty) and o.side == -(1 if p.qty > 0 else -1) for o in stops):
                naked_marks.append((i, s))
            if p.qty < 0:
                opposite += 1
    return b, naked_marks, opposite


def test_250_day_fault_run_has_no_naked_mark_and_is_deterministic():
    b, naked, opposite = fault_run(11)
    assert naked == []
    assert opposite == 0
    assert len([f for f in b.inner.fills if f.reason in ("stop", "gap_stop")]) >= 1, "the run must exercise stops"
    assert any(f.reason == "gap_stop" for f in b.inner.fills), "the run must include a stop gapped through"
    b2, naked2, _ = fault_run(11)
    assert json.dumps(b.snapshot(), sort_keys=True) == json.dumps(b2.snapshot(), sort_keys=True)
