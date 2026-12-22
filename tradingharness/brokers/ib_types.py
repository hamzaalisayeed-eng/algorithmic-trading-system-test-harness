"""The transport surface the IBKR adapter is written against: plain dataclasses and a small Protocol that MIRROR the ib_async API shape
(``IB.connect``, ``placeOrder`` -> ``Trade``, ``reqAllOpenOrders``, ``positions``, ``accountValues``, ``whatIfOrder``, ``reqHistoricalData``,
``reqExecutions``, ``reqCompletedOrders``, the four events). Nothing here imports any broker library; the names follow the library's field
names (``orderRef``, ``auxPrice``, ``lmtPrice``, ``ocaGroup``, ...) so the thin real wrapper in ``ibkr.py`` is a field-for-field copy.

HOW CLOSELY THIS MIRRORS THE REAL LIBRARY IS UNVERIFIED (it is written from general knowledge, the library is not installed and nothing was
run against a broker). The real wrapper is exercised for the first time at gate G3, by the user.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, runtime_checkable

__all__ = ["IbConnectionError", "IbContract", "IbContractDetails", "IbOrder", "IbOrderStatus", "IbFill", "IbTrade", "IbPosition", "IbAccountValue",
           "IbOrderState", "IbBar", "IbHandlers", "IbTransport", "IB_UNSET"]

IB_UNSET = "1.7976931348623157E308"          # what the API sends for "no value" in OrderState fields (UNVERIFIED spelling; any value >= 1e300 is treated as unset)


class IbConnectionError(ConnectionError):
    """Raised by a transport call while there is no API connection (the real library raises its own exceptions; the real wrapper converts)."""


@dataclass(frozen=True)
class IbContract:
    conId: int = 0
    symbol: str = ""
    secType: str = "FUT"
    exchange: str = "CME"
    currency: str = "USD"
    localSymbol: str = ""
    lastTradeDateOrContractMonth: str = ""      # "YYYYMMDD" (or "YYYYMM": the adapter refuses month-only)
    multiplier: str = ""


@dataclass(frozen=True)
class IbContractDetails:
    contract: IbContract
    minTick: float = 0.0


@dataclass
class IbOrder:
    orderId: int = 0
    action: str = "BUY"                          # BUY | SELL
    totalQuantity: float = 0.0
    orderType: str = "MKT"                       # MKT | LMT | STP | STP LMT | TRAIL
    lmtPrice: float = 0.0
    auxPrice: float = 0.0                        # stop trigger (STP, STP LMT) or trailing amount (TRAIL)
    tif: str = "DAY"                             # DAY | GTC
    ocaGroup: str = ""
    ocaType: int = 0                             # 1 = cancel all remaining orders with block (UNVERIFIED semantics on futures)
    orderRef: str = ""
    account: str = ""
    transmit: bool = True
    parentId: int = 0
    whatIf: bool = False


@dataclass
class IbOrderStatus:
    status: str = ""                             # PendingSubmit | PreSubmitted | Submitted | Filled | Cancelled | ApiCancelled | Inactive | PendingCancel
    filled: float = 0.0
    remaining: float = 0.0
    avgFillPrice: float = 0.0


@dataclass(frozen=True)
class IbFill:
    execId: str
    orderId: int
    orderRef: str
    conId: int
    symbol: str
    time_ns: int
    side: str                                    # BOT | SLD
    shares: float
    price: float
    cumQty: float


@dataclass
class IbTrade:
    contract: IbContract
    order: IbOrder
    orderStatus: IbOrderStatus = field(default_factory=IbOrderStatus)
    fills: list = field(default_factory=list)


@dataclass(frozen=True)
class IbPosition:
    account: str
    contract: IbContract
    position: float
    avgCost: float                               # futures: price x multiplier (UNVERIFIED; the adapter divides by the multiplier)


@dataclass(frozen=True)
class IbAccountValue:
    tag: str
    value: str
    currency: str = "USD"
    account: str = ""


@dataclass(frozen=True)
class IbOrderState:
    initMarginChange: str = ""
    maintMarginChange: str = ""
    equityWithLoanAfter: str = ""
    warningText: str = ""


@dataclass(frozen=True)
class IbBar:
    date: str                                    # "YYYYMMDD" for daily bars
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    barCount: int = 0


@dataclass
class IbHandlers:
    on_order_status: Callable[[IbTrade], None] = lambda trade: None
    on_exec: Callable[[IbTrade, IbFill], None] = lambda trade, fill: None
    on_error: Callable[[int, int, str], None] = lambda req_id, code, msg: None
    on_disconnected: Callable[[], None] = lambda: None


@runtime_checkable
class IbTransport(Protocol):
    def connect(self, host: str, port: int, clientId: int, timeout: float) -> None: ...
    def disconnect(self) -> None: ...
    def isConnected(self) -> bool: ...
    def set_handlers(self, handlers: IbHandlers) -> None: ...
    def managedAccounts(self) -> list: ...
    def reqCurrentTime_ns(self) -> int: ...
    def nextValidId(self) -> int: ...
    def reqContractDetails(self, contract: IbContract) -> list: ...
    def placeOrder(self, contract: IbContract, order: IbOrder) -> IbTrade: ...
    def cancelOrder(self, orderId: int) -> None: ...
    def reqAllOpenOrders(self) -> list: ...
    def reqCompletedOrders(self) -> list: ...
    def reqExecutions(self) -> list: ...
    def positions(self) -> list: ...
    def accountValues(self, account: str) -> list: ...
    def whatIfOrder(self, contract: IbContract, order: IbOrder) -> IbOrderState: ...
    def reqHistoricalData(self, contract: IbContract, endDateTime: str, durationStr: str, barSizeSetting: str, whatToShow: str, useRTH: bool) -> list: ...
