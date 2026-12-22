"""Order model, events and the ``Broker`` protocol (L0; pre-registration ``research_results/l0_preregistration.md`` section 2).

The model expresses what prop-firm's API supports and nothing live needs beyond it: MARKET, LIMIT, STOP and TRAILING_STOP orders
(there is NO stop-limit type and NO time-in-force at the broker; expiry is a field of the REQUEST that only the ENGINE reads),
brackets (stop and target legs attached to an entry, held at the broker as OCO legs), cancel-all and flatten, idempotent client
order ids (the unique ``customTag`` per account), position and open-order queries, and account state.

Sides are +1 (buy) and -1 (sell), as everywhere else in the project.

Order model v2 (swing plumbing T2, additive): ``OrderRequest`` gains ``tif`` (DAY default, GTC), ``oca_group``, ``contract_id``,
``contract_expiry`` and the optional ``STOP_LIMIT`` type. Every default reproduces the v1 behaviour: a request built without the new
fields is identical to a v1 request. The intraday simulator treats ``tif`` as informational (it never expires anything itself);
the swing fake broker (``tradingharness.fake_broker``) honours DAY/GTC.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Protocol, runtime_checkable

__all__ = ["TIF", "validate_oca_group", "OrderType", "OrderStatus", "Role", "EventKind", "Bracket", "OrderRequest", "Order", "Fill", "Position", "AccountState",
           "BrokerEvent", "Broker", "OrderError", "BrokerDisconnected", "BUY", "SELL", "TERMINAL", "WORKING_STATES"]

BUY, SELL = 1, -1


class OrderError(ValueError):
    """An order request that violates the order model (bad prices, unsupported type, ...)."""


class BrokerDisconnected(RuntimeError):
    """Raised by a broker call while the connection is down (FakeLiveBroker; the live adapter will raise it too)."""


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    TRAILING_STOP = "trailing_stop"
    STOP_LIMIT = "stop_limit"                # v2 (swing): needs stop_price AND limit_price; the intraday prop-firm path never uses it


class TIF(str, Enum):
    """Time in force (v2). DAY is the v1 behaviour (the order lives until cancelled or expired by the engine); GTC rests across
    sessions at the broker (overnight protective stops)."""

    DAY = "day"
    GTC = "gtc"


class OrderStatus(str, Enum):
    NEW = "new"                              # accepted, not yet working (sim: becomes working at the next bar)
    WORKING = "working"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"                      # engine-managed expiry (the broker never expires anything by itself)


TERMINAL = (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED)
WORKING_STATES = (OrderStatus.NEW, OrderStatus.WORKING, OrderStatus.PARTIALLY_FILLED)


class Role(str, Enum):
    ENTRY = "entry"                          # may open or increase a position
    EXIT = "exit"                            # reduce-only (flatten, managed exit)
    STOP_LEG = "stop_leg"                    # bracket stop
    TARGET_LEG = "target_leg"                # bracket target


class EventKind(str, Enum):
    ACK = "ack"
    REJECT = "reject"
    FILL = "fill"
    PARTIAL_FILL = "partial_fill"
    CANCEL = "cancel"
    EXPIRED = "expired"
    DISCONNECT = "disconnect"
    RECONNECT = "reconnect"
    POSITION = "position"                    # a position snapshot after a resync


@dataclass(frozen=True)
class Bracket:
    """Stop and target legs attached to an entry. Each leg is an absolute price OR a distance in ticks from the FILL price
    (prop-firm's Auto OCO brackets are tick offsets). At least one leg; a leg cannot be given both ways."""

    stop_price: Optional[float] = None
    stop_ticks: Optional[float] = None
    target_price: Optional[float] = None
    target_ticks: Optional[float] = None

    def __post_init__(self) -> None:
        if self.stop_price is not None and self.stop_ticks is not None:
            raise OrderError("bracket stop: give a price or ticks, not both")
        if self.target_price is not None and self.target_ticks is not None:
            raise OrderError("bracket target: give a price or ticks, not both")
        if self.stop_price is None and self.stop_ticks is None and self.target_price is None and self.target_ticks is None:
            raise OrderError("a bracket needs at least one leg")
        for nm in ("stop_ticks", "target_ticks"):
            v = getattr(self, nm)
            if v is not None and not v > 0:
                raise OrderError(f"bracket {nm} must be > 0")
        for nm in ("stop_price", "target_price"):
            v = getattr(self, nm)
            if v is not None and not v > 0:
                raise OrderError(f"bracket {nm} must be > 0")

    @property
    def has_stop(self) -> bool:
        return self.stop_price is not None or self.stop_ticks is not None

    @property
    def has_target(self) -> bool:
        return self.target_price is not None or self.target_ticks is not None


@dataclass(frozen=True)
class OrderRequest:
    """What a strategy (through the engine) asks a broker to do. The expiry fields are read by the ENGINE only."""

    symbol: str
    side: int
    qty: int
    type: OrderType = OrderType.MARKET
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None
    trail_ticks: Optional[float] = None
    bracket: Optional[Bracket] = None
    reduce_only: bool = False
    client_id: str = ""                                  # unique per account; blank = the engine derives a deterministic id
    expire_after_minutes: Optional[float] = None         # engine-managed expiry (the broker has no time-in-force)
    expire_at_ts_ns: Optional[int] = None
    expire_at_session_end: bool = False
    tag: str = ""
    tif: TIF = TIF.DAY                                   # v2
    oca_group: str = ""                                  # v2: orders sharing a non-empty group cancel each other when one fills
    contract_id: str = ""                                # v2: broker contract id (e.g. a conid); blank = resolve from symbol
    contract_expiry: Optional[_dt.date] = None           # v2: expiry of the contract month the order is for

    def __post_init__(self) -> None:
        if not isinstance(self.type, OrderType):
            try:
                object.__setattr__(self, "type", OrderType(self.type))
            except ValueError:
                raise OrderError(f"unsupported order type {self.type!r}: supported are market, limit, stop, trailing_stop, "
                                 "stop_limit") from None
        if not isinstance(self.tif, TIF):
            try:
                object.__setattr__(self, "tif", TIF(self.tif))
            except ValueError:
                raise OrderError(f"unsupported time in force {self.tif!r}: supported are day, gtc") from None
        if not isinstance(self.oca_group, str) or not isinstance(self.contract_id, str):
            raise OrderError("oca_group and contract_id must be strings")
        ce = self.contract_expiry
        if ce is not None and (not isinstance(ce, _dt.date) or isinstance(ce, _dt.datetime)):
            raise OrderError("contract_expiry must be a datetime.date (no time part)")
        if self.side not in (BUY, SELL):
            raise OrderError("side must be +1 (buy) or -1 (sell)")
        if not isinstance(self.qty, int) or isinstance(self.qty, bool) or self.qty < 1:
            raise OrderError("qty must be an integer >= 1")
        t = self.type
        for nm in ("limit_price", "stop_price", "trail_ticks"):
            v = getattr(self, nm)
            if v is not None and not (v == v and v > 0 and v != float("inf")):
                raise OrderError(f"{nm} must be a finite number > 0")
        if t is OrderType.MARKET and (self.limit_price is not None or self.stop_price is not None or self.trail_ticks is not None):
            raise OrderError("a market order carries no prices")
        if t is OrderType.LIMIT and (self.limit_price is None or self.stop_price is not None or self.trail_ticks is not None):
            raise OrderError("a limit order needs limit_price only")
        if t is OrderType.STOP and (self.stop_price is None or self.limit_price is not None or self.trail_ticks is not None):
            raise OrderError("a stop order needs stop_price only (there is no stop-limit)")
        if t is OrderType.TRAILING_STOP and (self.trail_ticks is None or self.limit_price is not None or self.stop_price is not None):
            raise OrderError("a trailing stop needs trail_ticks only")
        if t is OrderType.STOP_LIMIT:
            if self.stop_price is None or self.limit_price is None or self.trail_ticks is not None:
                raise OrderError("a stop-limit order needs stop_price and limit_price (and no trail_ticks)")
            if (self.limit_price > self.stop_price) if self.side < 0 else (self.limit_price < self.stop_price):
                raise OrderError("stop-limit: the limit must not be more aggressive than the stop trigger "
                                 "(buy: limit >= stop; sell: limit <= stop)")
        if self.tif is TIF.GTC:
            if t is OrderType.MARKET:
                raise OrderError("a market order does not rest: it cannot be good-till-cancelled")
            if self.has_expiry:
                raise OrderError("a GTC order cannot carry an engine expiry")
        if self.bracket is not None:
            if self.reduce_only:
                raise OrderError("a bracket belongs to an entry, not to a reduce-only order")
            b = self.bracket
            ref = self.limit_price if t is OrderType.LIMIT else (self.stop_price if t in (OrderType.STOP, OrderType.STOP_LIMIT) else None)
            if ref is not None:                              # absolute legs must be on the right side of a known entry price
                if b.stop_price is not None and not (b.stop_price < ref if self.side > 0 else b.stop_price > ref):
                    raise OrderError("bracket stop is on the wrong side of the entry price")
                if b.target_price is not None and not (b.target_price > ref if self.side > 0 else b.target_price < ref):
                    raise OrderError("bracket target is on the wrong side of the entry price")
        if self.expire_after_minutes is not None and not self.expire_after_minutes >= 0:
            raise OrderError("expire_after_minutes must be >= 0")
        if t is OrderType.MARKET and (self.expire_after_minutes is not None or self.expire_at_ts_ns is not None or self.expire_at_session_end):
            raise OrderError("a market order does not rest: it cannot carry an expiry")

    @property
    def has_expiry(self) -> bool:
        return self.expire_after_minutes is not None or self.expire_at_ts_ns is not None or self.expire_at_session_end

    def with_(self, **kw) -> "OrderRequest":
        from dataclasses import replace
        return replace(self, **kw)


def validate_oca_group(reqs) -> None:
    """A one-cancels-all group must have >= 2 members, one shared non-empty group name, one symbol, distinct client ids."""

    reqs = list(reqs)
    if len(reqs) < 2:
        raise OrderError("an OCA group needs at least 2 members")
    groups = {r.oca_group for r in reqs}
    if len(groups) != 1 or "" in groups:
        raise OrderError("all members of an OCA group must carry the same non-empty oca_group")
    if len({r.symbol for r in reqs}) != 1:
        raise OrderError("all members of an OCA group must be for the same symbol")
    ids = [r.client_id for r in reqs]
    if len(set(ids)) != len(ids) or "" in ids:
        raise OrderError("OCA group members need distinct, non-blank client ids")


@dataclass
class Order:
    """Order state as the broker reports it."""

    req: OrderRequest
    broker_id: str
    status: OrderStatus = OrderStatus.NEW
    role: Role = Role.ENTRY
    filled_qty: int = 0
    avg_fill_price: float = 0.0
    oco_group: str = ""
    parent_id: str = ""                      # client id of the entry whose bracket this leg belongs to
    reject_reason: str = ""
    seq: int = 0                             # submission order (first-fill-wins ties)
    submit_ts_ns: int = 0
    # current prices (a modify changes them); trailing stops keep their extreme here
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None
    trail_ticks: Optional[float] = None
    qty: int = 0
    extra: dict = field(default_factory=dict)

    @property
    def client_id(self) -> str:
        return self.req.client_id

    @property
    def side(self) -> int:
        return self.req.side

    @property
    def symbol(self) -> str:
        return self.req.symbol

    @property
    def type(self) -> OrderType:
        return self.req.type

    @property
    def tif(self) -> TIF:
        return self.req.tif

    @property
    def is_working(self) -> bool:
        return self.status in WORKING_STATES

    @property
    def remaining(self) -> int:
        return self.qty - self.filled_qty


@dataclass(frozen=True)
class Fill:
    order_id: str                            # client id
    ts_ns: int
    price: float
    qty: int
    side: int
    symbol: str
    role: Role = Role.ENTRY
    reason: str = ""                         # "limit", "market", "stop", "gap_stop", "target", "trailing_stop", "flatten"


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: int                                 # signed
    avg_price: float
    open_ts_ns: int = 0

    @property
    def side(self) -> int:
        return 1 if self.qty > 0 else (-1 if self.qty < 0 else 0)


@dataclass(frozen=True)
class AccountState:
    balance: float                           # realized balance, net of costs
    realized_today: float
    open_pnl: float
    equity: float
    day: int = 0                             # trading day id
    n_trades: int = 0
    last_price: Optional[dict] = None


@dataclass(frozen=True)
class BrokerEvent:
    kind: EventKind
    ts_ns: int = 0
    client_id: str = ""
    price: float = 0.0
    qty: int = 0
    side: int = 0
    symbol: str = ""
    reason: str = ""
    seq: int = 0                             # broker event sequence number (duplicates repeat it)
    fill: Optional[Fill] = None
    role: Optional[Role] = None


@runtime_checkable
class Broker(Protocol):
    """What the engine needs from a broker. ``SimBroker`` (``tradingharness.simbroker.OrderSimBroker``) and the future prop-firm
    adapter implement it; ``FakeLiveBroker`` implements it for tests.

    ``submit`` is IDEMPOTENT on ``req.client_id``: a repeated id returns the existing order and creates nothing. A broker never
    interprets the expiry fields of a request (no time-in-force at the broker)."""

    def submit(self, req: OrderRequest) -> Order: ...
    def cancel(self, client_id: str) -> bool: ...
    def modify(self, client_id: str, *, qty: Optional[int] = None, limit_price: Optional[float] = None,
               stop_price: Optional[float] = None, trail_ticks: Optional[float] = None) -> bool: ...
    def cancel_all(self, symbol: Optional[str] = None) -> int: ...
    def flatten(self, symbol: Optional[str] = None) -> int: ...
    def positions(self) -> dict: ...
    def open_orders(self) -> list: ...
    def account_state(self) -> AccountState: ...
    def events(self) -> list: ...
    def get_order(self, client_id: str) -> Optional[Order]: ...
