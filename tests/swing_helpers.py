"""Shared helpers of the T11-T14 tests: a FakeSwingBroker over flat or synthetic daily bars and small drivers."""
from __future__ import annotations

import datetime as dt

from tradingharness.orders import BUY, SELL, TIF, OrderRequest, OrderType
from tradingharness.clock import ManualClock, day_close_ns
from tradingharness.fake_broker import FakeBrokerConfig, FakeSwingBroker
from tradingharness.types import DailyBar

SYM = "MES"
D0 = dt.date(2024, 1, 2)
HOUR = 3600 * 10**9


def flat_bars(n, px=5000.0, start=D0, rng=5.0, contract="MESH4"):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(DailyBar(d, px, px + rng, px - rng, px, px, 1000, contract))
        d += dt.timedelta(days=1)
    return out


def mk(bars_by_sym, **cfg):
    first = min(b[0].day for b in bars_by_sym.values())
    return FakeSwingBroker(dict(bars_by_sym), FakeBrokerConfig(**cfg), ManualClock(day_close_ns(first) - 30 * HOUR))


def mk1(bars, **cfg):
    return mk({SYM: bars}, **cfg)


def close_of(bar):
    return day_close_ns(bar.day)


def buy(cid, qty=1, sym=SYM, tif=TIF.DAY):
    return OrderRequest(sym, BUY, qty, OrderType.MARKET, client_id=cid, tif=tif)


def sell(cid, qty=1, sym=SYM):
    return OrderRequest(sym, SELL, qty, OrderType.MARKET, client_id=cid)


class Rec:
    """Audit stand-in: anything with write(kind, **fields)."""

    def __init__(self):
        self.rows = []

    def write(self, kind, **f):
        self.rows.append({"kind": kind, **f})
        return self.rows[-1]

    def of(self, kind, **match):
        return [r for r in self.rows if r["kind"] == kind and all(r.get(k) == v for k, v in match.items())]
