"""``FakeSwingBroker``: the deterministic offline broker of the swing stack (plan 3.2, task T8).

Layers: ``_SwingSim`` (an ``OrderSimBroker`` with true partial fills, DAY/GTC lifetimes and nothing else changed) inside the existing
``FakeLiveBroker`` fault layer (disconnects, rejects, held acks, duplicate events), driven by DAILY bars and an injected ``ManualClock``.
No I/O, no randomness, no machine clock: the same bars, config and call sequence give a byte-identical ``snapshot()``.

Semantics (all inherited from the causal sim unless noted):

* an order submitted after bar t works from bar t+1; market orders fill at the open of the next bar, a stop that the next bar GAPS
  through fills at that bar's OPEN with reason ``gap_stop`` (never at the stop price);
* DAY orders (the v1 default) live for ONE session and are then EXPIRED; GTC orders persist across sessions and across
  ``restart_broker_side()``. Bracket legs follow their position (they are treated as GTC);
* ``max_fill_per_bar`` makes ENTRY orders without a bracket fill in pieces (PARTIAL_FILL events, ``PARTIALLY_FILLED`` status, position grows
  piece by piece), so protective stops must be sized to the FILLED quantity;
* the market keeps moving while the connection is down; events queue and are delivered after reconnect (or are lost with ``lose_events``);
* margin figures are TEST PLACEHOLDERS (``FakeBrokerConfig``), not any broker's numbers.

``STOP_LIMIT`` orders are rejected (``stop_limit_unsupported``) as in the intraday sim.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field, replace
from typing import Optional

from tradingharness.instruments import get_instrument
from tradingharness.fake_live_broker import FakeLiveBroker
from tradingharness.orders import TIF, AccountState, BrokerEvent, EventKind, Fill, Order, OrderError, OrderRequest, OrderStatus, OrderType, Role, WORKING_STATES
from tradingharness.simbroker import OrderSimBroker
from tradingharness.bar_types import BarEvent
from tradingharness.clock import NS_PER_S, ManualClock, day_close_ns
from tradingharness.types import BrokerHealth, BrokerPosition, ContractSpec, DailyBar, MarginImpact, MarginSnapshot

__all__ = ["FakeBrokerConfig", "FakeSwingBroker"]

_LEG_ROLES = (Role.STOP_LEG, Role.TARGET_LEG)


@dataclass(frozen=True)
class FakeBrokerConfig:
    start_balance: float = 5000.0
    account_label: str = "paper"
    init_margin_per_lot: float = 1200.0          # TEST PLACEHOLDER
    maint_margin_per_lot: float = 1100.0         # TEST PLACEHOLDER
    max_fill_per_bar: Optional[int] = None       # None: whole orders; N: entry orders fill at most N lots per bar
    expire_day_orders: bool = True
    k_ticks: int = 1


class _SwingSim(OrderSimBroker):
    """OrderSimBroker + partial entry fills + DAY expiry. Everything else is the unchanged sim."""

    def __init__(self, cap: Optional[int], expire_day: bool, **kw) -> None:
        super().__init__(**kw)
        self.cap = cap
        self.expire_day = expire_day

    def on_bar(self, bar, entry_ok: bool = True, day: Optional[int] = None) -> None:
        resumed = [o for o in self._working if o.status is OrderStatus.PARTIALLY_FILLED and o.symbol == bar.symbol]
        for o in resumed:                                    # the base sim only processes WORKING orders
            o.status = OrderStatus.WORKING
        super().on_bar(bar, entry_ok, day)
        for o in resumed:
            if o.status is OrderStatus.WORKING and o.filled_qty > 0:
                o.status = OrderStatus.PARTIALLY_FILLED
        if self.expire_day:
            for o in list(self._working):
                if o.symbol == bar.symbol and o.tif is TIF.DAY and o.role not in _LEG_ROLES and o.status in WORKING_STATES:
                    self._expire(o, "day_expired")

    def _expire(self, o: Order, reason: str) -> None:
        o.status = OrderStatus.EXPIRED
        o.reject_reason = reason
        self._working = [w for w in self._working if w is not o]
        self._emit(EventKind.EXPIRED, o, reason=reason)

    def _execute(self, o: Order, price: float, ts: int, reason: str) -> None:
        capped = (self.cap is not None and o.role is Role.ENTRY and o.req.bracket is None and not o.req.reduce_only and o.remaining > self.cap)
        prev_q, prev_avg = o.filled_qty, o.avg_fill_price
        if not capped:
            super()._execute(o, price, ts, reason)
            if prev_q > 0:                                   # the final piece of a partially filled order: keep the true average
                o.avg_fill_price = (prev_avg * prev_q + price * (o.qty - prev_q)) / o.qty
            return
        qty = self.cap
        o.avg_fill_price = (prev_avg * prev_q + price * qty) / (prev_q + qty)
        o.filled_qty = prev_q + qty
        o.status = OrderStatus.PARTIALLY_FILLED
        fill = Fill(o.client_id, ts, price, qty, o.side, o.symbol, o.role, reason)
        self.fills.append(fill)
        self._emit(EventKind.PARTIAL_FILL, o, price=price, qty=qty, ts_ns=ts, fill=fill, reason=reason)
        self._book(o.symbol, o.side, qty, price, ts)


def _third_friday(y: int, m: int) -> _dt.date:
    d = _dt.date(y, m, 1)
    return d + _dt.timedelta(days=(4 - d.weekday()) % 7 + 14)


def _next_quarterly_expiry(today: _dt.date) -> _dt.date:
    y = today.year
    for yy in (y, y + 1):
        for m in (3, 6, 9, 12):
            e = _third_friday(yy, m)
            if e >= today:
                return e
    raise AssertionError("unreachable")


class FakeSwingBroker(FakeLiveBroker):
    def __init__(self, bars: Optional[dict] = None, cfg: Optional[FakeBrokerConfig] = None, clock: Optional[ManualClock] = None) -> None:
        self.cfg = cfg or FakeBrokerConfig()
        self.clock = clock or ManualClock(0)
        inner = _SwingSim(self.cfg.max_fill_per_bar, self.cfg.expire_day_orders, k_ticks=self.cfg.k_ticks, start_balance=self.cfg.start_balance,
                          cost_profile=None, account_one_position=False, record_events=True)
        super().__init__(inner=inner)
        self._bars: dict = {s: list(v) for s, v in (bars or {}).items()}
        self._cursor: dict = {s: 0 for s in self._bars}
        self._resume_ns: Optional[int] = None
        self._lose = False
        self._n_stops = 0
        self.session = 1
        self._last_ev_ts: Optional[int] = None
        self.margin = {"init": float(self.cfg.init_margin_per_lot), "maint": float(self.cfg.maint_margin_per_lot)}

    # ------------------------------------------------------------------ market driver
    def push_bar(self, symbol: str, bar: DailyBar) -> None:
        """Append one bar to the symbol's series and process it (used by harnesses that generate bars on the fly). The events stay queued
        for ``events()`` (nothing is delivered here)."""
        self._bars.setdefault(symbol, []).append(bar)
        self._cursor.setdefault(symbol, len(self._bars[symbol]) - 1)
        self.advance_to(day_close_ns(bar.day), deliver=False)

    def _next_bar(self, ts_limit: int):
        best = None
        for s in sorted(self._bars):
            i = self._cursor[s]
            if i < len(self._bars[s]):
                ts = day_close_ns(self._bars[s][i].day)
                if ts <= ts_limit and (best is None or ts < best[0]):
                    best = (ts, s, i)
        return best

    def advance_to(self, ts_ns: int, deliver: bool = True) -> list:
        """Process every bar completed up to ``ts_ns`` (fills, stops, expiries). Returns the events delivered by this call (empty while
        disconnected: they are queued; with ``deliver=False`` they stay queued for ``events()``)."""
        while True:
            nxt = self._next_bar(ts_ns)
            if nxt is None:
                break
            ts, sym, i = nxt
            self._maybe_resume(ts)
            self.clock.advance_to(max(self.clock.now_ns(), ts))
            b = self._bars[sym][i]
            self._cursor[sym] = i + 1
            ev = BarEvent(sym, ts, b.open, b.high, b.low, b.close)
            self.on_bar(ev, True, b.day.toordinal())
        self._maybe_resume(ts_ns)
        self.clock.advance_to(max(self.clock.now_ns(), ts_ns))
        return self.events() if (deliver and self.connected) else []

    def _maybe_resume(self, upto_ns: int) -> None:
        if self._resume_ns is not None and self._resume_ns <= upto_ns:
            self.clock.advance_to(max(self.clock.now_ns(), self._resume_ns))
            self._resume_ns = None
            self.reconnect()

    def processed_bars(self, symbol: str) -> list:
        return self._bars.get(symbol, [])[: self._cursor.get(symbol, 0)]

    # ------------------------------------------------------------------ fault injection
    def inject_gap(self, symbol: str, gap_pct: float) -> None:
        """Shift every NOT YET processed bar of ``symbol`` by ``gap_pct`` (a persistent level shift: the next open gaps by that fraction of
        the previous close, and the series continues from the new level)."""
        if not gap_pct > -1.0:
            raise ValueError("gap_pct must be > -1")
        k = 1.0 + gap_pct
        i0 = self._cursor.get(symbol, 0)
        bars = self._bars.get(symbol, [])
        for j in range(i0, len(bars)):
            b = bars[j]
            bars[j] = replace(b, open=b.open * k, high=b.high * k, low=b.low * k, close=b.close * k,
                              settle=None if b.settle is None else b.settle * k)

    def disconnect_for(self, seconds: float, lose_events: bool = False) -> None:
        """Go down now and come back automatically ``seconds`` later (clock time, taken when ``advance_to`` passes it)."""
        if seconds < 0:
            raise ValueError("seconds must be >= 0")
        self.disconnect()
        self._resume_ns = self.clock.now_ns() + int(seconds * NS_PER_S)
        self._lose = bool(lose_events)

    def reconnect(self) -> None:
        if self._lose:
            self.inner._events.clear()                       # the outage's events are gone for good (the server state is not)
            self._lose = False
        self._resume_ns = None
        super().reconnect()

    def restart_broker_side(self) -> None:
        """The broker restarts: positions and GTC orders persist, DAY orders are cancelled, the session id changes, clients get RECONNECT."""
        self.session += 1
        for o in list(self.inner.open_orders()):
            if o.tif is TIF.DAY and o.role not in _LEG_ROLES:
                self.inner._cancel(o, "broker_restart")
        self.inner._emit(EventKind.RECONNECT, reason="broker_restart")

    def drop_order(self, client_id: str) -> None:
        """A working order silently vanishes at the broker: no event, no status change a client could see through ``events``."""
        o = self.inner.get_order(client_id)
        if o is None or o.status not in WORKING_STATES:
            raise KeyError(client_id)
        o.status = OrderStatus.CANCELLED
        o.reject_reason = "dropped_silently"
        self.inner._working = [w for w in self.inner._working if w is not o]

    def set_margin(self, init: float, maint: float) -> None:
        if not (init >= maint >= 0):
            raise ValueError("need init >= maint >= 0")
        self.margin = {"init": float(init), "maint": float(maint)}

    # ------------------------------------------------------------------ SwingBroker surface
    def connect(self) -> None:
        if not self.connected:
            self.reconnect()

    def events(self) -> list:
        evs = super().events()
        if evs:
            self._last_ev_ts = max(self._last_ev_ts or 0, evs[-1].ts_ns)
        return evs

    def health(self) -> BrokerHealth:
        self._need("health")
        age = None if self._last_ev_ts is None else max(0.0, (self.clock.now_ns() - self._last_ev_ts) / NS_PER_S)
        return BrokerHealth(self.connected, self.clock.now_ns(), age, self.cfg.account_label, f"session {self.session}")

    def resolve_contract(self, root: str, now_ns: int) -> ContractSpec:
        self._need("resolve_contract")
        ins = get_instrument(root)
        today = _dt.datetime.fromtimestamp(now_ns / NS_PER_S, tz=_dt.timezone.utc).date()
        exp = _next_quarterly_expiry(today)
        code = {3: "H", 6: "M", 9: "U", 12: "Z"}[exp.month]
        sym = f"{root}{code}{exp.year % 10}"
        return ContractSpec(root, sym, "FAKE-" + sym, exp, ins.point_value, ins.tick_points)

    def historical_daily(self, spec: ContractSpec, n: int) -> list:
        self._need("historical_daily")
        return list(self.processed_bars(spec.root)[-n:]) if n > 0 else []

    def server_positions(self) -> dict:
        self._need("server_positions")
        return {s: BrokerPosition(s, "FAKE-" + s, p.qty, p.avg_price, None) for s, p in self.inner.positions().items()}

    def server_open_orders(self) -> list:
        self._need("server_open_orders")
        return list(self.inner.open_orders())

    def margin_snapshot(self) -> MarginSnapshot:
        self._need("margin_snapshot")
        lots = sum(abs(p.qty) for p in self.inner.positions().values())
        nl = self.inner.account_state().equity
        init, maint = lots * self.margin["init"], lots * self.margin["maint"]
        return MarginSnapshot(self.clock.now_ns(), nl, init, maint, nl - maint)

    def what_if_margin(self, req: OrderRequest) -> MarginImpact:
        self._need("what_if_margin")
        snap = self.margin_snapshot()
        d_init, d_maint = req.qty * self.margin["init"], req.qty * self.margin["maint"]
        after = snap.excess_liquidity - d_maint
        return MarginImpact(d_init, d_maint, after, after < 0, "insufficient_margin" if after < 0 else "")

    def place_protective_stop(self, symbol: str, qty: int, stop: float, tif: TIF = TIF.GTC) -> Order:
        self._need("place_protective_stop")
        p = self.inner.positions().get(symbol)
        if p is None or p.qty == 0:
            raise OrderError("no position to protect")
        if qty > abs(p.qty):
            raise OrderError("protective stop larger than the position")
        self._n_stops += 1
        req = OrderRequest(symbol, -p.side, qty, OrderType.STOP, stop_price=stop, reduce_only=True, tif=tif,
                           client_id=f"pstop-{symbol}-{self._n_stops}", tag="protective_stop")
        return self.submit(req)

    def link_oca(self, ids: list, group: str) -> None:
        self._need("link_oca")
        orders = [self.inner.get_order(i) for i in ids]
        if len(orders) < 2 or any(o is None or o.status not in WORKING_STATES for o in orders):
            raise OrderError("OCA needs >= 2 working orders")
        if len({o.symbol for o in orders}) != 1 or not group:
            raise OrderError("OCA members must share a symbol and a group name")
        for o in orders:
            o.req = replace(o.req, oca_group=group)
            o.oco_group = group

    # ------------------------------------------------------------------ determinism
    def snapshot(self) -> dict:
        """Everything observable, JSON-serialisable and ordered: two runs are equal iff ``json.dumps(a, sort_keys=True)`` is equal."""
        sim = self.inner
        orders = {}
        for cid in sorted(sim._orders):
            o = sim._orders[cid]
            orders[cid] = [o.broker_id, o.status.value, o.side, o.qty, o.filled_qty, o.avg_fill_price, o.limit_price, o.stop_price, o.tif.value,
                           o.req.oca_group, o.role.value, o.reject_reason]
        ev = [[e.kind.value, e.ts_ns, e.client_id, e.price, e.qty, e.side, e.symbol, e.reason, e.seq] for e in (sim.event_log or [])]
        return {
            "now_ns": self.clock.now_ns(), "session": self.session, "connected": self.connected,
            "cursor": {s: self._cursor[s] for s in sorted(self._cursor)},
            "balance": sim.balance, "positions": {s: [p.qty, p.avg_price] for s, p in sorted(sim.positions().items())},
            "orders": orders, "fills": [[f.order_id, f.ts_ns, f.price, f.qty, f.side, f.symbol, f.reason] for f in sim.fills],
            "events": ev, "margin": [self.margin["init"], self.margin["maint"]],
        }
