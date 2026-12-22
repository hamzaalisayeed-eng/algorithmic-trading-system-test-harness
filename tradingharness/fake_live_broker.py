"""``FakeLiveBroker``: a ``Broker`` for tests that can misbehave the way a live broker does (L0 pre-registration section 5).

It wraps an ``OrderSimBroker`` (the market keeps moving through ``on_bar``) and injects faults between the engine and that broker:

* rejects: ``reject_next(n, reason)``, ``reject_client_ids(ids, reason)``;
* delayed acks: ``hold_acks()`` keeps every event back until ``release_events()`` (acks, fills and cancels all arrive late);
* partial fills: ``split_next_fill(first_qty)`` delivers a PARTIAL_FILL now and the remainder as a FILL on ``release_events()``;
* partial failures: ``fail_bracket_leg("stop" | "target")`` makes the next bracket leg be refused after the entry filled;
* disconnects: ``disconnect()``: every call raises ``BrokerDisconnected`` until ``reconnect()``, which emits RECONNECT and POSITION events;
* duplicate events: ``duplicate_next_events(n)`` delivers the next n events twice (same sequence number).

The future prop-firm adapter is tested against this class: the engine has to survive every one of them.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Optional

from tradingharness.orders import AccountState, BrokerDisconnected, BrokerEvent, EventKind, Fill, Order, OrderRequest, OrderStatus, Role
from tradingharness.simbroker import OrderSimBroker

__all__ = ["FakeLiveBroker"]


class FakeLiveBroker:
    def __init__(self, inner: Optional[OrderSimBroker] = None, **kw) -> None:
        self.inner = inner if inner is not None else OrderSimBroker(**kw)
        self.connected = True
        self._reject_n = 0
        self._reject_reason = "rejected_by_test"
        self._reject_ids: dict = {}
        self._hold = False
        self._held: list = []
        self._split: Optional[int] = None
        self._split_rest: list = []
        self._fail_leg: Optional[str] = None
        self._dup = 0
        self.calls: list = []                    # (method, client_id) audit of what the engine asked, including during outages

    # ------------------------------------------------------------------ fault controls
    def reject_next(self, n: int = 1, reason: str = "rejected_by_test") -> None:
        self._reject_n, self._reject_reason = n, reason

    def reject_client_ids(self, ids, reason: str = "rejected_by_test") -> None:
        self._reject_ids.update({i: reason for i in ids})

    def hold_acks(self) -> None:
        self._hold = True

    def release_events(self) -> None:
        self._hold = False
        for ev in self._split_rest:
            self._held.append(ev)
        self._split_rest = []

    def split_next_fill(self, first_qty: int) -> None:
        self._split = int(first_qty)

    def fail_bracket_leg(self, leg: str = "stop") -> None:
        assert leg in ("stop", "target")
        self._fail_leg = leg

    def disconnect(self) -> None:
        self.connected = False
        self.inner._emit(EventKind.DISCONNECT, reason="test")

    def reconnect(self) -> None:
        self.connected = True
        self.inner._emit(EventKind.RECONNECT, reason="test")
        for s, p in self.inner.positions().items():
            self.inner._emit(EventKind.POSITION, symbol=s, qty=p.qty, price=p.avg_price, side=p.side, reason="resync")

    def duplicate_next_events(self, n: int = 1) -> None:
        self._dup = n

    # ------------------------------------------------------------------ plumbing
    def _need(self, method: str, cid: str = "") -> None:
        self.calls.append((method, cid))
        if not self.connected:
            raise BrokerDisconnected(f"{method}: broker disconnected")

    def on_bar(self, bar, entry_ok: bool = True, day: Optional[int] = None) -> None:
        """The market moves even while the connection is down (fills happen; the engine learns about them on reconnect)."""

        self.inner.on_bar(bar, entry_ok, day)
        if self._fail_leg is not None:
            for o in list(self.inner.open_orders()):
                if o.role in (Role.STOP_LEG, Role.TARGET_LEG) and ((o.role is Role.STOP_LEG) == (self._fail_leg == "stop")):
                    self.inner._cancel(o, "leg_refused")
                    o.status = OrderStatus.REJECTED
                    o.reject_reason = "leg_refused"
                    self.inner._emit(EventKind.REJECT, o, reason="leg_refused")
                    self._fail_leg = None
                    break

    # ------------------------------------------------------------------ Broker protocol
    def submit(self, req: OrderRequest) -> Order:
        self._need("submit", req.client_id)
        existing = self.inner.get_order(req.client_id)
        if existing is not None:
            return existing
        reason = self._reject_ids.get(req.client_id)
        if reason is None and self._reject_n > 0:
            self._reject_n -= 1
            reason = self._reject_reason
        if reason is not None:
            self.inner._seq += 1
            self.inner._bseq += 1
            o = Order(req, f"SIM{self.inner._bseq}", OrderStatus.NEW, Role.EXIT if req.reduce_only else Role.ENTRY, qty=req.qty,
                      seq=self.inner._seq)
            self.inner._orders[req.client_id] = o
            return self.inner._reject(o, reason)
        return self.inner.submit(req)

    def cancel(self, client_id: str, reason: str = "cancel") -> bool:
        self._need("cancel", client_id)
        return self.inner.cancel(client_id, reason)

    def modify(self, client_id: str, **kw) -> bool:
        self._need("modify", client_id)
        return self.inner.modify(client_id, **kw)

    def cancel_all(self, symbol: Optional[str] = None) -> int:
        self._need("cancel_all")
        return self.inner.cancel_all(symbol)

    def flatten(self, symbol: Optional[str] = None) -> int:
        self._need("flatten")
        return self.inner.flatten(symbol)

    def positions(self) -> dict:
        self._need("positions")
        return self.inner.positions()

    def open_orders(self) -> list:
        self._need("open_orders")
        return self.inner.open_orders()

    def get_order(self, client_id: str) -> Optional[Order]:
        self._need("get_order", client_id)
        return self.inner.get_order(client_id)

    def account_state(self) -> AccountState:
        self._need("account_state")
        return self.inner.account_state()

    def events(self) -> list:
        self._need("events")
        out = []
        for ev in self.inner.events():
            if (self._split is not None and ev.kind is EventKind.FILL and ev.fill is not None and ev.fill.qty > self._split):
                first, rest = self._split, ev.fill.qty - self._split
                self._split = None
                f1 = replace(ev.fill, qty=first)
                f2 = replace(ev.fill, qty=rest)
                self.inner._evseq += 1
                out_ev = replace(ev, kind=EventKind.PARTIAL_FILL, qty=first, fill=f1)
                rest_ev = replace(ev, kind=EventKind.FILL, qty=rest, fill=f2, seq=self.inner._evseq)
                self._split_rest.append(rest_ev)
                ev = out_ev
            out.append(ev)
        if self._hold:
            self._held.extend(out)
            return []
        out = self._held + out
        self._held = []
        if self._dup > 0:
            k = min(self._dup, len(out))
            out = out[:k] * 1 + out[:k] + out[k:] if k else out
            self._dup = 0
        return out
