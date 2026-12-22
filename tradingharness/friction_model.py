"""friction_model.py — Execution-friction & fee model for intraday/scalping backtests.

Extracted verbatim-in-API from ``RESEARCH_FINDINGS.md §5`` (the planning snippet)
into the live ``backtest/`` package for Phase 0.4. The public API below is the
contract the research directive specified and is unchanged:

* :class:`FrictionConfig`
* :func:`effective_half_cost`
* :func:`realized_fill`
* :func:`commission_cost`
* :func:`round_trip_pnl`
* :func:`friction_ratio`

Realized price model (per the research directive)::

    realized = P_mid ± (spread/2 + slippage) + commission_in_price_terms

where the sign is ``+`` for buys (you pay up) and ``-`` for sells (you receive
less).

Units
-----
The model is **unit-agnostic**: it only requires that ``spread``, ``slippage``,
the price inputs, ``atr_price``/``price_ref``, and the *price-equivalent* of
commission are all expressed in the **same** unit. The research snippet works in
*price* for FX (pips handled via ``pip_value``) and in *notional* for crypto.

For a **CME futures contract** (this project's instrument — MES), the natural
unit is the **index point**, and a dollar amount converts to points by dividing
by the contract's dollar multiplier (MES = ``$5`` per index point; one tick =
``0.25`` points = ``$1.25``). The additive :func:`futures_friction_config`
helper builds a :class:`FrictionConfig` in index-point units from a tick spread
and a per-side *dollar* commission, so the whole model stays in points and
:func:`friction_ratio` can be compared directly against an ATR measured in
points. It does not alter any of the functions above — it is a thin constructor.
"""

from __future__ import annotations

from dataclasses import dataclass
import numpy as np
import pandas as pd


@dataclass
class FrictionConfig:
    # --- spread & slippage ---
    spread: float                 # quoted spread in PRICE units (e.g. 0.00010 for 1.0 pip EURUSD)
    slippage: float = 0.0         # extra adverse price per side, PRICE units
    # --- commission ---
    commission_per_unit: float = 0.0   # fixed commission per unit traded, in QUOTE currency, per side
    commission_bps: float = 0.0        # OR proportional fee in bps of notional, per side (crypto)
    # --- latency ---
    latency_bars: int = 0         # how many bars your fill is delayed (market/queue latency)
    latency_slip_bps: float = 0.0 # extra adverse move realized during latency, in bps of price
    # --- stress testing ---
    spread_mult: float = 1.0      # 2.0 / 3.0 / 5.0 to simulate spread blow-out on news
    slip_mult: float = 1.0        # independent multiplier for slippage under stress


def effective_half_cost(cfg: FrictionConfig, price: float) -> float:
    """Per-side cost in PRICE units: spread/2 + slippage + latency drift (stressed)."""
    spread = cfg.spread * cfg.spread_mult
    slip = cfg.slippage * cfg.slip_mult
    lat = price * (cfg.latency_slip_bps / 1e4)
    return spread / 2.0 + slip + lat


def realized_fill(mid: pd.Series, side: pd.Series, cfg: FrictionConfig) -> pd.Series:
    """
    mid  : mid price series
    side : +1 for buy/long entry, -1 for sell/short entry (per fill event)
    Returns the realized fill price including spread/2, slippage, latency.
    Commission is applied separately in pnl (it is a cash cost, not a price).
    """
    # latency: you actually transact against a later bar's mid
    exec_mid = mid.shift(-cfg.latency_bars) if cfg.latency_bars else mid
    half = exec_mid.apply(lambda p: effective_half_cost(cfg, p)) if np.ndim(exec_mid) else effective_half_cost(cfg, exec_mid)
    return exec_mid + side * half


def commission_cost(notional: float, units: float, cfg: FrictionConfig) -> float:
    """Per-side commission in quote currency. Supports fixed-per-unit (FX) OR bps (crypto)."""
    return units * cfg.commission_per_unit + notional * (cfg.commission_bps / 1e4)


def round_trip_pnl(entry_mid, exit_mid, side, units, price_ref, cfg: FrictionConfig):
    """
    Net PnL of a round trip in quote currency, fully loaded with friction.
    side: +1 long, -1 short.  units: position size (lots*contractsize or coin qty).
    price_ref: notional reference price for bps-based commission.
    """
    fill_in  = realized_fill(pd.Series([entry_mid]), pd.Series([ side]), cfg).iloc[0]
    # exit is the opposite side
    fill_out = realized_fill(pd.Series([exit_mid]),  pd.Series([-side]), cfg).iloc[0]
    gross = side * (fill_out - fill_in) * units
    notional = price_ref * units
    comm = 2 * commission_cost(notional, units, cfg)      # entry + exit
    return gross - comm


def friction_ratio(cfg: FrictionConfig, atr_price: float, price_ref: float,
                   units: float = 1.0) -> float:
    """
    Round-trip friction as a fraction of ATR (the §3 decision metric).
    Converts commission to price-equivalent so everything is comparable.
    """
    half = effective_half_cost(cfg, price_ref)
    spread_px = 2 * half                                   # both sides, price units
    comm_quote = 2 * commission_cost(price_ref * units, units, cfg)
    comm_px = comm_quote / units                           # per-unit price equivalent
    rt_friction_px = spread_px + comm_px
    return rt_friction_px / atr_price


# ----------------------------------------------------------------------
# Futures convenience (additive — does not change the API above)
# ----------------------------------------------------------------------
# MES (Micro E-mini S&P 500) contract spec — CME.
MES_MULTIPLIER = 5.0      # dollars per index point
MES_TICK_POINTS = 0.25    # one tick = 0.25 index points
MES_TICK_VALUE = MES_TICK_POINTS * MES_MULTIPLIER  # = $1.25 per tick per contract


def futures_friction_config(
    *,
    spread_ticks: float,
    commission_per_side_usd: float,
    tick_points: float = MES_TICK_POINTS,
    multiplier: float = MES_MULTIPLIER,
    slippage_ticks: float = 0.0,
    spread_mult: float = 1.0,
    slip_mult: float = 1.0,
    latency_bars: int = 0,
) -> FrictionConfig:
    """Build a :class:`FrictionConfig` in **index-point** units for one futures contract.

    Everything the model touches is expressed in index points so that
    :func:`friction_ratio` can be compared directly against an ATR measured in
    points on the same instrument:

    * ``spread`` = ``spread_ticks * tick_points`` (price points).
    * ``commission_per_unit`` = ``commission_per_side_usd / multiplier`` — the
      per-side dollar commission converted to its point-equivalent for one
      contract (``units=1``), so ``commission_cost`` returns points, not dollars.

    Parameters
    ----------
    spread_ticks:
        Quoted bid/ask spread in ticks (MES is ~1 tick essentially always).
    commission_per_side_usd:
        All-in per-side commission+fees in USD (e.g. a retail broker Free $0.39 +
        CME $0.20 + NFA $0.01 = $0.60/side).
    tick_points, multiplier:
        Contract spec (default MES: 0.25 points/tick, $5/point).
    slippage_ticks:
        Extra adverse fill in ticks per side (0 for a marketable-limit base case).
    spread_mult, slip_mult, latency_bars:
        Passed straight through for the §5 stress sweep.
    """
    return FrictionConfig(
        spread=spread_ticks * tick_points,
        slippage=slippage_ticks * tick_points,
        commission_per_unit=commission_per_side_usd / multiplier,
        commission_bps=0.0,
        latency_bars=latency_bars,
        spread_mult=spread_mult,
        slip_mult=slip_mult,
    )


#: Round-trip friction as a **fraction of price**, the single source for the fixed-exit legs
#: (Phase 3.0 labeler, Phase 4 backtest, live P&L attribution). It is the value Round 8 froze
#: in ``research_results/round8_preregistration.md`` ("fractional, 6.45e-5 per round trip, same
#: for ES and MES"). It equals the Phase-0 MES point-cost (1-tick spread 0.25 pt + $0.60/side
#: => 0.24 pt = 0.49 pt per round trip) divided by an index level of about 7,600 - i.e. the
#: CURRENT index level. ``tests/test_fixed_exit.py`` pins that relationship against
#: :func:`futures_friction_config`, so a change to the Phase-0 costs cannot silently diverge.
#: CAVEAT (reported, not changed): at ES-era index levels (1,100-2,900) the same point cost is a
#: larger fraction of price; Round 8 applied one fraction to both eras by design.
ROUND_TRIP_FRICTION_FRAC: float = 6.45e-5

#: The fixed point cost of one round trip (1-tick spread 0.25 pt + $0.60/side => 0.24 pt = 0.49 pt),
#: the quantity ``ROUND_TRIP_FRICTION_FRAC`` is a fraction of. Phase 3.1 (Step 0) divides it by the
#: per-event ENTRY PRICE (the actual traded-contract level, not a back-adjusted one) to get the
#: per-event cost fraction the training target ``y`` uses.
ROUND_TRIP_FRICTION_POINTS: float = 0.49


def round_trip_cost_frac(entry_price, mult: float = 1.0):
    """Per-event round-trip cost as a fraction of price: ``mult * ROUND_TRIP_FRICTION_POINTS / entry_price``.

    ``entry_price`` is a scalar or array of positive, finite traded-contract levels (index points);
    anything else raises, so a back-adjusted (possibly non-positive / distorted) level cannot slip in.
    ``mult`` (Phase 4.3 friction stress, see :data:`FRICTION_STRESS_MULTS`) scales the cost; the default ``1.0`` is the base
    cost and leaves every earlier result byte-identical.
    """

    import numpy as np

    p = np.asarray(entry_price, dtype="float64")
    if not np.isfinite(p).all() or (p <= 0).any():
        raise ValueError("entry_price must be finite and > 0 (use the unadjusted traded-contract level)")
    if not np.isfinite(mult) or mult < 0:
        raise ValueError("friction multiplier must be finite and >= 0")
    return (ROUND_TRIP_FRICTION_POINTS * float(mult)) / p if mult != 1.0 else ROUND_TRIP_FRICTION_POINTS / p


#: Phase 4.3 friction stress (pre-registered, ``research_results/phase4_3_preregistration.md`` section 3). These are ASSUMED stress levels,
#: not verified prices. ``FRICTION_STRESS_MULTS``: multiples of the base per-event point cost applied to EVERY trade.
FRICTION_STRESS_MULTS: tuple[float, ...] = (1.0, 2.0, 3.0, 5.0)

#: Slippage-style stress for the INTRADAY legs only: an EXTRA cost of ``k x`` the base point cost (total intraday cost ``1 + k`` times base:
#: 2x / 3x / 5x); the swing/overnight legs stay at base cost.
INTRADAY_EXTRA_MULTS: tuple[float, ...] = (1.0, 2.0, 4.0)


def stressed_cost_frac(entry_price, intraday, mult: float = 1.0, intraday_extra_mult: float = 0.0):
    """Per-event cost fraction under Phase 4.3 stress: ``round_trip_cost_frac(p, mult)`` plus, for events flagged ``intraday``,
    an extra ``intraday_extra_mult x`` base cost. ``mult = 1, intraday_extra_mult = 0`` returns exactly :func:`round_trip_cost_frac`."""

    import numpy as np

    c = np.asarray(round_trip_cost_frac(entry_price, mult), dtype="float64")
    if intraday_extra_mult:
        if not np.isfinite(intraday_extra_mult) or intraday_extra_mult < 0:
            raise ValueError("intraday extra multiplier must be finite and >= 0")
        flag = np.asarray(intraday, dtype=bool)
        c = c + np.where(flag, np.asarray(round_trip_cost_frac(entry_price, intraday_extra_mult), dtype="float64"), 0.0)
    return c


#: Phase 4.2 disaster-stop simulation: an ASSUMED extra cost charged when a protective stop fires, swept over
#: these multiples of the base round-trip point cost (``ROUND_TRIP_FRICTION_POINTS``). Not a verified market
#: price - a stop is a market order into a possibly fast tape and the true slippage is unknown, hence the sweep.
STOP_SLIPPAGE_MULTS: tuple[float, ...] = (1.0, 2.0, 4.0)


def stop_extra_cost_frac(entry_price, mult):
    """Extra round-trip cost fraction of a stopped trade: ``mult * ROUND_TRIP_FRICTION_POINTS / entry_price``.

    Charged IN ADDITION to :func:`round_trip_cost_frac` (the normal cost). ``mult`` is a non-negative scalar
    (the sweep uses :data:`STOP_SLIPPAGE_MULTS`).
    """

    import numpy as np

    if not np.isfinite(mult) or mult < 0:
        raise ValueError("stop slippage multiple must be finite and >= 0")
    return float(mult) * round_trip_cost_frac(entry_price)


# ----------------------------------------------------------------------
# X2: per-instrument, per-fee-profile cost (additive; every function above is unchanged)
# ----------------------------------------------------------------------
# Structure (generalizes the MES legacy model):
#     round trip (points) = spread_ticks x tick_points + 2 x per_side_fee_usd / point_value
# For MES under the ``legacy`` profile: 1 x 0.25 + 2 x 0.60 / 5 = 0.49 points, bit-identical to
# ``ROUND_TRIP_FRICTION_POINTS`` (pinned in tests/test_friction_instruments.py).
# Source of every fee figure: research_results/x2_instrument_specs.md. Contract specs live in
# tradingharness.instruments (no cost constants there).
from tradingharness.instruments import Instrument as _Instrument  # noqa: E402
from tradingharness.instruments import get_instrument as _get_instrument  # noqa: E402

#: One-tick quoted spread for every instrument. ASSUMED, as for MES in Phase 0: 1-minute bars carry no
#: bid/ask, so the true spread is not measurable; MNQ and especially M2K may be wider at times. The
#: stress sweeps (FRICTION_STRESS_MULTS) cover it. UNVERIFIED for MNQ and M2K.
SPREAD_TICKS_DEFAULT: float = 1.0


@dataclass(frozen=True)
class FeeProfile:
    """Named per-contract, per-side, all-in fee schedule (commission + exchange + NFA + clearing), USD.

    ``is_venue`` is False only for ``legacy`` (regression only, not a venue). ``status`` states how
    well the figure is verified; it is information for readers of results, never silently dropped.
    """

    name: str
    per_side_usd: float
    is_venue: bool
    status: str
    note: str = ""


#: Phase-0 model value ($0.39 a retail broker Free + $0.20 CME + $0.01 NFA). Regression only; NOT a venue.
LEGACY_PROFILE = FeeProfile("legacy", 0.60, False, "LEGACY_PHASE0_MODEL", "kept for regression only; not a venue")

#: User-decided venue profiles (2026-11-09) plus the other two a retail broker plans, from
#: research_results/x2_instrument_specs.md sections 2 and 3b.
FEE_PROFILES: dict[str, FeeProfile] = {
    p.name: p
    for p in (
        LEGACY_PROFILE,
        FeeProfile(
            "self_funded_brokera_free", 0.94, True, "VERIFIED_MES_ASSUMED_MNQ_M2K",
            "a retail broker Free plan, 2026-08-14 rates, MES all-in: commission 0.39 + exchange/NFA 0.36 + clearing 0.19. "
            "ASSUMED equal for MNQ and M2K (UNVERIFIED for a retail broker).",
        ),
        FeeProfile(
            "brokera_monthly", 0.84, True, "VERIFIED_MES_ASSUMED_MNQ_M2K",
            "a retail broker Monthly ($99/month): commission 0.29 + 0.36 + 0.19. ASSUMED equal for MNQ and M2K.",
        ),
        FeeProfile(
            "brokera_lifetime", 0.64, True, "VERIFIED_MES_ASSUMED_MNQ_M2K",
            "a retail broker Lifetime ($1,499): commission 0.09 + 0.36 + 0.19. ASSUMED equal for MNQ and M2K.",
        ),
        FeeProfile(
            "prop_firmb_50k", 0.91, True, "UNVERIFIED",
            "a prop firm 50K: about $1.82 round turn for micros per an undated help-center article (a blog claims ~1.34); "
            "UNVERIFIED until checked against an account statement. No overnight holds (rules are a later task).",
        ),
    )
}


def get_fee_profile(profile) -> FeeProfile:
    """Resolve a profile name (or pass a :class:`FeeProfile` through)."""

    if isinstance(profile, FeeProfile):
        return profile
    try:
        return FEE_PROFILES[profile]
    except KeyError:
        raise KeyError(f"unknown fee profile {profile!r}; known: {sorted(FEE_PROFILES)}") from None


def _resolve_micro(instrument) -> _Instrument:
    ins = instrument if isinstance(instrument, _Instrument) else _get_instrument(instrument)
    if ins.kind != "micro":
        raise ValueError(f"{ins.symbol} is a mini (research proxy): no venue cost model; use its micro {ins.micro}")
    return ins


def _check_spread_ticks(spread_ticks) -> float:
    if not np.isfinite(spread_ticks) or spread_ticks < 0:
        raise ValueError("spread_ticks must be finite and >= 0")
    return float(spread_ticks)


def round_trip_points(instrument, fee_profile, spread_ticks: float = SPREAD_TICKS_DEFAULT) -> float:
    """Round-trip cost of one contract in index points: ``spread_ticks x tick + 2 x per_side_fee_usd / point_value``."""

    ins = _resolve_micro(instrument)
    prof = get_fee_profile(fee_profile)
    st = _check_spread_ticks(spread_ticks)
    return st * ins.tick_points + 2.0 * prof.per_side_usd / ins.point_value


def round_trip_usd(instrument, fee_profile, spread_ticks: float = SPREAD_TICKS_DEFAULT) -> float:
    """Round-trip cost of one contract in USD (``round_trip_points x point_value``)."""

    ins = _resolve_micro(instrument)
    return round_trip_points(ins, fee_profile, spread_ticks) * ins.point_value


def round_trip_bps(instrument, fee_profile, price: float, spread_ticks: float = SPREAD_TICKS_DEFAULT) -> float:
    """Round-trip cost in basis points of ``price`` (an unadjusted traded-contract level)."""

    return float(instrument_round_trip_cost_frac(instrument, fee_profile, price, 1.0, spread_ticks)) * 1e4


def instrument_round_trip_cost_frac(instrument, fee_profile, entry_price, mult: float = 1.0,
                                    spread_ticks: float = SPREAD_TICKS_DEFAULT):
    """Per-instrument, per-profile version of :func:`round_trip_cost_frac`: ``mult x round_trip_points / entry_price``.

    Same validation as the original (finite, positive unadjusted price; finite non-negative ``mult``).
    For MES under ``legacy`` it equals ``round_trip_cost_frac(entry_price, mult)`` bit for bit.
    """

    pts = round_trip_points(instrument, fee_profile, spread_ticks)
    p = np.asarray(entry_price, dtype="float64")
    if not np.isfinite(p).all() or (p <= 0).any():
        raise ValueError("entry_price must be finite and > 0 (use the unadjusted traded-contract level)")
    if not np.isfinite(mult) or mult < 0:
        raise ValueError("friction multiplier must be finite and >= 0")
    return (pts * float(mult)) / p if mult != 1.0 else pts / p


def instrument_stressed_cost_frac(instrument, fee_profile, entry_price, intraday, mult: float = 1.0,
                                  intraday_extra_mult: float = 0.0, spread_ticks: float = SPREAD_TICKS_DEFAULT):
    """Per-instrument, per-profile version of :func:`stressed_cost_frac` (same stress semantics)."""

    c = np.asarray(instrument_round_trip_cost_frac(instrument, fee_profile, entry_price, mult, spread_ticks), dtype="float64")
    if intraday_extra_mult:
        if not np.isfinite(intraday_extra_mult) or intraday_extra_mult < 0:
            raise ValueError("intraday extra multiplier must be finite and >= 0")
        flag = np.asarray(intraday, dtype=bool)
        extra = np.asarray(instrument_round_trip_cost_frac(instrument, fee_profile, entry_price, intraday_extra_mult, spread_ticks),
                           dtype="float64")
        c = c + np.where(flag, extra, 0.0)
    return c


# ----------------------------------------------------------------------
# EXAMPLES
# ----------------------------------------------------------------------
if __name__ == "__main__":
    # --- FX: EUR/USD raw-ECN swap-free, 1 standard lot ($10/pip) ---
    # spread 0.1 pip = 0.00001 ; commission $3/side per lot ; 100,000 units
    fx = FrictionConfig(
        spread=0.00001,            # 0.1 pip
        slippage=0.000005,         # 0.05 pip
        commission_per_unit=3.0/100_000,  # $3 per side per 100k lot => per unit
        latency_bars=0,
    )
    atr_1m = 0.00012   # ~1.2 pip
    print("FX 1m friction ratio :", round(friction_ratio(fx, atr_1m, 1.08, 100_000), 3))

    # stress: 3x spread on a news print
    fx_news = FrictionConfig(**{**fx.__dict__, "spread_mult": 3.0, "slip_mult": 3.0})
    print("FX 1m friction (3x)  :", round(friction_ratio(fx_news, atr_1m, 1.08, 100_000), 3))

    # --- Crypto: BTCUSDT perp, taker/taker vs maker/maker ---
    taker = FrictionConfig(spread=0.5/1e4*60000, commission_bps=5.0)   # 0.5bp spread, 5bp taker
    maker = FrictionConfig(spread=0.0,           commission_bps=2.0)   # post-only, 2bp maker
    atr_1m_btc = 60000 * (10/1e4)   # ~10 bps of a $60k price
    print("BTC 1m taker ratio   :", round(friction_ratio(taker, atr_1m_btc, 60000, 1.0), 3))
    print("BTC 1m maker ratio   :", round(friction_ratio(maker, atr_1m_btc, 60000, 1.0), 3))

    # stress sweep 2x/3x/5x spread
    for m in (2, 3, 5):
        s = FrictionConfig(**{**taker.__dict__, "spread_mult": float(m)})
        print(f"BTC taker ratio {m}x spread:", round(friction_ratio(s, atr_1m_btc, 60000, 1.0), 3))

    # --- MES futures: 1-tick spread, a retail broker Free all-in $0.60/side ---
    mes = futures_friction_config(spread_ticks=1.0, commission_per_side_usd=0.60)
    atr_1m_mes = 3.0   # index points (placeholder; measured from real data in Phase 0.4)
    print("MES 1m friction ratio:", round(friction_ratio(mes, atr_1m_mes, 6700.0, 1.0), 3))
