"""A minimal SwingBroker for tests: ``FakeLiveBroker`` (fault injection, disconnect) plus the swing surface, deterministic, no I/O.
This is NOT the T8 ``FakeSwingBroker`` (multi-day state, gaps, partial-state faults); it is the smallest thing that satisfies the contract so
the conformance suite can be exercised and mutated. Margin figures are TEST PLACEHOLDERS, not any broker's numbers."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace

from tradingharness.instruments import get_instrument
from tradingharness.fake_live_broker import FakeLiveBroker
from tradingharness.orders import BUY, SELL, TIF, EventKind, Order, OrderError, OrderRequest, OrderType, WORKING_STATES
from tradingharness.types import BrokerHealth, BrokerPosition, ContractSpec, DailyBar, MarginImpact, MarginSnapshot

TEST_INIT_PER_LOT = 1200.0
TEST_MAINT_PER_LOT = 1100.0
EXPIRY = dt.date(2027, 3, 19)


class StubSwingBroker(FakeLiveBroker):
    def __init__(self, **kw) -> None:
        kw.setdefault("cost_profile", None)
        kw.setdefault("account_one_position", False)
        super().__init__(**kw)
        self._n_stops = 0
        self.session = 1

    # ---- lifecycle
    def connect(self) -> None:
        if not self.connected:
            self.reconnect()

    def restart(self) -> None:
        """Broker-side restart: positions and resting orders persist, the session changes."""
        self.session += 1
        self.inner._emit(EventKind.RECONNECT, reason="restart")

    def health(self) -> BrokerHealth:
        self._need("health")
        return BrokerHealth(self.connected, self.inner.now_ts, 0.0, "paper")

    # ---- reference data
    def resolve_contract(self, root: str, now_ns: int) -> ContractSpec:
        self._need("resolve_contract")
        ins = get_instrument(root)
        return ContractSpec(root, root + "H7", "CID-" + root, EXPIRY, ins.point_value, ins.tick_points)

    def historical_daily(self, spec: ContractSpec, n: int) -> list:
        self._need("historical_daily")
        return [DailyBar(EXPIRY - dt.timedelta(days=n - i), 100.0, 101.0, 99.0, 100.5, None, 1000, spec.symbol) for i in range(n)]

    # ---- server view
    def server_positions(self) -> dict:
        self._need("server_positions")
        return {s: BrokerPosition(s, "CID-" + s, p.qty, p.avg_price, EXPIRY) for s, p in self.inner.positions().items()}

    def server_open_orders(self) -> list:
        self._need("server_open_orders")
        return list(self.inner.open_orders())

    def margin_snapshot(self) -> MarginSnapshot:
        self._need("margin_snapshot")
        lots = sum(abs(p.qty) for p in self.inner.positions().values())
        nl = self.inner.account_state().equity
        init, maint = lots * TEST_INIT_PER_LOT, lots * TEST_MAINT_PER_LOT
        return MarginSnapshot(self.inner.now_ts, nl, init, maint, nl - maint)

    def what_if_margin(self, req: OrderRequest) -> MarginImpact:
        self._need("what_if_margin")
        snap = self.margin_snapshot()
        d = req.qty * TEST_INIT_PER_LOT
        return MarginImpact(d, req.qty * TEST_MAINT_PER_LOT, snap.excess_liquidity - req.qty * TEST_MAINT_PER_LOT)

    # ---- protection helpers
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
