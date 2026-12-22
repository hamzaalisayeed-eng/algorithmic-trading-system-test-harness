"""Instrument registry (X2): contract specifications for ES, MES, NQ, MNQ, RTY, M2K.

Source of every value: ``research_results/x2_instrument_specs.md`` section 1. This module holds
CONTRACT SPECS ONLY - no fees, no spreads, no margins. All cost constants live in
:mod:`tradingharness.friction_model`, the sole cost accountant.

Status flags
------------
``spec_status`` carries the verification status stated in the specs file:

* ``VERIFIED`` - confirmed against several sources (MES, MNQ, M2K);
* ``STANDARD_CME_SPEC`` - the standard CME contract spec, "not re-fetched this session" (ES, NQ, RTY).

Mini / micro link
-----------------
``ES-MES``, ``NQ-MNQ`` and ``RTY-M2K`` share an index. A micro names the mini that supplies its
history before the micro existed (``history_mini``); a mini names its micro (``micro``). Both MNQ
and M2K launched in 2019-05, like MES.

Roll convention
---------------
All six are quarterly (H/M/U/Z) and use the project calendar roll: expiry (third Friday of the
contract month) minus 8 calendar days; see :mod:`tradingharness.data.chain`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, time

__all__ = [
    "Instrument",
    "SpecError",
    "INSTRUMENTS",
    "MINIS",
    "MICROS",
    "get_instrument",
    "validate_instrument",
    "validate_registry",
    "ROLL_CONVENTION",
    "ROLL_OFFSET_DAYS",
    "MICRO_LAUNCH",
]

#: Roll convention label shared by all six instruments (documented in :mod:`tradingharness.data.chain`).
ROLL_CONVENTION = "calendar_expiry_minus_8d"
ROLL_OFFSET_DAYS = 8

#: MES, MNQ and M2K all launched on 2019-05-06 (first trading date in the data / CME launch week).
MICRO_LAUNCH = date(2019, 5, 6)

VALID_STATUS = ("VERIFIED", "STANDARD_CME_SPEC")


class SpecError(ValueError):
    """An instrument spec is missing, NaN or internally inconsistent."""


@dataclass(frozen=True)
class Instrument:
    symbol: str
    name: str
    kind: str                      # "mini" | "micro"
    point_value: float             # USD per index point
    tick_points: float             # minimum price increment, index points
    tick_value: float              # USD per tick
    rth_open: time                 # ET
    rth_close: time                # ET
    roll_convention: str
    micro: str | None              # for a mini: its micro
    history_mini: str | None       # for a micro: the mini that supplies pre-launch history
    micro_launch: date | None      # for a micro (and its mini): launch date of the micro
    spec_status: str               # see module docstring

    @property
    def is_micro(self) -> bool:
        return self.kind == "micro"


def _mk(symbol, name, kind, pv, tick, tv, status, *, micro=None, history_mini=None, launch=None) -> Instrument:
    return Instrument(
        symbol=symbol, name=name, kind=kind, point_value=pv, tick_points=tick, tick_value=tv,
        rth_open=time(9, 30), rth_close=time(16, 0), roll_convention=ROLL_CONVENTION,
        micro=micro, history_mini=history_mini, micro_launch=launch, spec_status=status,
    )


INSTRUMENTS: dict[str, Instrument] = {
    i.symbol: i
    for i in (
        _mk("ES", "E-mini S&P 500", "mini", 50.0, 0.25, 12.50, "STANDARD_CME_SPEC", micro="MES", launch=MICRO_LAUNCH),
        _mk("MES", "Micro E-mini S&P 500", "micro", 5.0, 0.25, 1.25, "VERIFIED", history_mini="ES", launch=MICRO_LAUNCH),
        _mk("NQ", "E-mini Nasdaq-100", "mini", 20.0, 0.25, 5.00, "STANDARD_CME_SPEC", micro="MNQ", launch=MICRO_LAUNCH),
        _mk("MNQ", "Micro E-mini Nasdaq-100", "micro", 2.0, 0.25, 0.50, "VERIFIED", history_mini="NQ", launch=MICRO_LAUNCH),
        _mk("RTY", "E-mini Russell 2000", "mini", 50.0, 0.10, 5.00, "STANDARD_CME_SPEC", micro="M2K", launch=MICRO_LAUNCH),
        _mk("M2K", "Micro E-mini Russell 2000", "micro", 5.0, 0.10, 0.50, "VERIFIED", history_mini="RTY", launch=MICRO_LAUNCH),
    )
}
MINIS = tuple(s for s, i in INSTRUMENTS.items() if i.kind == "mini")
MICROS = tuple(s for s, i in INSTRUMENTS.items() if i.kind == "micro")


def get_instrument(symbol: str) -> Instrument:
    try:
        return INSTRUMENTS[symbol.upper()]
    except KeyError:
        raise KeyError(f"unknown instrument {symbol!r}; known: {sorted(INSTRUMENTS)}") from None


def _positive_finite(name: str, v) -> None:
    if v is None or not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v <= 0:
        raise SpecError(f"{name} must be a positive finite number; got {v!r}")


def validate_instrument(i: Instrument, registry: dict[str, Instrument] | None = None) -> None:
    """Raise :class:`SpecError` for a missing / NaN / inconsistent spec."""

    reg = INSTRUMENTS if registry is None else registry
    if not i.symbol or not i.name:
        raise SpecError("symbol and name are required")
    if i.kind not in ("mini", "micro"):
        raise SpecError(f"{i.symbol}: kind must be 'mini' or 'micro'; got {i.kind!r}")
    for f in ("point_value", "tick_points", "tick_value"):
        _positive_finite(f"{i.symbol}.{f}", getattr(i, f))
    if not math.isclose(i.tick_value, i.tick_points * i.point_value, rel_tol=1e-9, abs_tol=1e-12):
        raise SpecError(f"{i.symbol}: tick_value {i.tick_value} != tick_points x point_value = {i.tick_points * i.point_value}")
    if i.rth_open is None or i.rth_close is None or not (i.rth_open < i.rth_close):
        raise SpecError(f"{i.symbol}: RTH window missing or inverted")
    if not i.roll_convention:
        raise SpecError(f"{i.symbol}: roll convention missing")
    if i.spec_status not in VALID_STATUS:
        raise SpecError(f"{i.symbol}: spec_status {i.spec_status!r} not in {VALID_STATUS}")
    if i.kind == "micro":
        if not i.history_mini or i.micro is not None:
            raise SpecError(f"{i.symbol}: a micro must name its history_mini and have no micro")
        mini = reg.get(i.history_mini)
        if mini is None or mini.kind != "mini" or mini.micro != i.symbol:
            raise SpecError(f"{i.symbol}: history_mini {i.history_mini!r} does not link back to it")
        if i.micro_launch is None:
            raise SpecError(f"{i.symbol}: micro_launch missing")
    else:
        if not i.micro or i.history_mini is not None:
            raise SpecError(f"{i.symbol}: a mini must name its micro and have no history_mini")
        mic = reg.get(i.micro)
        if mic is None or mic.kind != "micro" or mic.history_mini != i.symbol:
            raise SpecError(f"{i.symbol}: micro {i.micro!r} does not link back to it")


def validate_registry(registry: dict[str, Instrument] | None = None) -> None:
    reg = INSTRUMENTS if registry is None else registry
    for i in reg.values():
        validate_instrument(i, reg)


validate_registry()
