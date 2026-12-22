"""``SwingBroker``: the broker-agnostic interface of the swing runner (plan 3.1).

It EXTENDS the L0 ``Broker`` Protocol (``tradingharness.orders``: idempotent ``submit`` on ``client_id``, ``cancel``, ``modify``,
``cancel_all``, ``flatten``, ``positions``, ``open_orders``, ``account_state``, ``events``, ``get_order``) with what a bot that is
restarted with positions open needs: connection lifecycle and health, contract resolution, the broker's own view of positions and
open (possibly GTC) orders, margin figures, what-if margin, daily history and protective-stop / OCA helpers.

Contract (checked by ``tests/swing/conformance.py``; every adapter must pass it):

* ``submit`` is idempotent on ``client_id``; a blank id is refused; ``cancel`` of an unknown or finished id returns False.
* While disconnected every call raises ``BrokerDisconnected``; ``reconnect`` (``connect``) resyncs and emits RECONNECT.
* ``server_positions`` / ``server_open_orders`` are the source of truth at the broker (GTC orders from earlier days included).
* ``place_protective_stop(symbol, qty, stop, tif)`` places a reduce-only GTC stop-market on the side opposite the position, for at
  most the position size; it refuses (raises ``OrderError``) when there is no position or ``qty`` exceeds it.
* ``link_oca(ids, group)`` puts working orders in one OCA group (>= 2 working, same symbol): a fill of one cancels the others.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from tradingharness.orders import Broker, Order, OrderRequest, TIF
from tradingharness.types import BrokerHealth, BrokerPosition, ContractSpec, DailyBar, MarginImpact, MarginSnapshot

__all__ = ["SwingBroker"]


@runtime_checkable
class SwingBroker(Broker, Protocol):
    def connect(self) -> None: ...
    def disconnect(self) -> None: ...
    def health(self) -> BrokerHealth: ...
    def resolve_contract(self, root: str, now_ns: int) -> ContractSpec: ...
    def server_positions(self) -> dict[str, BrokerPosition]: ...
    def server_open_orders(self) -> list[Order]: ...
    def margin_snapshot(self) -> MarginSnapshot: ...
    def what_if_margin(self, req: OrderRequest) -> MarginImpact: ...
    def historical_daily(self, spec: ContractSpec, n: int) -> list[DailyBar]: ...
    def place_protective_stop(self, symbol: str, qty: int, stop: float, tif: TIF = TIF.GTC) -> Order: ...
    def link_oca(self, ids: list[str], group: str) -> None: ...
