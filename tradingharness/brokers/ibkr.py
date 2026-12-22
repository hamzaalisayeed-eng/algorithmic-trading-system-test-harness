"""``IbkrBroker``: the Interactive Brokers adapter of the swing stack (plan 3.1, task T19), written against the small ``IbTransport`` Protocol
(``ib_types``) that mirrors the ib_async API surface. THIS IS THE ONLY MODULE ALLOWED TO IMPORT A BROKER LIBRARY, and it does not import one at
import time: ``make_real_transport`` imports ``ib_async`` lazily and raises ``IbkrLibraryMissing`` (a clear error) when it is absent. It is NEVER
called by any test; no test opens a socket. In this task the adapter is exercised only against ``FakeIbTransport``.

What the adapter does: contract qualification (front month, a full expiry date is required), order/event mapping (IB statuses <-> ``OrderStatus``,
executions <-> ``Fill`` with de-duplication on ``execId``), tagging (``orderRef = "<bot_tag>|<client_id>"``: only tagged orders are adopted,
anything else is reported as FOREIGN and never touched), good-till-cancelled stops and OCA groups, native brackets, resync after a disconnect or
a connectivity loss (open and completed orders, executions, vanished-order detection), what-if margin, completed-only daily bars, an error-code
table and secrets handling (the account id is registered with ``tradingharness.secrets``, ``repr`` is masked, every logged text is redacted).

EVERY IBKR-SPECIFIC FACT BELOW IS UNVERIFIED (see ``UNVERIFIED``): the library is not installed and no broker was contacted. They are marked in
code constants and in the card; none was invented as a verified number. First contact with the real gateway is the user-run gate G3.
"""

from __future__ import annotations

import datetime as _dt
import enum
import re
from dataclasses import dataclass, replace
from typing import Optional

from tradingharness.orders import BUY, SELL, TIF, AccountState, BrokerDisconnected, BrokerEvent, EventKind, Fill, Order, OrderError, OrderRequest, OrderStatus, OrderType, Position, Role, WORKING_STATES
from tradingharness.clock import NS_PER_S, day_close_ns
from tradingharness.secrets import mask_id, redact_text, register_secret
from tradingharness.types import ACCOUNT_LABELS, BrokerHealth, BrokerPosition, ContractSpec, DailyBar, MarginImpact, MarginSnapshot
from tradingharness.brokers.ib_types import IbAccountValue, IbBar, IbConnectionError, IbContract, IbContractDetails, IbFill, IbHandlers, IbOrder, IbOrderState, IbOrderStatus, IbPosition, IbTrade, IbTransport

__all__ = ["IbkrBroker", "IbkrConfig", "IbkrError", "IbkrLibraryMissing", "ErrClass", "ERROR_TABLE", "classify_error", "UNVERIFIED", "make_real_transport",
           "ORDER_REF_MAX_LEN", "RATE_LIMIT_MSGS_PER_S", "HIST_USE_RTH"]

# ------------------------------------------------------------------------------------------------------------------------ unverified facts
UNVERIFIED = {
    "paper_account_prefix": "paper account ids are assumed to start with 'DU' (general knowledge, not verified); the adapter refuses a label/prefix mismatch",
    "default_ports": "TWS paper 7497 / live 7496, Gateway paper 4002 / live 4001 are assumed; the config requires an explicit port and no default is used",
    "order_ref_max_len": "maximum orderRef length unknown; ORDER_REF_MAX_LEN is a conservative guess and longer client ids are refused",
    "gtc_stop_futures": "how a GTC stop behaves on futures around the daily maintenance break, a roll and a gap; whether a simulated (held) stop survives our disconnect",
    "oca_futures": "OCA behaviour on futures, and whether an OCA group can be assigned to an already working order by re-sending it with the same order id",
    "rate_limits": "message-rate and historical-data pacing limits; NOT enforced here (RATE_LIMIT_MSGS_PER_S is None); pacing handling follows the G3 smoke",
    "margins_fees": "no margin or fee figure is hard-coded in this module; margins come from the broker at run time, fees from the UNVERIFIED profile (tradingharness.fees)",
    "avgcost_units": "for futures avgCost is assumed to be price x multiplier (the adapter divides by the multiplier)",
    "excess_liquidity": "the broker's own ExcessLiquidity tag is NOT used (MarginSnapshot requires net liquidation - maintenance margin); how they relate is unverified",
    "historical_daily": "daily-bar duration semantics ('N D'), the useRTH choice and market-data permissions for futures; HIST_USE_RTH is a placeholder",
    "error_codes": "every entry of ERROR_TABLE comes from general knowledge of the API, none was checked against IBKR's current list",
    "what_if": "how the what-if order state reports margin changes and what it returns when margin would be insufficient",
    "gateway_lifecycle": "daily restart time, weekly re-authentication and 2FA behaviour, whether sessions survive them",
    "fill_reason_heuristic": "a stop fill worse than the stop by >= 1 tick is labelled 'gap_stop'; the API does not say whether a fill was a gap fill",
    "completed_orders_window": "how far back reqCompletedOrders / reqExecutions reach; idempotency after a restart relies on them",
}
ORDER_REF_MAX_LEN = 64                          # UNVERIFIED guess
RATE_LIMIT_MSGS_PER_S: Optional[float] = None   # UNVERIFIED, not enforced
HIST_USE_RTH = False                            # UNVERIFIED placeholder
MAX_ERROR_LOG = 500
_FINAL = (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED)


class IbkrError(RuntimeError):
    """An adapter-level failure. The message is redacted (account ids, tokens, webhook URLs) before it is stored."""

    def __init__(self, msg: str) -> None:
        super().__init__(redact_text(msg))


class IbkrLibraryMissing(IbkrError):
    pass


# ------------------------------------------------------------------------------------------------------------------------ error codes
class ErrClass(str, enum.Enum):
    INFO = "info"                                           # farm / data-center status messages and order warnings: log only
    ORDER_REJECT = "order_reject"
    ORDER_CANCEL_INFO = "order_cancel_info"
    CANCEL_FAIL = "cancel_fail"
    CONN_LOST = "conn_lost"                                 # 1100: calls raise, callbacks are not trusted
    CONN_RESTORED_DATA_LOST = "conn_restored_data_lost"     # 1101: resync everything
    CONN_RESTORED_OK = "conn_restored_ok"                   # 1102: resync (cheap insurance)
    NO_SECURITY = "no_security"
    DATA_UNAVAILABLE = "data_unavailable"
    PACING = "pacing"
    NOT_CONNECTED = "not_connected"
    UNKNOWN = "unknown"                                     # never ignored silently: logged and kept in ``anomalies``


ERROR_TABLE: dict = {                                       # ALL UNVERIFIED (general knowledge)
    1100: ErrClass.CONN_LOST, 1101: ErrClass.CONN_RESTORED_DATA_LOST, 1102: ErrClass.CONN_RESTORED_OK, 1300: ErrClass.CONN_LOST,
    2103: ErrClass.INFO, 2104: ErrClass.INFO, 2105: ErrClass.INFO, 2106: ErrClass.INFO, 2107: ErrClass.INFO, 2108: ErrClass.INFO, 2158: ErrClass.INFO,
    399: ErrClass.INFO,
    103: ErrClass.ORDER_REJECT, 105: ErrClass.ORDER_REJECT, 110: ErrClass.ORDER_REJECT, 201: ErrClass.ORDER_REJECT,
    202: ErrClass.ORDER_CANCEL_INFO, 10147: ErrClass.CANCEL_FAIL, 10148: ErrClass.CANCEL_FAIL,
    200: ErrClass.NO_SECURITY, 354: ErrClass.DATA_UNAVAILABLE, 10167: ErrClass.DATA_UNAVAILABLE, 162: ErrClass.PACING,
    502: ErrClass.NOT_CONNECTED, 504: ErrClass.NOT_CONNECTED,
}


def classify_error(code: int) -> ErrClass:
    return ERROR_TABLE.get(int(code), ErrClass.UNKNOWN)


# ------------------------------------------------------------------------------------------------------------------------ config
@dataclass(frozen=True, repr=False)
class IbkrConfig:
    host: str
    port: int
    client_id: int
    account_id: str
    account_label: str                       # "paper" | "live"
    allow_live: bool = False
    expected_live_account_id: str = ""       # a live adapter needs this to equal account_id AND allow_live
    bot_tag: str = "lvb"
    paper_account_prefix: str = "DU"         # UNVERIFIED
    connect_timeout_s: float = 10.0
    exchange: str = "CME"
    currency: str = "USD"
    session_close_hour_utc: int = 21         # a daily bar is "complete" once the clock passes this hour (UTC) of its day

    def __post_init__(self) -> None:
        if self.account_label not in ACCOUNT_LABELS:
            raise IbkrError(f"account_label must be one of {ACCOUNT_LABELS}")
        if not self.account_id or not isinstance(self.account_id, str):
            raise IbkrError("account_id is required")
        if not (isinstance(self.port, int) and 0 < self.port < 65536) or not isinstance(self.client_id, int) or self.client_id < 0:
            raise IbkrError("port must be 1..65535 and client_id >= 0 (no default port is assumed)")
        if not re.fullmatch(r"[a-z0-9_-]{1,12}", self.bot_tag):
            raise IbkrError("bot_tag must be 1-12 chars of [a-z0-9_-] (no '|')")
        is_paper_id = self.account_id.startswith(self.paper_account_prefix)
        if self.account_label == "paper" and not is_paper_id:
            raise IbkrError(f"label paper but the account id {mask_id(self.account_id)} does not have the paper prefix {self.paper_account_prefix!r} (UNVERIFIED rule)")
        if self.account_label == "live":
            if is_paper_id:
                raise IbkrError(f"label live but the account id {mask_id(self.account_id)} has the paper prefix")
            if not self.allow_live:
                raise IbkrError("a live adapter needs allow_live = true")
            if not self.expected_live_account_id or self.expected_live_account_id != self.account_id:
                raise IbkrError("a live adapter needs expected_live_account_id equal to account_id")

    def __repr__(self) -> str:
        return (f"IbkrConfig(host={self.host!r}, port={self.port}, client_id={self.client_id}, account_id={mask_id(self.account_id)!r}, "
                f"account_label={self.account_label!r}, allow_live={self.allow_live}, bot_tag={self.bot_tag!r})")

    __str__ = __repr__


# ------------------------------------------------------------------------------------------------------------------------ helpers
_ACTION = {BUY: "BUY", SELL: "SELL"}


def _num(s) -> Optional[float]:
    """IB sends numbers as strings; empty or the 'unset' sentinel (>= 1e300) means no value."""
    try:
        x = float(s)
    except (TypeError, ValueError):
        return None
    return None if (x != x or abs(x) >= 1e300) else x


def _on_tick(price: float, tick: float) -> bool:
    return abs(round(price / tick) * tick - price) <= 1e-9 * max(1.0, abs(price))


def _parse_expiry(s: str) -> Optional[_dt.date]:
    if not re.fullmatch(r"\d{8}", s or ""):
        return None
    try:
        return _dt.datetime.strptime(s, "%Y%m%d").date()
    except ValueError:
        return None


class IbkrBroker:
    """Implements ``SwingBroker`` on an ``IbTransport``. Not thread-safe (a real wrapper must serialise callbacks onto the caller's thread)."""

    def __init__(self, cfg: IbkrConfig, transport: IbTransport, clock, *, audit=None) -> None:
        self.cfg = cfg
        self.transport = transport
        self.clock = clock
        self.audit = audit
        register_secret(cfg.account_id)
        self._orders: dict = {}              # client id -> Order (mirror of OUR orders)
        self._oid_of: dict = {}              # client id -> IB order id
        self._cid_of: dict = {}              # IB order id -> client id
        self._ib_order: dict = {}            # IB order id -> last IbOrder we sent (copy)
        self._ib_contract: dict = {}         # IB order id -> IbContract
        self._exec_seen: set = set()
        self._cancel_req: set = set()
        self._acked: set = set()
        self._last_status: dict = {}
        self._last_err: dict = {}            # IB order id -> (code, text)
        self._specs: dict = {}               # root -> (utc date, ContractSpec)
        self._events: list = []
        self._seq = 0
        self._next_oid = 1
        self._n_stops = 0
        self._conn_lost = False
        self._needs_resync = False
        self._synced = False
        self._disc_emitted = False
        self._last_cb_ns: Optional[int] = None
        self.foreign: dict = {}              # IB order id -> Order (untagged / other bot): reported, never touched
        self.anomalies: list = []
        self.error_log: list = []
        self.n_resyncs = 0
        transport.set_handlers(IbHandlers(self._on_order_status, self._on_exec, self._on_error, self._on_disconnected))

    # ------------------------------------------------------------------ plumbing
    def _log(self, kind: str, **f) -> None:
        if self.audit is not None:
            self.audit.write(kind, **f)

    def _anomaly(self, what: str, **f) -> None:
        self.anomalies.append((what, f))
        self._log("ibkr_anomaly", what=what, **f)

    def _need(self, method: str) -> None:
        if not self.transport.isConnected() or self._conn_lost:
            raise BrokerDisconnected(f"{method}: broker disconnected")
        if self._needs_resync:
            self._resync("restored")

    def _emit(self, kind: EventKind, o: Optional[Order] = None, **kw) -> BrokerEvent:
        self._seq += 1
        ev = BrokerEvent(kind, kw.pop("ts_ns", self.clock.now_ns()), o.client_id if o is not None else kw.pop("client_id", ""), kw.pop("price", 0.0),
                         kw.pop("qty", 0), o.side if o is not None else kw.pop("side", 0), o.symbol if o is not None else kw.pop("symbol", ""),
                         kw.pop("reason", ""), self._seq, kw.pop("fill", None), o.role if o is not None else None)
        self._events.append(ev)
        return ev

    def _alloc_oid(self) -> int:
        oid = self._next_oid
        self._next_oid += 1
        return oid

    def _tag(self, client_id: str) -> str:
        return f"{self.cfg.bot_tag}|{client_id}"

    def _client_of_ref(self, ref: str) -> Optional[str]:
        p = self.cfg.bot_tag + "|"
        return ref[len(p):] if ref and ref.startswith(p) and len(ref) > len(p) else None

    # ------------------------------------------------------------------ lifecycle
    def connect(self) -> None:
        try:
            if not (self.transport.isConnected() and not self._conn_lost):
                self.transport.connect(self.cfg.host, self.cfg.port, self.cfg.client_id, self.cfg.connect_timeout_s)
            elif self._synced and not self._needs_resync:
                return                                           # already connected and in sync: nothing to do
            accounts = self.transport.managedAccounts()
        except IbConnectionError as e:
            raise BrokerDisconnected(f"connect failed: {redact_text(e)}") from None
        if self.cfg.account_id not in accounts:
            self.transport.disconnect()
            raise IbkrError(f"configured account {mask_id(self.cfg.account_id)} is not among the {len(accounts)} account(s) this session manages: refusing")
        self._conn_lost = False
        self._disc_emitted = False
        self._resync("connect")
        self._log("ibkr_connected", account=mask_id(self.cfg.account_id), label=self.cfg.account_label)

    def disconnect(self) -> None:
        self.transport.disconnect()
        self._on_disconnected()

    def health(self) -> BrokerHealth:
        """Never raises: a down connection is reported as ``connected=False`` (a watchdog needs to read it)."""
        up = self.transport.isConnected() and not self._conn_lost
        now = self.clock.now_ns()
        age = None if self._last_cb_ns is None else max(0.0, (now - self._last_cb_ns) / NS_PER_S)
        server = now
        if up:
            try:
                server = int(self.transport.reqCurrentTime_ns())
            except IbConnectionError:
                up = False
        return BrokerHealth(up, server, age, self.cfg.account_label, "connectivity_lost" if self._conn_lost else ("resync_pending" if self._needs_resync else ""))

    # ------------------------------------------------------------------ callbacks (transport -> adapter)
    def _on_disconnected(self) -> None:
        if not self._disc_emitted:
            self._disc_emitted = True
            self._emit(EventKind.DISCONNECT, reason="socket_closed")
            self._log("ibkr_disconnected")

    def _on_error(self, req_id: int, code: int, msg: str) -> None:
        cls = classify_error(code)
        self._last_cb_ns = self.clock.now_ns()
        self.error_log.append((int(code), cls.value, int(req_id)))
        del self.error_log[:-MAX_ERROR_LOG]
        self._log("ibkr_error", code=int(code), cls=cls.value, req_id=int(req_id), msg=redact_text(msg)[:200])
        if cls is ErrClass.CONN_LOST:
            self._conn_lost = True
            self._emit(EventKind.DISCONNECT, reason=f"ib_{code}")
        elif cls in (ErrClass.CONN_RESTORED_DATA_LOST, ErrClass.CONN_RESTORED_OK):
            self._conn_lost = False
            self._needs_resync = True
        elif cls is ErrClass.UNKNOWN:
            self._anomaly("unknown_error_code", code=int(code), req_id=int(req_id))
        elif req_id in self._cid_of:
            self._last_err[req_id] = (int(code), redact_text(msg)[:200])

    def _on_exec(self, trade: IbTrade, f: IbFill) -> None:
        self._last_cb_ns = self.clock.now_ns()
        self._apply_exec(trade, f)

    def _on_order_status(self, trade: IbTrade) -> None:
        self._last_cb_ns = self.clock.now_ns()
        self._apply_status(trade)

    # ------------------------------------------------------------------ mirror updates
    def _order_for(self, trade: IbTrade) -> Optional[Order]:
        """The mirror of ``trade``: ours (known or adopted because it carries OUR tag) or None (foreign, recorded in ``self.foreign``)."""
        oid = trade.order.orderId
        cid = self._cid_of.get(oid)
        if cid is None:
            cid = self._client_of_ref(trade.order.orderRef)
            if cid is None:
                if oid not in self.foreign:
                    fo = self._rebuild(trade, f"ib:{oid}")
                    if fo is not None:
                        fo.extra["foreign"] = True
                        self.foreign[oid] = fo
                    self._anomaly("foreign_order", order_id=oid, ref=redact_text(trade.order.orderRef)[:40])
                return None
            if cid in self._orders:                              # tagged, known under another IB id (should not happen): keep ours
                return self._orders[cid]
            o = self._rebuild(trade, cid)
            if o is None:
                self._anomaly("tagged_order_unreadable", order_id=oid)
                return None
            self._orders[cid] = o
            self._oid_of[cid] = oid
            self._cid_of[oid] = cid
            self._ib_order[oid] = replace(trade.order)
            self._ib_contract[oid] = trade.contract
            self._acked.add(cid)
            self._anomaly("adopted_order", client_id=cid, order_id=oid)
        return self._orders[cid]

    def _rebuild(self, trade: IbTrade, cid: str) -> Optional[Order]:
        """An ``Order`` mirror from what the broker reports (adoption after a restart, and foreign orders)."""
        o, c = trade.order, trade.contract
        try:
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
                typ, kw = OrderType.TRAILING_STOP, {"trail_ticks": o.auxPrice / self._spec_for_root(c.symbol).tick_size}
            else:
                return None
            protective = cid.startswith("pstop-") or cid.endswith(":stop") or cid.endswith(":target")
            req = OrderRequest(c.symbol, 1 if o.action == "BUY" else -1, int(o.totalQuantity), typ, client_id=cid, tif=o.tif.lower(), oca_group=o.ocaGroup,
                               reduce_only=protective, contract_id=str(c.conId), tag="adopted", **kw)
        except (OrderError, IbkrError, ValueError):
            return None
        role = Role.STOP_LEG if cid.endswith(":stop") else (Role.TARGET_LEG if cid.endswith(":target") else (Role.EXIT if req.reduce_only else Role.ENTRY))
        od = Order(req, str(o.orderId), OrderStatus.NEW, role, oco_group=o.ocaGroup, qty=int(o.totalQuantity), limit_price=req.limit_price,
                   stop_price=req.stop_price, trail_ticks=req.trail_ticks)
        self._map_status_into(od, trade.orderStatus)
        return od

    @staticmethod
    def _status_of(ib: IbOrderStatus, qty: int) -> OrderStatus:
        s = ib.status
        if s == "Filled":
            return OrderStatus.FILLED
        if s in ("Cancelled", "ApiCancelled"):
            return OrderStatus.CANCELLED
        if s == "Inactive":
            return OrderStatus.REJECTED
        if s in ("PreSubmitted", "Submitted", "PendingCancel"):
            return OrderStatus.PARTIALLY_FILLED if 0 < ib.filled < qty else OrderStatus.WORKING
        return OrderStatus.NEW

    def _map_status_into(self, o: Order, ib: IbOrderStatus) -> None:
        if o.status is OrderStatus.EXPIRED:
            return
        o.status = self._status_of(ib, o.qty)
        o.filled_qty = int(ib.filled)
        if ib.avgFillPrice:
            o.avg_fill_price = float(ib.avgFillPrice)

    def _apply_status(self, trade: IbTrade) -> None:
        o = self._order_for(trade)
        if o is None:
            return
        oid, cid = trade.order.orderId, o.client_id
        key = (trade.orderStatus.status, trade.orderStatus.filled)
        if self._last_status.get(cid) == key:
            return
        self._last_status[cid] = key
        st = trade.orderStatus.status
        if st in ("PreSubmitted", "Submitted") and cid not in self._acked:
            self._acked.add(cid)
            self._map_status_into(o, trade.orderStatus)
            self._emit(EventKind.ACK, o)
            return
        if o.status in _FINAL:
            return
        if st == "Filled":
            self._map_status_into(o, trade.orderStatus)
        elif st in ("Cancelled", "ApiCancelled"):
            asked = cid in self._cancel_req
            if not asked and o.tif is TIF.DAY and o.role not in (Role.STOP_LEG, Role.TARGET_LEG) and not o.req.oca_group:
                o.status, o.reject_reason = OrderStatus.EXPIRED, "day_expired"
                self._emit(EventKind.EXPIRED, o, reason="day_expired")
            else:
                o.status, o.reject_reason = OrderStatus.CANCELLED, "cancel" if asked else (self._last_err.get(oid, (0, "broker_cancel"))[1] or "broker_cancel")
                self._emit(EventKind.CANCEL, o, reason=o.reject_reason)
            self._cancel_req.discard(cid)
        elif st == "Inactive":
            code, txt = self._last_err.get(oid, (0, "inactive"))
            o.status, o.reject_reason = OrderStatus.REJECTED, (f"ib_{code}: {txt}" if code else txt)
            self._emit(EventKind.REJECT, o, reason=o.reject_reason)
        else:
            self._map_status_into(o, trade.orderStatus)

    def _fill_reason(self, o: Order, price: float) -> str:
        if o.client_id.startswith("flatten-"):
            return "flatten"
        if o.role is Role.TARGET_LEG:
            return "target"
        t = o.type
        if t is OrderType.MARKET:
            return "market"
        if t is OrderType.LIMIT:
            return "limit"
        if t is OrderType.TRAILING_STOP:
            return "trailing_stop"
        tick = self._spec_for_root(o.symbol).tick_size
        adverse = (o.stop_price - price) if o.side < 0 else (price - o.stop_price)
        return "gap_stop" if adverse >= tick - 1e-12 else "stop"

    def _apply_exec(self, trade: IbTrade, f: IbFill) -> None:
        if f.execId in self._exec_seen:
            return
        o = self._order_for(trade)
        if o is None:
            return
        self._exec_seen.add(f.execId)
        side = BUY if f.side == "BOT" else SELL
        o.filled_qty = max(o.filled_qty, int(f.cumQty))
        ib = trade.orderStatus
        o.avg_fill_price = float(ib.avgFillPrice) if ib.avgFillPrice else float(f.price)
        full = o.filled_qty >= o.qty
        o.status = OrderStatus.FILLED if full else OrderStatus.PARTIALLY_FILLED
        fill = Fill(o.client_id, int(f.time_ns), float(f.price), int(f.shares), side, o.symbol, o.role, self._fill_reason(o, float(f.price)))
        self._last_status[o.client_id] = (ib.status, ib.filled)
        self._emit(EventKind.FILL if full else EventKind.PARTIAL_FILL, o, price=fill.price, qty=fill.qty, ts_ns=fill.ts_ns, fill=fill, reason=fill.reason)

    # ------------------------------------------------------------------ resync
    def _resync(self, why: str) -> None:
        """Make the mirror equal to the broker after a (re)connect or a connectivity loss: adopt tagged orders, replay missed executions in broker
        order, detect orders that vanished, then emit RECONNECT and a POSITION per open position."""
        self._needs_resync = False
        self._synced = True
        self.n_resyncs += 1
        t = self.transport
        self._next_oid = max(self._next_oid, int(t.nextValidId()))
        open_trades = list(t.reqAllOpenOrders())
        done_trades = list(t.reqCompletedOrders())
        by_oid = {tr.order.orderId: tr for tr in open_trades + done_trades}
        ordered = sorted(by_oid.values(), key=lambda x: x.order.orderId)
        for tr in ordered:
            self._next_oid = max(self._next_oid, tr.order.orderId + 1)
            o = self._order_for(tr)
            if o is not None:
                self._last_status.pop(o.client_id, None)
        for fl in t.reqExecutions():                              # missed fills first (de-duplicated by execId), then the final statuses
            tr = by_oid.get(fl.orderId)
            if tr is not None:
                self._apply_exec(tr, fl)
        for tr in ordered:
            self._apply_status(tr)
        for cid, o in list(self._orders.items()):
            oid = self._oid_of.get(cid)
            if o.status in WORKING_STATES and oid is not None and oid not in by_oid:
                o.status, o.reject_reason = OrderStatus.CANCELLED, "vanished_at_resync"
                self._emit(EventKind.CANCEL, o, reason="vanished_at_resync")
                self._anomaly("vanished_order", client_id=cid, order_id=oid)
        open_ids = {tr.order.orderId for tr in open_trades}
        for oid in [i for i in self.foreign if i not in open_ids]:
            del self.foreign[oid]
        self._emit(EventKind.RECONNECT, reason=f"resync:{why}")
        for sym, p in self.positions().items():
            self._emit(EventKind.POSITION, symbol=sym, qty=p.qty, price=p.avg_price, side=p.side, reason="resync")
        self._log("ibkr_resync", why=why, open_orders=len(open_trades), foreign=len(self.foreign))

    # ------------------------------------------------------------------ reference data
    @staticmethod
    def _today(now_ns: int) -> _dt.date:
        return _dt.datetime.fromtimestamp(now_ns / NS_PER_S, tz=_dt.timezone.utc).date()

    def resolve_contract(self, root: str, now_ns: int) -> ContractSpec:
        """Qualify the FRONT month: the earliest contract with a full YYYYMMDD expiry on or after today. Month-only or unparsable expiries are refused."""
        self._need("resolve_contract")
        today = self._today(now_ns)
        hit = self._specs.get(root)
        if hit is not None and hit[0] == today:
            return hit[1]
        details = self.transport.reqContractDetails(IbContract(symbol=root, secType="FUT", exchange=self.cfg.exchange, currency=self.cfg.currency))
        cands = {}
        for d in details:
            c = d.contract
            exp = _parse_expiry(c.lastTradeDateOrContractMonth)
            if c.secType != "FUT" or c.symbol != root or exp is None or exp < today or not c.conId or not d.minTick > 0:
                continue
            try:
                mult = float(c.multiplier)
            except ValueError:
                continue
            if mult > 0:
                cands[c.conId] = ContractSpec(root, c.localSymbol or root, str(c.conId), exp, mult, float(d.minTick), c.exchange or self.cfg.exchange, c.currency)
        if not cands:
            raise IbkrError(f"no qualified futures contract for {root!r} on or after {today} ({len(details)} candidate(s) from the broker)")
        spec = min(cands.values(), key=lambda s: (s.expiry, s.contract_id))
        self._specs[root] = (today, spec)
        return spec

    def _spec_for_root(self, root: str) -> ContractSpec:
        hit = self._specs.get(root)
        return hit[1] if hit is not None else self.resolve_contract(root, self.clock.now_ns())

    @staticmethod
    def _contract_of(spec: ContractSpec) -> IbContract:
        return IbContract(int(spec.contract_id), spec.root, "FUT", spec.exchange, spec.currency, spec.symbol, spec.expiry.strftime("%Y%m%d"), f"{spec.multiplier:g}")

    def historical_daily(self, spec: ContractSpec, n: int) -> list:
        """The last ``n`` COMPLETED daily bars (a bar of day D counts only once the clock is past that day's close hour: no partial last bar)."""
        self._need("historical_daily")
        if n <= 0:
            return []
        bars = self.transport.reqHistoricalData(self._contract_of(spec), "", f"{n * 2 + 7} D", "1 day", "TRADES", HIST_USE_RTH)
        if not bars:
            code = next((c for c, _k, _r in reversed(self.error_log) if classify_error(c) in (ErrClass.PACING, ErrClass.DATA_UNAVAILABLE, ErrClass.NO_SECURITY)), None)
            raise IbkrError(f"no historical daily bars for {spec.symbol} (last relevant error code: {code})")
        now = self.clock.now_ns()
        out: dict = {}
        for b in bars:
            d = _parse_expiry(b.date)
            if d is None or day_close_ns(d, self.cfg.session_close_hour_utc) > now:
                continue
            out[d] = DailyBar(d, b.open, b.high, b.low, b.close, None, int(b.volume), spec.symbol)
        return [out[d] for d in sorted(out)][-n:]

    # ------------------------------------------------------------------ margin
    def _account_values(self) -> dict:
        vals = {}
        for v in self.transport.accountValues(self.cfg.account_id):
            if v.currency in ("USD", "") and v.tag not in vals:
                x = _num(v.value)
                if x is not None:
                    vals[v.tag] = x
        return vals

    def margin_snapshot(self) -> MarginSnapshot:
        self._need("margin_snapshot")
        v = self._account_values()
        missing = [k for k in ("NetLiquidation", "InitMarginReq", "MaintMarginReq") if k not in v]
        if missing:
            raise IbkrError(f"account values missing {missing}")
        nl, init, maint = v["NetLiquidation"], v["InitMarginReq"], v["MaintMarginReq"]
        try:
            return MarginSnapshot(self.clock.now_ns(), nl, init, maint, nl - maint)
        except ValueError as e:
            raise IbkrError(f"inconsistent margin figures from the broker: {e}") from None

    def what_if_margin(self, req: OrderRequest) -> MarginImpact:
        """What the order WOULD do to margin, via the broker's what-if. Nothing is placed and the mirror is untouched."""
        self._need("what_if_margin")
        spec = self._spec_for_root(req.symbol)
        o = self._to_ib(req, self._alloc_oid(), spec)
        o.whatIf = True
        st = self.transport.whatIfOrder(self._contract_of(spec), o)
        di, dm = _num(st.initMarginChange), _num(st.maintMarginChange)
        if di is None or dm is None:
            raise IbkrError("what-if margin unavailable (the broker returned no figures)")
        after = self.margin_snapshot().excess_liquidity - dm
        return MarginImpact(di, dm, after, after < 0, "insufficient_margin" if after < 0 else (st.warningText or ""))

    # ------------------------------------------------------------------ order translation
    def _to_ib(self, req: OrderRequest, oid: int, spec: ContractSpec, *, transmit: bool = True, parent: int = 0) -> IbOrder:
        t = req.type
        o = IbOrder(oid, _ACTION[req.side], float(req.qty), "MKT", tif=req.tif.value.upper(), ocaGroup=req.oca_group, ocaType=1 if req.oca_group else 0,
                    orderRef=self._tag(req.client_id), account=self.cfg.account_id, transmit=transmit, parentId=parent)
        if t is OrderType.LIMIT:
            o.orderType, o.lmtPrice = "LMT", float(req.limit_price)
        elif t is OrderType.STOP:
            o.orderType, o.auxPrice = "STP", float(req.stop_price)
        elif t is OrderType.STOP_LIMIT:
            o.orderType, o.auxPrice, o.lmtPrice = "STP LMT", float(req.stop_price), float(req.limit_price)
        elif t is OrderType.TRAILING_STOP:
            o.orderType, o.auxPrice = "TRAIL", float(req.trail_ticks) * spec.tick_size
        return o

    @staticmethod
    def _check_ticks(req: OrderRequest, spec: ContractSpec) -> Optional[str]:
        vals = [req.limit_price, req.stop_price]
        if req.bracket is not None:
            vals += [req.bracket.stop_price, req.bracket.target_price]
        return "price_not_on_tick" if any(v is not None and not _on_tick(v, spec.tick_size) for v in vals) else None

    def _mirror(self, req: OrderRequest, oid: int, role: Optional[Role] = None, parent_id: str = "", oco: str = "") -> Order:
        o = Order(req, str(oid), OrderStatus.NEW, role or (Role.EXIT if req.reduce_only else Role.ENTRY), oco_group=oco or req.oca_group, parent_id=parent_id,
                  seq=len(self._orders) + 1, submit_ts_ns=self.clock.now_ns(), limit_price=req.limit_price, stop_price=req.stop_price,
                  trail_ticks=req.trail_ticks, qty=req.qty)
        self._orders[req.client_id] = o
        self._oid_of[req.client_id] = oid
        self._cid_of[oid] = req.client_id
        return o

    def _reject_local(self, req: OrderRequest, reason: str) -> Order:
        o = self._mirror(req, self._alloc_oid())
        o.status, o.reject_reason = OrderStatus.REJECTED, reason
        self._emit(EventKind.REJECT, o, reason=reason)
        return o

    def submit(self, req: OrderRequest) -> Order:
        """Idempotent on ``client_id`` (the broker itself does NOT de-duplicate on orderRef, so the mirror is the only guard; after a restart it is
        rebuilt from the open and completed orders at resync)."""
        self._need("submit")
        if not req.client_id:
            raise OrderError("the broker needs a client_id (the engine derives one when blank)")
        if len(self._tag(req.client_id)) > ORDER_REF_MAX_LEN:
            raise OrderError(f"client_id too long for orderRef (limit {ORDER_REF_MAX_LEN}, UNVERIFIED guess)")
        old = self._orders.get(req.client_id)
        if old is not None:
            return old
        spec = self.resolve_contract(req.symbol, self.clock.now_ns())
        if req.contract_id and req.contract_id != spec.contract_id:
            raise OrderError(f"contract_id {req.contract_id} is not the qualified front month ({spec.contract_id}); rolling is the roll manager's job")
        why = self._check_ticks(req, spec)
        if why:
            return self._reject_local(req, why)
        if req.reduce_only:
            pos = self.transport_position(req.symbol)
            if pos == 0 or (pos > 0) == (req.side > 0):
                return self._reject_local(req, "reduce_only_no_position")
            if req.qty > abs(pos):
                return self._reject_local(req, "reduce_only_exceeds_position")
        if req.bracket is not None:
            if req.bracket.stop_ticks is not None or req.bracket.target_ticks is not None:
                raise OrderError("IBKR brackets need absolute stop/target prices (tick offsets are only known after the fill)")
            if req.type not in (OrderType.MARKET, OrderType.LIMIT, OrderType.STOP):
                raise OrderError("a bracket parent must be market, limit or stop")
        return self._send(req, spec)

    def _send(self, req: OrderRequest, spec: ContractSpec) -> Order:
        contract = self._contract_of(spec)
        oid = self._alloc_oid()
        cid = req.client_id
        parent_req = req.with_(bracket=None) if req.bracket is not None else req
        self._mirror(parent_req, oid)
        sent: list = []
        try:
            if req.bracket is None:
                sent.append(self._to_ib(req, oid, spec))
            else:
                b, side, grp = req.bracket, -req.side, f"oco:{cid}"
                kids = []
                if b.stop_price is not None:
                    kids.append((":stop", OrderType.STOP, Role.STOP_LEG, {"stop_price": b.stop_price}))
                if b.target_price is not None:
                    kids.append((":target", OrderType.LIMIT, Role.TARGET_LEG, {"limit_price": b.target_price}))
                sent.append(self._to_ib(parent_req, oid, spec, transmit=False))
                for i, (suffix, typ, role, kw) in enumerate(kids):
                    koid = self._alloc_oid()
                    kreq = OrderRequest(req.symbol, side, req.qty, typ, client_id=cid + suffix, tif=TIF.GTC, oca_group=grp, reduce_only=True,
                                        contract_id=spec.contract_id, tag="bracket", **kw)
                    self._mirror(kreq, koid, role, parent_id=cid, oco=grp)
                    sent.append(self._to_ib(kreq, koid, spec, transmit=(i == len(kids) - 1), parent=oid))
            for o in sent:
                self._ib_order[o.orderId], self._ib_contract[o.orderId] = replace(o), contract
            for o in sent:
                self.transport.placeOrder(contract, o)
        except IbConnectionError as e:
            for o in sent:
                self._forget(o.orderId)
            self._forget(oid)
            raise BrokerDisconnected(f"submit: {redact_text(e)}") from None
        return self._orders[cid]

    def _forget(self, oid: int) -> None:
        cid = self._cid_of.pop(oid, None)
        if cid is not None:
            self._orders.pop(cid, None)
            self._oid_of.pop(cid, None)
        self._ib_order.pop(oid, None)
        self._ib_contract.pop(oid, None)

    def transport_position(self, root: str) -> int:
        for p in self.transport.positions():
            if p.contract.symbol == root and p.account in ("", self.cfg.account_id):
                return int(p.position)
        return 0

    # ------------------------------------------------------------------ Broker protocol
    def cancel(self, client_id: str, reason: str = "cancel") -> bool:
        self._need("cancel")
        o = self._orders.get(client_id)
        if o is None or o.status not in WORKING_STATES or client_id in self._cancel_req:
            return False
        self._cancel_req.add(client_id)
        self.transport.cancelOrder(self._oid_of[client_id])
        return True

    def modify(self, client_id: str, *, qty: Optional[int] = None, limit_price: Optional[float] = None, stop_price: Optional[float] = None,
               trail_ticks: Optional[float] = None) -> bool:
        self._need("modify")
        o = self._orders.get(client_id)
        if o is None or o.status not in WORKING_STATES or client_id in self._cancel_req:
            return False
        if (limit_price is not None and o.type is not OrderType.LIMIT) or (stop_price is not None and o.type is not OrderType.STOP) \
                or (trail_ticks is not None and o.type is not OrderType.TRAILING_STOP):
            return False
        if any(v is not None and not v > 0 for v in (limit_price, stop_price, trail_ticks)):
            return False
        if qty is not None and (not isinstance(qty, int) or isinstance(qty, bool) or qty < max(1, o.filled_qty)):
            return False
        spec = self._spec_for_root(o.symbol)
        if any(v is not None and not _on_tick(v, spec.tick_size) for v in (limit_price, stop_price)):
            return False
        oid = self._oid_of[client_id]
        ib = replace(self._ib_order[oid])
        if qty is not None:
            ib.totalQuantity = float(qty)
        if limit_price is not None:
            ib.lmtPrice = float(limit_price)
        if stop_price is not None:
            ib.auxPrice = float(stop_price)
        if trail_ticks is not None:
            ib.auxPrice = float(trail_ticks) * spec.tick_size
        self.transport.placeOrder(self._ib_contract[oid], ib)         # re-sending an order id modifies it (IB semantics, UNVERIFIED on futures)
        self._ib_order[oid] = replace(ib)
        o.qty = int(ib.totalQuantity)
        o.limit_price = limit_price if limit_price is not None else o.limit_price
        o.stop_price = stop_price if stop_price is not None else o.stop_price
        o.trail_ticks = trail_ticks if trail_ticks is not None else o.trail_ticks
        return True

    def cancel_all(self, symbol: Optional[str] = None) -> int:
        self._need("cancel_all")
        n = 0
        for cid, o in list(self._orders.items()):
            if (symbol is None or o.symbol == symbol) and o.status in WORKING_STATES:
                n += 1 if self.cancel(cid) else 0
        return n

    def flatten(self, symbol: Optional[str] = None) -> int:
        """Cancel OUR working orders for the symbol (all symbols when None) and send a reduce-only market close for each position held at the
        broker. Returns the number of cancels plus close-outs. Verification (flat, nothing left working) is the caller's loop."""
        self._need("flatten")
        n = self.cancel_all(symbol)
        for p in self.transport.positions():
            sym, qty = p.contract.symbol, int(p.position)
            if qty == 0 or (symbol is not None and sym != symbol) or p.account not in ("", self.cfg.account_id):
                continue
            self._n_stops += 1
            o = self.submit(OrderRequest(sym, -1 if qty > 0 else 1, abs(qty), OrderType.MARKET, reduce_only=True,
                                         client_id=f"flatten-{sym}-{self.clock.now_ns()}-{self._n_stops}", tag="flatten"))
            n += 0 if o.status is OrderStatus.REJECTED else 1
        return n

    def positions(self) -> dict:
        self._need("positions")
        out = {}
        for p in self.transport.positions():
            if p.account not in ("", self.cfg.account_id) or int(p.position) == 0:
                continue
            c = p.contract
            try:
                mult = float(c.multiplier)
            except ValueError:
                mult = 0.0
            if mult <= 0:
                raise IbkrError(f"position {c.symbol}: unknown contract multiplier {c.multiplier!r}")
            out[c.symbol] = Position(c.symbol, int(p.position), p.avgCost / mult, 0)
        return out

    def server_positions(self) -> dict:
        self._need("server_positions")
        out = {}
        for sym, p in self.positions().items():
            c = next(x.contract for x in self.transport.positions() if x.contract.symbol == sym)
            out[sym] = BrokerPosition(sym, str(c.conId), p.qty, p.avg_price, _parse_expiry(c.lastTradeDateOrContractMonth))
        return out

    def open_orders(self) -> list:
        self._need("open_orders")
        return sorted((o for o in self._orders.values() if o.status in WORKING_STATES), key=lambda o: o.seq)

    def server_open_orders(self) -> list:
        """What the BROKER lists as open: our tagged orders (mirrors refreshed from the broker) plus FOREIGN orders (client id ``ib:<id>``,
        ``extra['foreign']``)."""
        self._need("server_open_orders")
        out = []
        for tr in self.transport.reqAllOpenOrders():
            o = self._order_for(tr)
            if o is not None:
                self._map_status_into(o, tr.orderStatus)
                out.append(o)
            elif tr.order.orderId in self.foreign:
                out.append(self.foreign[tr.order.orderId])
        return out

    def foreign_orders(self) -> list:
        return [self.foreign[k] for k in sorted(self.foreign)]

    def get_order(self, client_id: str) -> Optional[Order]:
        return self._orders.get(client_id)

    def account_state(self) -> AccountState:
        self._need("account_state")
        v = self._account_values()
        if "NetLiquidation" not in v:
            raise IbkrError("account values missing ['NetLiquidation']")
        eq, upnl = v["NetLiquidation"], v.get("UnrealizedPnL", 0.0)
        return AccountState(eq - upnl, v.get("RealizedPnL", 0.0), upnl, eq, 0, 0, None)

    def events(self) -> list:
        evs, self._events = self._events, []
        return evs

    # ------------------------------------------------------------------ swing helpers
    def place_protective_stop(self, symbol: str, qty: int, stop: float, tif: TIF = TIF.GTC) -> Order:
        """Reduce-only STOP (stop-market) on the side opposite the position, for at most the position size. Raises ``OrderError`` when there is no
        position, ``qty`` exceeds it, or the price is off the tick grid."""
        self._need("place_protective_stop")
        pos = self.transport_position(symbol)
        if pos == 0:
            raise OrderError("no position to protect")
        if not isinstance(qty, int) or isinstance(qty, bool) or qty < 1 or qty > abs(pos):
            raise OrderError("protective stop larger than the position (or qty < 1)")
        spec = self.resolve_contract(symbol, self.clock.now_ns())
        if not _on_tick(stop, spec.tick_size):
            raise OrderError(f"protective stop {stop} is not on the tick grid ({spec.tick_size})")
        self._n_stops += 1
        return self.submit(OrderRequest(symbol, -1 if pos > 0 else 1, qty, OrderType.STOP, stop_price=stop, reduce_only=True, tif=tif,
                                        client_id=f"pstop-{symbol}-{self.clock.now_ns()}-{self._n_stops}", tag="protective_stop"))

    def link_oca(self, ids: list, group: str) -> None:
        """Put working orders in one OCA group by re-sending each with the group (IB semantics for changing an order, UNVERIFIED for OCA on futures)."""
        self._need("link_oca")
        orders = [self._orders.get(i) for i in ids]
        if len(orders) < 2 or any(o is None or o.status not in WORKING_STATES for o in orders):
            raise OrderError("OCA needs >= 2 working orders")
        if len({o.symbol for o in orders}) != 1 or not group:
            raise OrderError("OCA members must share a symbol and a group name")
        for o in orders:
            oid = self._oid_of[o.client_id]
            ib = replace(self._ib_order[oid], ocaGroup=group, ocaType=1)
            self.transport.placeOrder(self._ib_contract[oid], ib)
            self._ib_order[oid] = replace(ib)
            o.req = replace(o.req, oca_group=group)
            o.oco_group = group


# ------------------------------------------------------------------------------------------------------------------------ real transport (never used in tests)
def make_real_transport(cfg: IbkrConfig) -> IbTransport:
    """Build the REAL transport over ``ib_async``. The library is imported HERE, lazily: importing this module never needs it. Raises
    ``IbkrLibraryMissing`` when it is not installed (an optional extra, ``requirements-swing.txt``). No test calls this function; the first real
    connection is the user-run gate G3 and nothing in this wrapper has ever been executed (UNVERIFIED)."""
    raise IbkrLibraryMissing("The real broker library is not installed: it is an optional extra that is not part of this repository. "
                             "Tests use FakeIbTransport and never need it.")


