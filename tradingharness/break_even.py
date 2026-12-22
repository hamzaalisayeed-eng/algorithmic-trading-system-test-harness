"""Break-even check: cheap pre-filter arithmetic for a new trading idea.

Pure functions, no data reads. The caller passes numbers (or an already-loaded
1-minute close series to ``horizon_vol_bp``). See
``.claude/skills/tradingharness-break-even-check/SKILL.md`` for how to use the output.

Conventions
-----------
* ``cost_bp`` = round-turn cost in $ / notional per contract * 1e4.
* ``sigma_bp`` = standard deviation of the forward return over the holding horizon.
* Sign rule (trade every signal, direction from the sign of the forecast): the
  expected gross return per trade is IC * sigma * sqrt(2/pi) (Gaussian), so
  ``required_ic = cost_bp / (sigma_bp * sqrt(2/pi))``.
* Top-quantile rule (trade only the top ``q`` share of |forecast|): the scale is
  E[|z| given |z| > z_q] = 2*phi(z_q)/q instead of sqrt(2/pi); see ``quantile_scale``.
* The break-even is the gross edge that merely pays costs. It is NOT a claim that
  such an edge exists.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from statistics import NormalDist

import numpy as np

SQRT_2_OVER_PI = math.sqrt(2.0 / math.pi)
_N = NormalDist()

# Best information coefficient actually measured so far on bar-based MNQ/MES
# signals (relval/s1 lead-lag MNQ>MES at 1 minute, IC +0.030, statistically real
# but economically too small). Used only to word the verdict hints.
BEST_KNOWN_IC = 0.03
KILL_IC_MULTIPLE = 5.0  # required IC more than this many times BEST_KNOWN_IC -> KILL hint


def quantile_scale(q: float | None) -> float:
    """Scale c in: gross return per trade = IC * sigma * c.

    q None or 1 -> sign rule, sqrt(2/pi). 0 < q < 1 -> trade only top q share of |forecast|:
    2*phi(z)/q with z = inverse normal of 1 - q/2.
    """
    if q is None or q >= 1.0:
        return SQRT_2_OVER_PI
    if q <= 0.0:
        raise ValueError("q must be in (0, 1]")
    z = _N.inv_cdf(1.0 - q / 2.0)
    return 2.0 * _N.pdf(z) / q


def cost_bp(cost_usd: float, price: float, point_value: float) -> float:
    """Round-turn cost in basis points of one contract's notional (price * point_value)."""
    notional = price * point_value
    if notional <= 0:
        raise ValueError("price and point_value must be positive")
    return cost_usd / notional * 1e4


def horizon_vol_bp(closes, horizon_minutes: int) -> float:
    """Std (bp) of the log return over ``horizon_minutes`` from a loaded 1-minute close series.

    Uses overlapping windows. Pass closes from within one session set (the caller
    decides about overnight gaps); no data is read here. Returns nan if too short.
    """
    c = np.asarray(closes, dtype=float)
    c = c[np.isfinite(c) & (c > 0)]
    h = int(horizon_minutes)
    if h < 1 or c.size <= h + 1:
        return float("nan")
    r = np.log(c[h:] / c[:-h])
    return float(np.std(r, ddof=1) * 1e4)


def adjusted_t(variants: int, alpha: float = 0.05) -> float:
    """Two-sided t (normal) needed for the best of ``variants`` tests (Bonferroni).

    This is also the strictest rung of Benjamini-Hochberg (rank 1 threshold alpha/m).
    """
    m = max(1, int(variants))
    return _N.inv_cdf(1.0 - alpha / (2.0 * m))


def trades_for_t(net_edge_bp: float, sigma_bp: float, t_target: float = 2.0) -> float:
    """Independent trades n so that t = (edge/sigma)*sqrt(n) reaches ``t_target``."""
    if net_edge_bp <= 0:
        return math.inf
    if sigma_bp <= 0:
        return 1.0
    return (t_target * sigma_bp / net_edge_bp) ** 2


def required_hit_rate(cost_bp_: float, loss_bp: float, payoff_ratio: float = 1.0) -> float:
    """Win rate p that pays costs: p*b*L - (1-p)*L = cost  ->  p = (1 + cost/L)/(1 + b).

    ``loss_bp`` is the size of a losing trade L (bp); a win is b*L. Symmetric payoff b = 1.
    Returns nan if L <= 0, and may exceed 1 (then impossible: say so in the card).
    """
    if loss_bp <= 0 or payoff_ratio <= 0:
        return float("nan")
    return (1.0 + cost_bp_ / loss_bp) / (1.0 + payoff_ratio)


@dataclass(frozen=True)
class BreakEven:
    cost_usd: float
    cost_bp: float
    sigma_bp: float
    required_edge_bp: float      # gross edge per trade that pays the cost
    required_edge_usd: float
    required_ic: float           # IC needed (sign or top-quantile rule)
    ic_scale: float              # sqrt(2/pi) or quantile scale used
    required_hit_rate: float     # symmetric payoff unless payoff_ratio given
    payoff_ratio: float
    net_edge_assumed_bp: float   # net edge used for the t calculation
    trades_for_t2: float         # trades for t = 2 at net_edge_assumed_bp
    years_for_t2: float          # trades_for_t2 / trades_per_year
    variants: int
    adjusted_t: float            # t needed for the best of `variants`
    trades_for_adjusted_t: float
    years_for_adjusted_t: float
    trades_per_year: float
    verdict_hints: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def break_even(
    *,
    instrument: str,
    cost_usd: float,
    point_value: float,
    price: float,
    sigma_bp: float,
    trades_per_year: float,
    variants: int = 1,
    payoff_ratio: float = 1.0,
    quantile: float | None = None,
    net_edge_bp: float | None = None,
    dev_years: float = 4.0,
) -> BreakEven:
    """Full arithmetic for one idea. ``net_edge_bp`` defaults to ``cost_bp`` (gross = 2x cost)."""
    cbp = cost_bp(cost_usd, price, point_value)
    scale = quantile_scale(quantile)
    req_edge_usd = cost_usd
    if sigma_bp > 0:
        req_ic = cbp / (sigma_bp * scale)
        hit = required_hit_rate(cbp, sigma_bp * SQRT_2_OVER_PI, payoff_ratio)
    else:
        req_ic = math.inf
        hit = float("nan")
    net = cbp if net_edge_bp is None else float(net_edge_bp)
    n2 = trades_for_t(net, sigma_bp, 2.0)
    t_adj = adjusted_t(variants)
    n_adj = trades_for_t(net, sigma_bp, t_adj)
    tpy = float(trades_per_year)
    yrs2 = n2 / tpy if tpy > 0 else math.inf
    yrs_adj = n_adj / tpy if tpy > 0 else math.inf

    hints: list[str] = []
    if sigma_bp <= 0 or not math.isfinite(sigma_bp):
        hints.append("KILL-hint: zero or unknown horizon volatility; the arithmetic cannot be done")
    elif req_ic > KILL_IC_MULTIPLE * BEST_KNOWN_IC:
        hints.append(
            f"KILL-hint: required IC {req_ic:.3f} is {req_ic / BEST_KNOWN_IC:.0f}x the best measured IC ({BEST_KNOWN_IC})"
        )
    elif req_ic > BEST_KNOWN_IC:
        hints.append(f"WEAK-hint: required IC {req_ic:.3f} exceeds the best measured IC ({BEST_KNOWN_IC}) but is within {KILL_IC_MULTIPLE:.0f}x")
    else:
        hints.append(f"GO-hint on cost: required IC {req_ic:.3f} is at or below the best measured IC ({BEST_KNOWN_IC})")
    if math.isfinite(hit) and hit > 1.0:
        hints.append("KILL-hint: required hit rate above 100%")
    elif math.isfinite(hit) and hit > 0.60:
        hints.append(f"WEAK-hint: required hit rate {hit:.1%} is above 60%")
    if yrs_adj > dev_years:
        hints.append(
            f"WEAK-hint: {variants} variants need t={t_adj:.2f}; at the assumed net edge that takes {yrs_adj:.1f} years of trades (DEV is {dev_years:.0f})"
        )
    return BreakEven(
        cost_usd=cost_usd, cost_bp=cbp, sigma_bp=sigma_bp,
        required_edge_bp=cbp, required_edge_usd=req_edge_usd,
        required_ic=req_ic, ic_scale=scale,
        required_hit_rate=hit, payoff_ratio=payoff_ratio,
        net_edge_assumed_bp=net, trades_for_t2=n2, years_for_t2=yrs2,
        variants=int(variants), adjusted_t=t_adj,
        trades_for_adjusted_t=n_adj, years_for_adjusted_t=yrs_adj,
        trades_per_year=tpy, verdict_hints=hints,
    )
