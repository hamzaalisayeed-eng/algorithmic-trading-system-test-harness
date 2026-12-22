"""Plain value types of the swing stack (frozen dataclasses, validated on construction). No I/O, no broker library."""

from __future__ import annotations

import datetime as _dt
import math
from dataclasses import dataclass
from typing import Optional

__all__ = ["ContractSpec", "MarginSnapshot", "MarginImpact", "BrokerPosition", "BrokerHealth", "DailyBar", "ACCOUNT_LABELS"]

ACCOUNT_LABELS = ("paper", "live")


def _fin(x: float) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


@dataclass(frozen=True)
class ContractSpec:
    """One tradable futures contract month as the broker describes it."""

    root: str                 # "MES"
    symbol: str               # "MESH7": the month-specific symbol
    contract_id: str          # broker contract id (conid); never blank
    expiry: _dt.date
    multiplier: float         # USD per index point
    tick_size: float          # index points
    exchange: str = "CME"
    currency: str = "USD"

    def __post_init__(self) -> None:
        if not self.root or not self.symbol or not self.contract_id:
            raise ValueError("ContractSpec needs root, symbol and contract_id")
        if not isinstance(self.expiry, _dt.date) or isinstance(self.expiry, _dt.datetime):
            raise ValueError("ContractSpec.expiry must be a date")
        if not (_fin(self.multiplier) and self.multiplier > 0 and _fin(self.tick_size) and self.tick_size > 0):
            raise ValueError("multiplier and tick_size must be finite and > 0")

    @property
    def tick_value(self) -> float:
        return self.tick_size * self.multiplier


@dataclass(frozen=True)
class MarginSnapshot:
    ts_ns: int
    net_liquidation: float
    init_margin: float
    maint_margin: float
    excess_liquidity: float          # net_liquidation - maint_margin (the cushion before liquidation)
    currency: str = "USD"

    def __post_init__(self) -> None:
        for nm in ("net_liquidation", "init_margin", "maint_margin", "excess_liquidity"):
            if not _fin(getattr(self, nm)):
                raise ValueError(f"{nm} must be finite")
        if self.init_margin < 0 or self.maint_margin < 0:
            raise ValueError("margins cannot be negative")
        if self.maint_margin > self.init_margin + 1e-9:
            raise ValueError("maintenance margin cannot exceed initial margin")
        if abs(self.excess_liquidity - (self.net_liquidation - self.maint_margin)) > 1e-6 * max(1.0, abs(self.net_liquidation)):
            raise ValueError("excess_liquidity must equal net_liquidation - maint_margin")


@dataclass(frozen=True)
class MarginImpact:
    """Result of a what-if: the change an order WOULD make (nothing is placed)."""

    init_margin_change: float
    maint_margin_change: float
    excess_liquidity_after: float
    would_reject: bool = False
    reason: str = ""


@dataclass(frozen=True)
class BrokerPosition:
    symbol: str
    contract_id: str
    qty: int                          # signed
    avg_price: float
    expiry: Optional[_dt.date] = None


@dataclass(frozen=True)
class BrokerHealth:
    connected: bool
    server_time_ns: int
    last_event_age_s: Optional[float]
    account_label: str                # "paper" | "live"
    detail: str = ""

    def __post_init__(self) -> None:
        if self.account_label not in ACCOUNT_LABELS:
            raise ValueError(f"account_label must be one of {ACCOUNT_LABELS}")


@dataclass(frozen=True)
class DailyBar:
    day: _dt.date
    open: float
    high: float
    low: float
    close: float
    settle: Optional[float]
    volume: int
    contract: str

    def __post_init__(self) -> None:
        if not all(_fin(v) for v in (self.open, self.high, self.low, self.close)):
            raise ValueError("bar prices must be finite")
        if not (self.low <= min(self.open, self.close) and self.high >= max(self.open, self.close) and self.low <= self.high):
            raise ValueError("bar high/low do not bracket open/close")
