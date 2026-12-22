"""Deterministic synthetic daily bars for tests (pure ``random.Random``; the same seed gives the same bars on any platform)."""

from __future__ import annotations

import datetime as _dt
import random

from tradingharness.types import DailyBar

__all__ = ["synthetic_daily_bars"]


def synthetic_daily_bars(seed: int, n_days: int, start: _dt.date = _dt.date(2024, 1, 2), start_price: float = 5000.0,
                         daily_vol: float = 0.01, contract: str = "MESH4") -> list:
    """Weekday bars, open = previous close (no gaps unless injected), tick-rounded to 0.25."""
    rng = random.Random(seed)
    out, px, d = [], float(start_price), start
    while len(out) < n_days:
        if d.weekday() < 5:
            o = px
            c = o * (1.0 + rng.gauss(0.0, daily_vol))
            hi = max(o, c) * (1.0 + abs(rng.gauss(0.0, daily_vol / 2)))
            lo = min(o, c) * (1.0 - abs(rng.gauss(0.0, daily_vol / 2)))
            q = lambda x: round(x * 4.0) / 4.0
            o, c = q(o), q(c)
            hi, lo = q(max(hi, o, c)), q(min(lo, o, c))
            out.append(DailyBar(d, o, hi, lo, c, c, 1000, contract))
            px = c
        d += _dt.timedelta(days=1)
    return out
