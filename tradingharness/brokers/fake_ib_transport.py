"""``FakeIbTransport``: an in-process stand-in for the IB Gateway API, behind the ``IbTransport`` Protocol (``ib_types``). NO socket, no library,
no randomness, no machine clock: it is a thin IB-flavoured shell (integer order ids, ``orderRef`` echo, ``PreSubmitted``/``Submitted``/``Filled``
statuses, error codes, callbacks, a gateway that restarts or waits for 2FA) around the deterministic ``FakeSwingBroker`` venue, which does the
fills. The IB behaviours it models are written from general knowledge and are UNVERIFIED against the real gateway:

* NO de-duplication on ``orderRef`` (re-sending an order id MODIFIES the order); no reduce-only flag (a stale stop can open a position);
* stops are reported ``PreSubmitted`` (held at IB); a GTC order and the positions survive a gateway restart, DAY orders are cancelled;
* callbacks are only delivered while the socket is up and connectivity (1100) is not lost; state keeps changing meanwhile and is recoverable
  through ``reqAllOpenOrders`` / ``reqCompletedOrders`` / ``reqExecutions`` / ``positions``;
* the contract month is NOT modelled in fills (the venue nets per root); a roll is a T11/T20 scenario.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import replace
from typing import Optional

from tradingharness.instruments import get_instrument
from tradingharness.orders import Bracket, EventKind, OrderError, OrderRequest, OrderType
from tradingharness.clock import NS_PER_S, ManualClock
from tradingharness.fake_broker import FakeBrokerConfig, FakeSwingBroker, _next_quarterly_expiry
from tradingharness.types import ContractSpec, DailyBar
from tradingharness.brokers.ib_types import IB_UNSET, IbAccountValue, IbBar, IbConnectionError, IbContract, IbContractDetails, IbFill, IbHandlers, IbOrder, IbOrderState, IbOrderStatus, IbPosition, IbTrade

__all__ = ["FakeIbTransport"]

_OPEN = ("PendingSubmit", "PreSubmitted", "Submitted", "PendingCancel")
_FINAL = ("Filled", "Cancelled", "ApiCancelled", "Inactive")
_CODE = {3: "H", 6: "M", 9: "U", 12: "Z"}


def _root_number(root: str) -> int:
    n = 0
    for ch in root:
        n = (n * 31 + ord(ch)) % 9000
    return n


class FakeIbTransport:
    def __init__(self, bars: Optional[dict] = None, *, account_id: str = "DU0000001", start_balance: float = 50_000.0, clock: Optional[ManualClock] = None,
                 cfg: Optional[FakeBrokerConfig] = None) -> None:
        self.clock = clock or ManualClock(0)
        self.venue = FakeSwingBroker(bars or {}, cfg or FakeBrokerConfig(start_balance=start_balance), self.clock)
        self.accounts = [account_id]
        self.handlers = IbHandlers()
        self.gateway = "up"                                   # up | restarting | 2fa_wait | down
        self.socket_up = False
        self.conn_lost = False                                # IB "connectivity lost" (1100): socket stays up, no callbacks
        self.trades: dict = {}
        self.executions: list = []
        self.calls: list = []                                 # (method, detail) log, for scenario assertions
        self._next_oid = 1
        self._n_exec = 0
        self._held: list = []
        self._cid_trade: dict = {}                            # venue client id -> IbTrade
        self._trade_cid: dict = {}                            # orderId -> venue client id
        self._conid: dict = {}                                # conId -> (root, IbContract)
        self._pos_contract: dict = {}
        self._vanished: set = set()
        self._dup_cb = 0
        self._reject_next: Optional[tuple] = None
        self._hist_fail: Optional[int] = None
        self._whatif_unset = False
        self.connect_attempts = 0
        self.connects_ok = 0

    # ------------------------------------------------------------------ market driver (the test harness calls these)
    def push_bar(self, root: str, bar: DailyBar) -> None:
        self.venue.push_bar(root, bar)
        self._pump()

    def advance_to(self, ts_ns: int) -> None:
        self.venue.advance_to(ts_ns, deliver=False)
        self._pump()

    # ------------------------------------------------------------------ fault / scenario controls
    def drop_socket(self) -> None:
        was = self.socket_up
        self.socket_up = False
        if was:
            self.handlers.on_disconnected()

    def connectivity_lost(self) -> None:
        self.conn_lost = True
        if self.socket_up:
            self.handlers.on_error(-1, 1100, "Connectivity between IB and TWS has been lost.")

    def connectivity_restored(self, data_lost: bool = False) -> None:
        self.conn_lost = False
        if self.socket_up:
            self.handlers.on_error(-1, 1101 if data_lost else 1102, "Connectivity between IB and TWS has been restored - data " + ("lost." if data_lost else "maintained."))

    def restart_gateway(self) -> None:
        """The daily gateway restart: the socket drops, DAY orders are cancelled, GTC orders and positions persist, new connects fail until ``finish_restart``."""
        self.gateway = "restarting"
        self.drop_socket()
        self.venue.restart_broker_side()
        self._pump()

    def finish_restart(self) -> None:
        self.gateway = "up"

    def wait_for_2fa(self) -> None:
        self.gateway = "2fa_wait"
        self.drop_socket()

    def set_gateway(self, state: str) -> None:
        assert state in ("up", "restarting", "2fa_wait", "down")
        self.gateway = state

    def reject_next_order(self, code: int = 201, msg: str = "Order rejected - reason: test") -> None:
        self._reject_next = (code, msg)

    def fail_next_historical(self, code: int = 162) -> None:
        self._hist_fail = code

    def whatif_unavailable(self, on: bool = True) -> None:
        self._whatif_unset = on

    def duplicate_next_callbacks(self, n: int = 1) -> None:
        self._dup_cb = n

    def drop_order(self, orderId: int) -> None:
        """A working order silently vanishes at the broker (no callback, not listed as open or completed)."""
        cid = self._trade_cid[orderId]
        self.venue.drop_order(cid)
        self.trades[orderId].orderStatus.status = "Cancelled"
        self._vanished.add(orderId)

    def set_margin(self, init: float, maint: float) -> None:
        self.venue.set_margin(init, maint)

    def inject_gap(self, root: str, pct: float) -> None:
        self.venue.inject_gap(root, pct)

    # ------------------------------------------------------------------ IbTransport: session
    def set_handlers(self, handlers: IbHandlers) -> None:
        self.handlers = handlers

    def connect(self, host: str, port: int, clientId: int, timeout: float) -> None:
        self.connect_attempts += 1
        self.calls.append(("connect", f"{host}:{port}/{clientId}"))
        if self.gateway != "up":
            raise IbConnectionError(f"gateway {self.gateway}: connection failed")
        self.socket_up = True
        self.connects_ok += 1

    def disconnect(self) -> None:
        self.calls.append(("disconnect", ""))
        was = self.socket_up
        self.socket_up = False
        if was:
            self.handlers.on_disconnected()

    def isConnected(self) -> bool:
        return self.socket_up

    def _need(self, what: str = "") -> None:
        if not self.socket_up:
            raise IbConnectionError("not connected" + (f" ({what})" if what else ""))

    def managedAccounts(self) -> list:
        self._need("managedAccounts")
        return list(self.accounts)

    def reqCurrentTime_ns(self) -> int:
        self._need("reqCurrentTime")
        return self.clock.now_ns()

    def nextValidId(self) -> int:
        self._need("nextValidId")
        return self._next_oid

    # ------------------------------------------------------------------ IbTransport: contracts
    def _contract(self, root: str, expiry: _dt.date) -> IbContract:
        ins = get_instrument(root)
        conid = 10_000_000 + _root_number(root) * 1000 + (expiry.year - 2020) * 4 + (expiry.month // 3 - 1)
        c = IbContract(conid, root, "FUT", "CME", "USD", f"{root}{_CODE[expiry.month]}{expiry.year % 10}", expiry.strftime("%Y%m%d"), f"{ins.point_value:g}")
        self._conid[conid] = (root, c)
        return c

    def reqContractDetails(self, contract: IbContract) -> list:
        self._need("reqContractDetails")
        self.calls.append(("reqContractDetails", contract.symbol))
        try:
            ins = get_instrument(contract.symbol)
        except Exception:
            self.handlers.on_error(-1, 200, f"No security definition has been found for the request ({contract.symbol})")
            return []
        today = _dt.datetime.fromtimestamp(self.clock.now_ns() / NS_PER_S, tz=_dt.timezone.utc).date()
        out, d = [], today
        for _ in range(3):
            e = _next_quarterly_expiry(d)
            out.append(IbContractDetails(self._contract(contract.symbol, e), ins.tick_points))
            d = e + _dt.timedelta(days=1)
        return out

    def _root_of(self, contract: IbContract) -> Optional[str]:
        hit = self._conid.get(contract.conId)
        return None if hit is None else hit[0]

    # ------------------------------------------------------------------ IbTransport: orders
    def placeOrder(self, contract: IbContract, order: IbOrder) -> IbTrade:
        self._need("placeOrder")
        if order.orderId == 0:
            order.orderId = self._next_oid
        oid = order.orderId
        self._next_oid = max(self._next_oid, oid + 1)
        self.calls.append(("placeOrder", f"{oid}:{order.orderType}:{order.orderRef}"))
        existing = self.trades.get(oid)
        if existing is not None:
            return self._modify(existing, order)
        trade = IbTrade(contract, order, IbOrderStatus("PendingSubmit", 0.0, order.totalQuantity, 0.0))
        self.trades[oid] = trade
        root = self._root_of(contract)
        if self._reject_next is not None:
            code, msg = self._reject_next
            self._reject_next = None
            return self._inactive(trade, code, msg)
        if root is None:
            return self._inactive(trade, 200, "No security definition has been found for the request")
        self._pos_contract.setdefault(root, contract)
        if not order.transmit:
            self._held.append(trade)
            return trade
        chain, self._held = self._held + [trade], []
        try:
            if len(chain) > 1:
                self._submit_bracket(chain, root)
            else:
                self._submit_single(trade, root)
        except OrderError as e:
            for t in chain:
                self._inactive(t, 201, f"Order rejected - {e}")
        self._pump()
        return trade

    def _inactive(self, trade: IbTrade, code: int, msg: str) -> IbTrade:
        self.handlers_error(trade.order.orderId, code, msg)
        self._status(trade, "Inactive")
        return trade

    def handlers_error(self, req_id: int, code: int, msg: str) -> None:
        if self.socket_up and not self.conn_lost:
            self.handlers.on_error(req_id, code, msg)

    def _status(self, trade: IbTrade, status: str) -> None:
        if trade.orderStatus.status == status:
            return
        trade.orderStatus.status = status
        if self.socket_up and not self.conn_lost:
            self.handlers.on_order_status(trade)

    def _request(self, trade: IbTrade, root: str, cid: str, bracket: Optional[Bracket] = None) -> OrderRequest:
        o = trade.order
        tick = get_instrument(root).tick_points
        kw: dict = {}
        if o.orderType == "MKT":
            typ = OrderType.MARKET
        elif o.orderType == "LMT":
            typ, kw = OrderType.LIMIT, {"limit_price": o.lmtPrice}
        elif o.orderType == "STP":
            typ, kw = OrderType.STOP, {"stop_price": o.auxPrice}
        elif o.orderType == "STP LMT":
            typ, kw = OrderType.STOP_LIMIT, {"stop_price": o.auxPrice, "limit_price": o.lmtPrice}
        elif o.orderType == "TRAIL":
            typ, kw = OrderType.TRAILING_STOP, {"trail_ticks": o.auxPrice / tick}
        else:
            raise OrderError(f"unsupported order type {o.orderType!r}")
        return OrderRequest(root, 1 if o.action == "BUY" else -1, int(o.totalQuantity), typ, client_id=cid, tif=o.tif.lower(), oca_group=o.ocaGroup,
                            contract_id=str(trade.contract.conId), bracket=bracket, **kw)

    def _cid_for(self, trade: IbTrade) -> str:
        base = trade.order.orderRef or f"ib-{trade.order.orderId}"
        return base if base not in self._cid_trade else f"{base}#{trade.order.orderId}"

    def _submit_single(self, trade: IbTrade, root: str) -> None:
        cid = self._cid_for(trade)
        req = self._request(trade, root, cid)
        self._cid_trade[cid] = trade
        self._trade_cid[trade.order.orderId] = cid
        self.venue.submit(req)

    def _submit_bracket(self, chain: list, root: str) -> None:
        parent = next(t for t in chain if t.order.parentId == 0)
        kids = [t for t in chain if t.order.parentId == parent.order.orderId]
        stop = next((k for k in kids if k.order.orderType == "STP"), None)
        tgt = next((k for k in kids if k.order.orderType == "LMT"), None)
        if len(kids) != len(chain) - 1 or not (stop or tgt):
            raise OrderError("unsupported bracket shape")
        cid = self._cid_for(parent)
        req = self._request(parent, root, cid, Bracket(stop_price=stop.order.auxPrice if stop else None, target_price=tgt.order.lmtPrice if tgt else None))
        self._cid_trade[cid] = parent
        self._trade_cid[parent.order.orderId] = cid
        for k, suffix in ((stop, ":stop"), (tgt, ":target")):
            if k is not None:
                self._cid_trade[cid + suffix] = k
                self._trade_cid[k.order.orderId] = cid + suffix
                self._status(k, "PreSubmitted")                     # held at IB until the parent fills
        self.venue.submit(req)

    def _modify(self, trade: IbTrade, new: IbOrder) -> IbTrade:
        oid = trade.order.orderId
        if trade.orderStatus.status not in _OPEN:
            self.handlers_error(oid, 10148, f"OrderId {oid} that needs to be cancelled/modified can not be, state: {trade.orderStatus.status}")
            return trade
        cid = self._trade_cid[oid]
        o = trade.order
        kw: dict = {}
        if int(new.totalQuantity) != int(o.totalQuantity):
            kw["qty"] = int(new.totalQuantity)
        if o.orderType == "LMT" and new.lmtPrice != o.lmtPrice:
            kw["limit_price"] = new.lmtPrice
        if o.orderType == "STP" and new.auxPrice != o.auxPrice:
            kw["stop_price"] = new.auxPrice
        if kw and not self.venue.modify(cid, **kw):
            self.handlers_error(oid, 201, "Order rejected - modification not accepted")
            return trade
        o.totalQuantity, o.lmtPrice, o.auxPrice, o.tif, o.ocaGroup, o.ocaType = new.totalQuantity, new.lmtPrice, new.auxPrice, new.tif, new.ocaGroup, new.ocaType
        vo = self.venue.inner.get_order(cid)
        if vo is not None and new.ocaGroup:
            vo.req = replace(vo.req, oca_group=new.ocaGroup)
            vo.oco_group = new.ocaGroup
        trade.orderStatus.remaining = o.totalQuantity - trade.orderStatus.filled
        self._pump()
        return trade

    def cancelOrder(self, orderId: int) -> None:
        self._need("cancelOrder")
        self.calls.append(("cancelOrder", str(orderId)))
        t = self.trades.get(orderId)
        if t is None:
            self.handlers_error(orderId, 10147, f"OrderId {orderId} that needs to be cancelled is not found.")
            return
        if t.orderStatus.status in _FINAL:
            self.handlers_error(orderId, 10148, f"OrderId {orderId} that needs to be cancelled can not be cancelled, state: {t.orderStatus.status}.")
            return
        if t in self._held:
            self._held.remove(t)
            self._status(t, "Cancelled")
            return
        self.venue.cancel(self._trade_cid[orderId], "cancel")
        self._pump()

    def reqAllOpenOrders(self) -> list:
        self._need("reqAllOpenOrders")
        return [t for oid, t in sorted(self.trades.items()) if t.orderStatus.status in _OPEN and oid not in self._vanished and t not in self._held]

    def reqCompletedOrders(self) -> list:
        self._need("reqCompletedOrders")
        return [t for oid, t in sorted(self.trades.items()) if t.orderStatus.status in ("Filled", "Cancelled", "ApiCancelled") and oid not in self._vanished]

    def reqExecutions(self) -> list:
        self._need("reqExecutions")
        return list(self.executions)

    def whatIfOrder(self, contract: IbContract, order: IbOrder) -> IbOrderState:
        self._need("whatIfOrder")
        if self._whatif_unset:
            return IbOrderState(IB_UNSET, IB_UNSET, IB_UNSET, "")
        init, maint = self.venue.margin["init"], self.venue.margin["maint"]
        q = int(order.totalQuantity)
        snap = self.venue.margin_snapshot()
        return IbOrderState(f"{q * init:.2f}", f"{q * maint:.2f}", f"{snap.net_liquidation:.2f}", "")

    # ------------------------------------------------------------------ IbTransport: account, positions, history
    def positions(self) -> list:
        self._need("positions")
        out = []
        for root, p in sorted(self.venue.inner.positions().items()):
            if p.qty == 0:
                continue
            c = self._pos_contract.get(root) or self._contract(root, _next_quarterly_expiry(_dt.date(2024, 1, 1)))
            out.append(IbPosition(self.accounts[0], c, float(p.qty), p.avg_price * get_instrument(root).point_value))
        return out

    def accountValues(self, account: str) -> list:
        self._need("accountValues")
        st = self.venue.inner.account_state()
        ms = self.venue.margin_snapshot()
        acct = self.accounts[0]
        rows = {"NetLiquidation": st.equity, "UnrealizedPnL": st.open_pnl, "RealizedPnL": st.realized_today, "InitMarginReq": ms.init_margin,
                "MaintMarginReq": ms.maint_margin, "ExcessLiquidity": ms.excess_liquidity, "TotalCashValue": st.balance}
        return [IbAccountValue(k, f"{v:.6f}", "USD", acct) for k, v in rows.items()]

    def reqHistoricalData(self, contract: IbContract, endDateTime: str, durationStr: str, barSizeSetting: str, whatToShow: str, useRTH: bool) -> list:
        self._need("reqHistoricalData")
        self.calls.append(("reqHistoricalData", durationStr))
        if self._hist_fail is not None:
            code, self._hist_fail = self._hist_fail, None
            self.handlers.on_error(-1, code, "Historical Market Data Service error message")
            return []
        root = self._root_of(contract)
        if root is None:
            self.handlers.on_error(-1, 200, "No security definition has been found for the request")
            return []
        n = int(durationStr.split()[0])
        spec = ContractSpec(root, contract.localSymbol or root, str(contract.conId), _dt.date(2099, 1, 1), 1.0, 0.25)
        return [IbBar(b.day.strftime("%Y%m%d"), b.open, b.high, b.low, b.close, float(b.volume), 1) for b in self.venue.historical_daily(spec, n)]

    # ------------------------------------------------------------------ venue events -> IB callbacks
    def _pump(self) -> None:
        for ev in self.venue.events():
            t = self._cid_trade.get(ev.client_id)
            if t is None:
                continue
            k = ev.kind
            vo = self.venue.inner.get_order(ev.client_id)
            if k is EventKind.ACK:
                if t.orderStatus.status == "PendingSubmit" or ev.reason == "bracket_leg":
                    self._status(t, "PreSubmitted" if t.order.orderType in ("STP", "STP LMT") else "Submitted")
            elif k in (EventKind.FILL, EventKind.PARTIAL_FILL) and ev.fill is not None:
                f = ev.fill
                t.orderStatus.filled = float(vo.filled_qty)
                t.orderStatus.remaining = float(vo.qty - vo.filled_qty)
                t.orderStatus.avgFillPrice = float(vo.avg_fill_price)
                self._n_exec += 1
                fill = IbFill(f"E{self._n_exec:07d}", t.order.orderId, t.order.orderRef, t.contract.conId, t.contract.symbol, int(f.ts_ns),
                              "BOT" if f.side > 0 else "SLD", float(f.qty), float(f.price), float(vo.filled_qty))
                t.fills.append(fill)
                self.executions.append(fill)
                if self.socket_up and not self.conn_lost:
                    for _ in range(1 + (1 if self._dup_cb > 0 else 0)):
                        self.handlers.on_exec(t, fill)
                    self._dup_cb = max(0, self._dup_cb - 1)
                self._status(t, "Filled" if t.orderStatus.remaining == 0 else "Submitted")
            elif k in (EventKind.CANCEL, EventKind.EXPIRED):
                self._status(t, "Cancelled")
                self.handlers_error(t.order.orderId, 202, "Order Canceled - reason:" + (ev.reason or "cancel"))
            elif k is EventKind.REJECT:
                self.handlers_error(t.order.orderId, 201, "Order rejected - reason:" + (ev.reason or ""))
                self._status(t, "Inactive")
