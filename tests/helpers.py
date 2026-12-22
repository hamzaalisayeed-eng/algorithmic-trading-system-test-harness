"""Shared helpers of the broker tests: synthetic one-minute bars (neutral subset of the original helper module)."""

from tradingharness.bar_types import BarEvent

NS = 60_000_000_000
BASE_TS = 1_700_000_000_000_000_000


def bar(i, o, h, l, c=None, sym="MNQ"):
    return BarEvent(sym, BASE_TS + i * NS, o, h, l, o if c is None else c)
