"""Injected clocks (UTC nanoseconds). Nothing in the swing stack reads the machine clock or time zone."""

from __future__ import annotations

import datetime as _dt

__all__ = ["ManualClock", "SystemClock", "day_close_ns", "NS_PER_S"]

NS_PER_S = 1_000_000_000


def day_close_ns(d: _dt.date, hour_utc: int = 21) -> int:
    """UTC ns of the nominal close of the session day ``d`` (a fixed hour; the swing fakes only need a monotone, deterministic stamp)."""
    return int(_dt.datetime(d.year, d.month, d.day, hour_utc, tzinfo=_dt.timezone.utc).timestamp()) * NS_PER_S


class ManualClock:
    def __init__(self, ns: int = 0) -> None:
        self._ns = int(ns)

    def now_ns(self) -> int:
        return self._ns

    def advance_to(self, ns: int) -> None:
        if ns < self._ns:
            raise ValueError("a clock cannot go back")
        self._ns = int(ns)

    def advance(self, seconds: float) -> None:
        self.advance_to(self._ns + int(seconds * NS_PER_S))


class SystemClock:
    """Wall clock (UTC ns) for a REAL run only; every test and fake demo uses ``ManualClock``."""

    def now_ns(self) -> int:
        import time
        return time.time_ns()
