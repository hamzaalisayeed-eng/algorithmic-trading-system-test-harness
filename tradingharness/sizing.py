"""Sizing and risk budget for a small account (T7). Pure functions, no I/O, no broker.

Rule inherited from ``tradingharness/execution/sizing.py``: a candidate that cannot be sized to at least ONE lot is REJECTED with a reason and is never
rounded up. Quantity is the largest integer satisfying EVERY constraint below; ``reason_if_zero`` names the first constraint (in the fixed order of
``REASONS``) that allows zero lots.

Constraints (equity = ``acct.net_liq``, d = stop distance in price points, m = multiplier):
  risk        floor(equity x risk_per_trade_pct/100 / (d_eff x m)),  d_eff = max(d, gap_k x typical_gap_points)   (gap term: a stop is not a promise)
  open_risk   floor((equity x max_total_open_risk_pct/100 - acct.open_risk_usd) / (d_eff x m))
  margin      floor((net_liq - acct.margin_used - margin_buffer_pct/100 x net_liq) / initial_margin)   (skipped when initial_margin == 0)
  leverage    floor((max_leverage x net_liq - acct.notional) / (entry x m))
  liquidation floor((net_liq - acct.maint_margin_used) / (maint_margin + entry x m x min_liquidation_distance_pct/100))
  positions   0 when acct.n_positions >= max_positions
The liquidation distance is the adverse move that takes equity down to the maintenance margin of this position plus those already held, treating the
new position alone as the one that moves.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from tradingharness.config import RiskBudget

__all__ = ["REASONS", "SizingSpec", "AccountSnapshot", "SizeResult", "size_position", "max_stop_points_for_one_lot", "spec_from_profile"]

REASONS = ("invalid_input", "max_positions", "risk_too_small_for_1_lot", "open_risk_cap", "margin", "leverage", "liquidation_distance")


@dataclass(frozen=True)
class SizingSpec:
    symbol: str
    multiplier: float            # USD per price point per lot (MES 5, MNQ 2; 1 for shares)
    initial_margin: float        # USD per lot to open/hold (0 for fully paid shares)
    maint_margin: float          # USD per lot
    tick: float = 0.25


@dataclass(frozen=True)
class AccountSnapshot:
    net_liq: float
    margin_used: float = 0.0           # initial margin of positions already held
    maint_margin_used: float = 0.0
    open_risk_usd: float = 0.0         # sum of (entry - stop) x qty x m of positions already held
    notional: float = 0.0              # sum of |qty| x price x m of positions already held
    n_positions: int = 0


@dataclass(frozen=True)
class SizeResult:
    qty: int
    reason_if_zero: str | None
    binding: str | None                # the constraint that set the quantity (also when qty > 0)
    risk_usd: float                    # qty x d_eff x m
    risk_pct: float
    margin_used: float                 # qty x initial_margin
    notional: float
    liquidation_price: float | None    # adverse-move price where equity hits maintenance margin
    caps: dict                         # lots allowed by each constraint (for the table and for debugging)


def _floor_lots(x: float) -> int:
    return 0 if not math.isfinite(x) or x <= 0 else int(math.floor(x + 1e-9))


def size_position(budget: RiskBudget, acct: AccountSnapshot, spec: SizingSpec, entry: float, stop: float, side: int,
                  *, gap_k: float = 0.0, typical_gap_points: float = 0.0) -> SizeResult:
    zero = lambda r: SizeResult(0, r, r, 0.0, 0.0, 0.0, 0.0, None, {})            # noqa: E731
    if side not in (1, -1) or not (entry > 0 and stop > 0 and acct.net_liq > 0 and spec.multiplier > 0) or gap_k < 0 or typical_gap_points < 0:
        return zero("invalid_input")
    d = (entry - stop) * side
    if d <= 0:                                           # stop on the wrong side of the entry
        return zero("invalid_input")
    d_eff = max(d, gap_k * typical_gap_points)
    m, eq = spec.multiplier, acct.net_liq
    per_lot_risk = d_eff * m
    liq_den = spec.maint_margin + entry * m * budget.min_liquidation_distance_pct / 100.0
    caps = {
        "risk_too_small_for_1_lot": _floor_lots(eq * budget.risk_per_trade_pct / 100.0 / per_lot_risk),
        "open_risk_cap": _floor_lots((eq * budget.max_total_open_risk_pct / 100.0 - acct.open_risk_usd) / per_lot_risk),
        "margin": (_floor_lots((eq - acct.margin_used - budget.margin_buffer_pct / 100.0 * eq) / spec.initial_margin) if spec.initial_margin > 0 else 10 ** 9),
        "leverage": _floor_lots((budget.max_leverage * eq - acct.notional) / (entry * m)),
        "liquidation_distance": (_floor_lots((eq - acct.maint_margin_used) / liq_den) if liq_den > 0 else 10 ** 9),
        "max_positions": 10 ** 9 if acct.n_positions < budget.max_positions else 0,
    }
    qty = min(caps.values())
    if qty <= 0:
        reason = next(r for r in REASONS[1:] if caps[r] <= 0)
        return SizeResult(0, reason, reason, 0.0, 0.0, 0.0, 0.0, None, caps)
    binding = next(r for r in REASONS[1:] if caps[r] == qty)
    cushion = eq - acct.maint_margin_used - qty * spec.maint_margin
    liq = entry - side * cushion / (qty * m)          # for fully paid shares this is the price at which the position is worthless-equity
    return SizeResult(qty, None, binding, qty * per_lot_risk, qty * per_lot_risk / eq * 100.0, qty * spec.initial_margin, qty * entry * m, liq, caps)


def max_stop_points_for_one_lot(budget: RiskBudget, net_liq: float, spec: SizingSpec) -> float:
    """Widest stop (price points) at which ONE lot still fits the per-trade risk budget (risk constraint only)."""
    return net_liq * budget.risk_per_trade_pct / 100.0 / spec.multiplier


def spec_from_profile(symbol: str, profile, multiplier: float) -> SizingSpec:
    """Build a spec from a fee profile (margin values may be UNVERIFIED stand-ins: the caller owns the label)."""
    return SizingSpec(symbol, float(multiplier), profile.margin_usd(symbol, "initial"), profile.margin_usd(symbol, "maintenance"))
