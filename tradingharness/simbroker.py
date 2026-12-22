"""``OrderSimBroker``: the simulated broker of the L0 order model (``tradingharness.orders``). Pre-registration section 3.

NOT the VTrade broker of ``tradingharness.paper.broker`` (that one serves the parity-verified 5.x engine and is untouched).

Fill semantics (strict next bar, as 5.2):

* an order submitted after the close of bar t becomes WORKING at bar t+1;
* per bar, in this order: (i) market orders at the bar OPEN; (ii) orders protecting an existing position: stops and trailing stops first
  (STOP FIRST when stop and target both lie inside the bar; a bar that opens through a stop fills at the open), then target limits;
  (iii) resting ENTRY orders in submission order (optionally only the oldest, ``fifo_entries``), subject to the engine's ``entry_ok``;
* a resting LIMIT fills only when the bar trades through the limit by ``k_ticks`` (default 1; 0 = touch) and fills at the limit;
* an entry fill activates its bracket legs (OCO, held here as the broker would hold them); the legs are tested on the SAME bar;
* ``account_one_position`` (engine default): an entry fill cancels every other resting ENTRY order (OCO between entries);
* costs only through ``friction_model`` (charged per contract when a position reduces); realism switches (stop slippage, latency)
  default OFF and then no price arithmetic is done.
"""

from __future__ import annotations

from typing import Optional

from tradingharness import friction_model as fm
from tradingharness.instruments import get_instrument
from tradingharness.orders import AccountState, BrokerEvent, EventKind, Fill, Order, OrderError, OrderRequest, OrderStatus, OrderType, Position, Role, TERMINAL, WORKING_STATES, Bracket

__all__ = ["OrderSimBroker", "round_trip_cost_usd"]


def round_trip_cost_usd(symbol: str, price: float, qty: int, profile: Optional[str], spread_ticks: float = fm.SPREAD_TICKS_DEFAULT) -> float:
    """Round-trip cost of ``qty`` contracts, only via ``friction_model`` (the micro's venue cost fraction; a mini is priced as its micro
    scaled by the point-value ratio: the model has no mini venue cost)."""

    if profile is None:
        return 0.0
    ins = get_instrument(symbol)
    micro = ins.symbol if ins.kind == "micro" else ins.micro
    frac = float(fm.instrument_round_trip_cost_frac(micro, profile, price, 1.0, spread_ticks))
    return frac * price * ins.point_value * qty


class OrderSimBroker:
    def __init__(self, *, k_ticks: int = 1, stop_slippage_ticks: float = 0.0, latency_s: float = 0.0, account_one_position: bool = True,
                 fifo_entries: bool = False, start_balance: float = 50_000.0, cost_profile: Optional[str] = "prop_firmb_50k",
                 spread_ticks: float = fm.SPREAD_TICKS_DEFAULT, record_events: bool = False) -> None:
        if k_ticks < 0 or stop_slippage_ticks < 0 or latency_s < 0:
            raise ValueError("realism parameters must be non-negative")
        self.k_ticks = int(k_ticks)
        self.stop_slippage_ticks = float(stop_slippage_ticks)
        self.latency_s = float(latency_s)
        self.account_one_position = account_one_position
        self.fifo_entries = fifo_entries
        self.cost_profile = cost_profile
        self.spread_ticks = spread_ticks
        self.balance = float(start_balance)
        self.realized_today = 0.0
        self.day = 0
        self.n_trades = 0
        self.now_ts = 0
        self.last_price: dict[str, float] = {}
        self._orders: dict[str, Order] = {}
        self._working: list[Order] = []              # NEW (queued) and WORKING orders in submission order
        self._pos: dict[str, Position] = {}
        self._events: list[BrokerEvent] = []
        self._evseq = 0
        self._seq = 0
        self._bseq = 0
        self.event_log: Optional[list] = [] if record_events else None     # every event ever emitted (the conformance test reads it)
        self.fills: list[Fill] = []                  # every fill ever (the audit trail the conformance test reads)

    # ------------------------------------------------------------------ helpers
    def _emit(self, kind: EventKind, o: Optional[Order] = None, **kw) -> BrokerEvent:
        self._evseq += 1
        ev = BrokerEvent(kind, kw.pop("ts_ns", self.now_ts), o.client_id if o is not None else kw.pop("client_id", ""),
                         seq=self._evseq, symbol=o.symbol if o is not None else kw.pop("symbol", ""),
                         side=o.side if o is not None else kw.pop("side", 0), role=o.role if o is not None else None, **kw)
        self._events.append(ev)
        if self.event_log is not None:
            self.event_log.append(ev)
        return ev

    @staticmethod
    def _tick(symbol: str) -> float:
        return get_instrument(symbol).tick_points

    @staticmethod
    def _pv(symbol: str) -> float:
        return get_instrument(symbol).point_value

    def _cost_usd(self, symbol: str, price: float, n: int) -> float:
        return round_trip_cost_usd(symbol, price, n, self.cost_profile, self.spread_ticks)

    # ------------------------------------------------------------------ Broker protocol
    def submit(self, req: OrderRequest) -> Order:
        if not req.client_id:
            raise OrderError("the broker needs a client_id (the engine derives one when blank)")
        old = self._orders.get(req.client_id)
        if old is not None:                                      # idempotent: same id, no second order
            return old
        self._seq += 1
        self._bseq += 1
        o = Order(req, f"SIM{self._bseq}", OrderStatus.NEW, Role.EXIT if req.reduce_only else Role.ENTRY, seq=self._seq,
                  submit_ts_ns=self.now_ts, limit_price=req.limit_price, stop_price=req.stop_price, trail_ticks=req.trail_ticks, qty=req.qty)
        self._orders[req.client_id] = o
        if req.type is OrderType.STOP_LIMIT:                     # v2 type: not simulated by the intraday sim
            return self._reject(o, "stop_limit_unsupported")
        if req.oca_group:
            o.oco_group = req.oca_group
        if req.reduce_only:
            p = self._pos.get(req.symbol)
            if p is None or p.side == req.side:
                return self._reject(o, "reduce_only_no_position")
        self._working.append(o)
        self._emit(EventKind.ACK, o)
        return o

    def _reject(self, o: Order, reason: str) -> Order:
        o.status = OrderStatus.REJECTED
        o.reject_reason = reason
        self._emit(EventKind.REJECT, o, reason=reason)
        return o

    def get_order(self, client_id: str) -> Optional[Order]:
        return self._orders.get(client_id)

    def cancel(self, client_id: str, reason: str = "cancel") -> bool:
        o = self._orders.get(client_id)
        if o is None or o.status not in WORKING_STATES:
            return False
        self._cancel(o, reason)
        return True

    def _cancel(self, o: Order, reason: str) -> None:
        o.status = OrderStatus.CANCELLED
        o.reject_reason = reason if not o.reject_reason else o.reject_reason
        self._working = [w for w in self._working if w is not o]
        self._emit(EventKind.CANCEL, o, reason=reason)

    def modify(self, client_id: str, *, qty: Optional[int] = None, limit_price: Optional[float] = None,
               stop_price: Optional[float] = None, trail_ticks: Optional[float] = None) -> bool:
        o = self._orders.get(client_id)
        if o is None or o.status not in WORKING_STATES:
            return False
        if limit_price is not None and o.type is not OrderType.LIMIT:
            return False
        if stop_price is not None and o.type is not OrderType.STOP:
            return False
        if trail_ticks is not None and o.type is not OrderType.TRAILING_STOP:
            return False
        for v in (limit_price, stop_price, trail_ticks):
            if v is not None and not v > 0:
                return False
        if qty is not None and (not isinstance(qty, int) or isinstance(qty, bool) or qty < max(1, o.filled_qty)):
            return False
        if limit_price is not None:
            o.limit_price = limit_price
        if stop_price is not None:
            o.stop_price = stop_price
        if trail_ticks is not None:
            o.trail_ticks = trail_ticks
        if qty is not None:
            o.qty = qty
        self._emit(EventKind.ACK, o, reason="modify")
        return True

    def cancel_all(self, symbol: Optional[str] = None) -> int:
        n = 0
        for o in list(self._working):
            if symbol is None or o.symbol == symbol:
                self._cancel(o, "cancel_all")
                n += 1
        return n

    def flatten(self, symbol: Optional[str] = None) -> int:
        """Cancel every working order of the symbol (bracket legs included) and send a market close of the position."""

        n = 0
        syms = [symbol] if symbol is not None else sorted(self._pos)
        for s in syms:
            self.cancel_all(s)
            p = self._pos.get(s)
            if p is not None and p.qty != 0:
                self._seq += 1
                self._bseq += 1
                cid = f"flat-{s}-{self.now_ts}-{self._seq}"
                req = OrderRequest(s, -p.side, abs(p.qty), OrderType.MARKET, reduce_only=True, client_id=cid, tag="flatten")
                o = Order(req, f"SIM{self._bseq}", OrderStatus.NEW, Role.EXIT, seq=self._seq, submit_ts_ns=self.now_ts, qty=abs(p.qty))
                self._orders[cid] = o
                self._working.append(o)
                self._emit(EventKind.ACK, o)
                n += 1
        return n

    def positions(self) -> dict:
        return {s: p for s, p in self._pos.items() if p.qty != 0}

    def open_orders(self) -> list:
        return list(self._working)

    def events(self) -> list:
        ev, self._events = self._events, []
        return ev

    def account_state(self) -> AccountState:
        open_pnl = 0.0
        for s, p in self._pos.items():
            lp = self.last_price.get(s, p.avg_price)
            open_pnl += p.qty * self._pv(s) * (lp - p.avg_price)
        return AccountState(self.balance, self.realized_today, open_pnl, self.balance + open_pnl, self.day, self.n_trades,
                            dict(self.last_price))

    # ------------------------------------------------------------------ simulation entry point
    def on_bar(self, bar, entry_ok: bool = True, day: Optional[int] = None) -> None:
        """Process one COMPLETED bar (``bar`` has ``symbol, ts_ns, open, high, low, close``). Orders submitted before this call fill here."""

        self.now_ts = bar.ts_ns
        if day is not None and day != self.day:
            self.day = day
            self.realized_today = 0.0
        sym = bar.symbol
        if self._working:
            for o in self._working:
                if o.status is OrderStatus.NEW and o.symbol == sym:
                    o.status = OrderStatus.WORKING
                    if o.type is OrderType.TRAILING_STOP:
                        o.extra["ext"] = self.last_price.get(sym, bar.open)       # reference at activation: the last known price
            mine = [o for o in self._working if o.symbol == sym and o.status in (OrderStatus.WORKING, OrderStatus.PARTIALLY_FILLED)]
            if mine:
                self._fill_markets(bar, mine)
                self._protect(bar)
                self._fill_entries(bar, entry_ok)
                self._update_trailing(bar)
        self.last_price[sym] = bar.close

    # ------------------------------------------------------------------ fills
    def _fill_markets(self, bar, mine) -> None:
        tick = self._tick(bar.symbol)
        f = self.latency_s / 60.0
        for o in mine:
            if o.type is not OrderType.MARKET or o.status not in (OrderStatus.WORKING,):
                continue
            px = bar.open
            if f > 0.0:
                adv = max(bar.high - bar.open, 0.0) if o.side > 0 else max(bar.open - bar.low, 0.0)
                px = bar.open + o.side * f * adv
            self._execute(o, px, bar.ts_ns, "market")

    def _stop_hit(self, o: Order, bar) -> Optional[tuple]:
        """(price, reason) when a STOP / TRAILING order triggers on this bar, else None."""

        tick = self._tick(bar.symbol)
        if o.type is OrderType.TRAILING_STOP:
            ext = o.extra["ext"]
            lvl = ext - o.trail_ticks * tick if o.side < 0 else ext + o.trail_ticks * tick
            reason = "trailing_stop"
        else:
            lvl = o.stop_price
            reason = "stop"
        slip = self.stop_slippage_ticks * tick
        if o.side < 0:                                   # sell stop
            if bar.low <= lvl:
                if bar.open < lvl:
                    return bar.open, "gap_" + reason
                return (lvl - slip if slip else lvl), reason
        else:
            if bar.high >= lvl:
                if bar.open > lvl:
                    return bar.open, "gap_" + reason
                return (lvl + slip if slip else lvl), reason
        return None

    def _limit_hit(self, o: Order, bar) -> bool:
        k = self.k_ticks * self._tick(bar.symbol)
        if o.side > 0:
            return bar.low <= o.limit_price - k if k else bar.low <= o.limit_price
        return bar.high >= o.limit_price + k if k else bar.high >= o.limit_price

    def _protect(self, bar) -> None:
        """Orders that reduce an existing position: stops first, then limits (stop wins a bar that holds both)."""

        sym = bar.symbol
        for pass_ in ("stop", "limit"):
            for o in list(self._working):
                if o.symbol != sym or o.status is not OrderStatus.WORKING or (o.role is Role.ENTRY and not o.req.reduce_only):
                    continue
                p = self._pos.get(sym)
                if p is None or p.qty == 0 or p.side == o.side:
                    continue
                if o.type is OrderType.MARKET:
                    continue
                if pass_ == "stop" and o.type in (OrderType.STOP, OrderType.TRAILING_STOP):
                    hit = self._stop_hit(o, bar)
                    if hit is not None:
                        self._execute(o, hit[0], bar.ts_ns, hit[1])
                elif pass_ == "limit" and o.type is OrderType.LIMIT and self._limit_hit(o, bar):
                    self._execute(o, o.limit_price, bar.ts_ns, "target" if o.role is Role.TARGET_LEG else "limit")

    def _fill_entries(self, bar, entry_ok: bool) -> None:
        sym = bar.symbol
        if not entry_ok:
            return
        entries = [o for o in self._working if o.symbol == sym and o.status is OrderStatus.WORKING and o.role is Role.ENTRY
                   and o.type is not OrderType.MARKET and not o.req.reduce_only]
        if self.fifo_entries and entries:
            entries = entries[:1]
        for o in entries:
            if o.status is not OrderStatus.WORKING:
                continue
            if o.type is OrderType.LIMIT:
                if self._limit_hit(o, bar):
                    self._execute(o, o.limit_price, bar.ts_ns, "limit")
                    self._protect(bar)
            elif o.type is OrderType.STOP:
                hit = self._stop_hit(o, bar)
                if hit is not None:
                    self._execute(o, hit[0], bar.ts_ns, hit[1])
                    self._protect(bar)

    def _update_trailing(self, bar) -> None:
        for o in self._working:
            if o.type is OrderType.TRAILING_STOP and o.symbol == bar.symbol and o.status is OrderStatus.WORKING:
                ext = o.extra["ext"]
                o.extra["ext"] = max(ext, bar.high) if o.side < 0 else min(ext, bar.low)

    # ------------------------------------------------------------------ execution and accounting
    def _execute(self, o: Order, price: float, ts: int, reason: str) -> None:
        qty = o.remaining
        o.filled_qty = o.qty
        o.avg_fill_price = price
        o.status = OrderStatus.FILLED
        self._working = [w for w in self._working if w is not o]
        fill = Fill(o.client_id, ts, price, qty, o.side, o.symbol, o.role, reason)
        self.fills.append(fill)
        self._emit(EventKind.FILL, o, price=price, qty=qty, ts_ns=ts, fill=fill, reason=reason)
        was = self._pos.get(o.symbol)
        self._book(o.symbol, o.side, qty, price, ts)
        now = self._pos.get(o.symbol)
        if o.role is Role.ENTRY:
            if self.account_one_position:
                for w in list(self._working):
                    if w.role is Role.ENTRY and w.status in WORKING_STATES and not w.req.reduce_only and w is not o:
                        self._cancel(w, "oco_one_position")
            if o.req.bracket is not None:
                self._make_legs(o, price)
        elif o.role in (Role.STOP_LEG, Role.TARGET_LEG):
            if o.oco_group:
                for w in list(self._working):
                    if w.oco_group == o.oco_group and w is not o:
                        self._cancel(w, "oco_sibling_filled")
        if o.req.oca_group:                                      # v2 OCA: a fill cancels the other members of the group
            for w in list(self._working):
                if w is not o and w.req.oca_group == o.req.oca_group and w.status in WORKING_STATES:
                    self._cancel(w, "oca_sibling_filled")
        if (now is None or now.qty == 0) and was is not None and was.qty != 0:      # position went flat: nothing may keep protecting it
            for w in list(self._working):
                if w.symbol == o.symbol and w.role in (Role.STOP_LEG, Role.TARGET_LEG, Role.EXIT) and w.type is not OrderType.MARKET:
                    self._cancel(w, "position_flat")

    def _make_legs(self, entry: Order, fill_px: float) -> None:
        b: Bracket = entry.req.bracket
        tick = self._tick(entry.symbol)
        grp = f"oco:{entry.client_id}"
        sd = -entry.side
        legs = []
        if b.has_stop:
            sp = b.stop_price if b.stop_price is not None else fill_px - entry.side * b.stop_ticks * tick
            legs.append((Role.STOP_LEG, OrderType.STOP, dict(stop_price=sp), ":stop"))
        if b.has_target:
            tp = b.target_price if b.target_price is not None else fill_px + entry.side * b.target_ticks * tick
            legs.append((Role.TARGET_LEG, OrderType.LIMIT, dict(limit_price=tp), ":target"))
        for role, typ, kw, suffix in legs:
            self._seq += 1
            self._bseq += 1
            req = OrderRequest(entry.symbol, sd, entry.qty, typ, reduce_only=True, client_id=entry.client_id + suffix, tag="bracket", **kw)
            leg = Order(req, f"SIM{self._bseq}", OrderStatus.WORKING, role, oco_group=grp, parent_id=entry.client_id, seq=self._seq,
                        submit_ts_ns=self.now_ts, limit_price=req.limit_price, stop_price=req.stop_price, qty=entry.qty)
            self._orders[req.client_id] = leg
            self._working.append(leg)
            self._emit(EventKind.ACK, leg, reason="bracket_leg")

    def _book(self, symbol: str, side: int, qty: int, price: float, ts: int) -> None:
        p = self._pos.get(symbol)
        cur = p.qty if p is not None else 0
        pv = self._pv(symbol)
        remaining = qty
        if cur != 0 and (cur > 0) != (side > 0):                 # reduces (and maybe reverses)
            close_q = min(abs(cur), remaining)
            pnl = (1 if cur > 0 else -1) * close_q * pv * (price - p.avg_price) - self._cost_usd(symbol, price, close_q)
            self.balance += pnl
            self.realized_today += pnl
            remaining -= close_q
            newq = cur + side * close_q
            if newq == 0:
                self.n_trades += 1
                self._pos.pop(symbol, None)
                p = None
            else:
                self._pos[symbol] = Position(symbol, newq, p.avg_price, p.open_ts_ns)
                p = self._pos[symbol]
        if remaining > 0:
            if p is None:
                self._pos[symbol] = Position(symbol, side * remaining, price, ts)
            else:
                tot = abs(p.qty) + remaining
                avg = (p.avg_price * abs(p.qty) + price * remaining) / tot
                self._pos[symbol] = Position(symbol, side * tot, avg, p.open_ts_ns)
