"""Protective stop manager (plan 3.5, task T13).

When the PC is off the only protection is an order resting at the broker, so every position must have exactly one working server-side
GTC stop-market on the closing side with qty == position qty at the intended price (``Intent.stop`` in the ledger, the single source of intent).

Rules enforced here:

* a stop is NEVER cancelled before its replacement is accepted; during a replace the old and new stops share an OCA group, so a fill of one
  cancels the other and a stale stop can never open an opposite position;
* stop quantity always equals the position quantity (partial entry fills resize, oversize stops are replaced, extra stops are cancelled);
* a stop whose price is already through the market (long: stop >= last, short: stop <= last) is refused and the position is flattened instead;
* a position that cannot be protected is timed (``max_unprotected_seconds``, persisted in the ledger so a restart does not reset it) and then
  handled by ``on_naked`` = RESTORE (keep trying) | FLATTEN | HALT (sets ``halted`` for the runner);
* while the broker is unreachable nothing is placed (``blocked_disconnected``); the first call after reconnect restores whatever is missing;
* stop orders without a position and stops on the wrong side are cancelled.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable, Optional

from tradingharness.orders import TIF, WORKING_STATES, BrokerDisconnected, Fill, OrderError, OrderStatus, OrderType
from tradingharness.ledger import IntentLedger, working_stops

__all__ = ["StopPolicy", "StopAction", "StopManager", "STOP_REASONS"]

STOP_REASONS = ("stop", "gap_stop", "trailing_stop")
_NAKED_KEY = "naked_since"


@dataclass(frozen=True)
class StopPolicy:
    max_unprotected_seconds: float = 300.0
    on_naked: str = "RESTORE"               # RESTORE | FLATTEN | HALT
    allow_loosen: bool = False              # move_stop may only tighten unless this is True
    tif: TIF = TIF.GTC

    def __post_init__(self) -> None:
        if self.on_naked not in ("RESTORE", "FLATTEN", "HALT"):
            raise ValueError("on_naked must be RESTORE, FLATTEN or HALT")
        if not self.max_unprotected_seconds >= 0:
            raise ValueError("max_unprotected_seconds must be >= 0")


@dataclass(frozen=True)
class StopAction:
    symbol: str
    action: str       # ok placed replaced resized cancelled_orphan cancelled_wrong_side flattened_through_market blocked_disconnected place_failed
                      # place_rejected flatten_pending no_stop_price naked_flatten naked_halt naked_pending moved refused_loosen stop_filled
    detail: str = ""
    price: Optional[float] = None
    qty: int = 0


def _sgn(x: float) -> int:
    return (x > 0) - (x < 0)


class StopManager:
    def __init__(self, broker, ledger: IntentLedger, policy: Optional[StopPolicy], clock, audit=None, notify: Optional[Callable] = None) -> None:
        self.broker, self.ledger, self.policy, self.clock = broker, ledger, policy or StopPolicy(), clock
        self.audit, self.notify = audit, notify
        self.halted = False
        self.halt_reason = ""
        self._oca_n = 0

    # ------------------------------------------------------------------ helpers
    def _act(self, symbol: str, action: str, detail: str = "", price=None, qty: int = 0) -> StopAction:
        a = StopAction(symbol, action, detail, price, qty)
        if self.audit is not None:
            self.audit.write("stop", symbol=symbol, action=action, detail=detail, price=price, qty=qty)
        if self.notify is not None and action not in ("ok", "placed", "replaced", "resized", "moved", "stop_filled"):
            self.notify(a)
        return a

    def _naked_map(self) -> dict:
        return dict(self.ledger.get_meta(_NAKED_KEY, {}))

    def _set_naked(self, sym: str, since: Optional[int]) -> None:
        m = self._naked_map()
        if since is None:
            if sym not in m:
                return
            del m[sym]
        else:
            m[sym] = since
        self.ledger.set_meta(_NAKED_KEY, m)

    def _unprotected(self, sym: str, why: str) -> StopAction:
        """The position could not be protected on this pass: start (or read) its timer and apply ``on_naked`` when it expires."""
        now = int(self.clock.now_ns())
        m = self._naked_map()
        since = m.get(sym)
        if since is None:
            self._set_naked(sym, now)
            since = now
        waited = (now - since) / 1e9
        if waited >= self.policy.max_unprotected_seconds and self.policy.on_naked != "RESTORE":
            if self.policy.on_naked == "FLATTEN":
                try:
                    self.broker.flatten(sym)
                except BrokerDisconnected:
                    return self._act(sym, "naked_pending", f"{why}; flatten blocked by disconnect, unprotected {waited:.0f}s")
                self._set_naked(sym, None)
                return self._act(sym, "naked_flatten", f"{why}; unprotected {waited:.0f}s")
            self.halted, self.halt_reason = True, f"{sym} unprotected {waited:.0f}s: {why}"
            return self._act(sym, "naked_halt", f"{why}; unprotected {waited:.0f}s")
        return self._act(sym, "naked_pending", f"{why}; unprotected {waited:.0f}s")

    # ------------------------------------------------------------------ core
    def ensure_stops(self, symbols=None) -> list:
        """For every position: one live GTC stop with qty == position qty at the intended price. Returns the actions taken."""
        try:
            pos = self.broker.server_positions()
            orders = list(self.broker.server_open_orders())
            last = dict(self.broker.account_state().last_price or {})
        except BrokerDisconnected:
            out = []
            for sym, it in sorted(self.ledger.get().items()):
                if it.held_qty != 0 and (symbols is None or sym in symbols):
                    out.append(self._unprotected(sym, "broker unreachable"))
            return out or [self._act("*", "blocked_disconnected", "broker unreachable: nothing placed")]
        syms = sorted(set(pos) | {o.symbol for o in orders if o.req.reduce_only})
        if symbols is not None:
            syms = [s for s in syms if s in symbols]
        out = []
        for sym in syms:
            try:
                out.extend(self._ensure_one(sym, pos.get(sym), orders, last.get(sym)))
            except BrokerDisconnected:
                out.append(self._unprotected(sym, "broker dropped mid-operation"))
        return out

    def _ensure_one(self, sym: str, bp, orders, last: Optional[float]) -> list:
        b = 0 if bp is None else bp.qty
        all_stops = working_stops(orders, sym, None)
        if b == 0:
            self._set_naked(sym, None)
            out = []
            for o in all_stops:
                self.broker.cancel(o.client_id)
                out.append(self._act(sym, "cancelled_orphan", o.client_id))
            return out
        out = []
        stops = working_stops(orders, sym, b)
        for o in all_stops:
            if o not in stops:
                self.broker.cancel(o.client_id)                          # a stop on the wrong side would ADD to the position
                out.append(self._act(sym, "cancelled_wrong_side", o.client_id))
        it = self.ledger.intent(sym)
        price = None if it is None else it.stop
        if price is None:
            out.append(self._unprotected(sym, "no intended stop price"))
            return out
        if last is not None and (price >= last if b > 0 else price <= last):
            if any(o.symbol == sym and o.req.reduce_only and o.req.type is OrderType.MARKET and o.status in WORKING_STATES and o.side == -_sgn(b)
                   for o in orders):                                     # a flatten is already on its way: a second one could flip the position
                out.append(self._act(sym, "flatten_pending", f"stop {price} vs last {last}", price, abs(b)))
                return out
            self.broker.flatten(sym)
            if it is not None:
                self.ledger.set(sym, replace(it, target_qty=0))
            self._set_naked(sym, None)
            out.append(self._act(sym, "flattened_through_market", f"stop {price} vs last {last}", price, abs(b)))
            return out
        remaining = [(o.qty - o.filled_qty) for o in stops]
        if len(stops) == 1 and remaining[0] == abs(b) and stops[0].stop_price == price:
            self._set_naked(sym, None)
            out.append(self._act(sym, "ok", "", price, abs(b)))
            return out
        out.append(self._replace(sym, abs(b), price, stops))
        return out

    def _replace(self, sym: str, qty: int, price: float, old: list) -> StopAction:
        try:
            new = self.broker.place_protective_stop(sym, qty, price, self.policy.tif)
        except OrderError as e:
            return self._fail(sym, "place_failed", str(e), bool(old))
        if new.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED, OrderStatus.EXPIRED):
            return self._fail(sym, "place_rejected", new.reject_reason, bool(old))
        if old:
            try:
                self._oca_n += 1
                self.broker.link_oca([new.client_id] + [o.client_id for o in old], f"swing-oca-{sym}-{self._oca_n}")
            except OrderError:
                pass                                                     # reduce-only stops cannot open a position by themselves; keep going
            for o in old:                                                # only now, with the replacement accepted
                self.broker.cancel(o.client_id)
        self._set_naked(sym, None)
        return self._act(sym, "replaced" if old else "placed", new.client_id, price, qty)

    def _fail(self, sym: str, action: str, detail: str, had_old: bool) -> StopAction:
        a = self._act(sym, action, detail)
        return a if had_old else self._unprotected(sym, f"{action}: {detail}")

    # ------------------------------------------------------------------ events
    def on_fill(self, fill: Fill) -> list:
        """Book the fill, then bring the stop in line: entry fill places or resizes, exit fill resizes or cancels, a stop fill clears leftovers."""
        self.ledger.apply_fill(fill)
        out = []
        if fill.reason in STOP_REASONS:
            it = self.ledger.intent(fill.symbol)
            if it is not None:
                if it.held_qty == 0:
                    self.ledger.remove(fill.symbol)
                else:
                    self.ledger.set(fill.symbol, replace(it, target_qty=it.held_qty))
            out.append(self._act(fill.symbol, "stop_filled", f"{fill.reason} at {fill.price}", fill.price, fill.qty))
        out.extend(self.ensure_stops([fill.symbol]))
        return out

    def move_stop(self, symbol: str, new_stop: float, reason: str) -> list:
        """Change the intended stop (tighten only unless ``allow_loosen``). Ledger first (write-ahead), then the broker; a failed replace is retried by ensure_stops."""
        it = self.ledger.intent(symbol)
        if it is None or it.held_qty == 0:
            raise ValueError(f"no position intent for {symbol}")
        side = _sgn(it.held_qty)
        if it.stop is not None and not self.policy.allow_loosen and (new_stop < it.stop if side > 0 else new_stop > it.stop):
            return [self._act(symbol, "refused_loosen", f"{reason}: {new_stop} would loosen {it.stop}", new_stop)]
        self.ledger.set(symbol, replace(it, stop=float(new_stop)))
        out = [self._act(symbol, "moved", reason, new_stop)]
        out.extend(self.ensure_stops([symbol]))
        return out

    def after_roll(self, old: str, new: str) -> list:
        """The old contract is closed: its stops go, the new contract gets its own (the ledger intent for ``new`` must already exist)."""
        out = self.ensure_stops([old])
        out.extend(self.ensure_stops([new]))
        return out

    def naked_positions(self) -> list:
        """Symbols whose broker position has no working stop of exactly the position size on the closing side."""
        pos = self.broker.server_positions()
        orders = list(self.broker.server_open_orders())
        out = []
        for sym, p in sorted(pos.items()):
            st = working_stops(orders, sym, p.qty)
            if sum(o.qty - o.filled_qty for o in st) != abs(p.qty):
                out.append(sym)
        return out
