"""Three REFERENCE strategies (T6). PLUMBING FIXTURES, NOT EDGES.

They exist to exercise the swing plumbing (sizing, stops, state, replay, parity) with simple, known, causal rules. They were NOT selected for
performance, no outcome statistic was computed for them here, and none of them may be traded or cited as evidence of an edge (turn of month and
IBS dip-buy were already tested in earlier rounds of this project; the trend rule is deliberately dumb).

Rules are re-expressed on completed daily frames (parameters as in ``tradingharness/paper/plugins``: turn_of_month pre=1 post=3 hold=5; ibs_dip thr=10,
exit on a close above the previous high, max hold 60). Every long carries a catastrophe stop = close - ``stop_atr`` x ATR(14), because swing
positions always have a server-side stop.
"""
from __future__ import annotations

import datetime as _dt

import numpy as np
import pandas as pd

from tradingharness.strategy import PositionState, SwingStrategy, TargetPosition, atr

__all__ = ["TurnOfMonth", "IbsDip", "TrendAtr"]


def _long(close: float, a: float, stop_atr: float, reason: str) -> TargetPosition:
    stop = close - stop_atr * a
    return TargetPosition(1, stop, 1.0, reason) if np.isfinite(stop) and stop > 0 else TargetPosition(0, None, 1.0, "bad_stop")


class TurnOfMonth(SwingStrategy):
    """Long while any of the last ``hold`` completed sessions (the decision day included) lay in the turn-of-month window
    (last ``pre`` and first ``post`` weekdays of a month; weekday calendar, as in the original). Exit ``hold`` sessions after the last such day."""

    name = "turn_of_month_ref"

    def __init__(self, pre: int = 1, post: int = 3, hold: int = 5, stop_atr: float = 3.0):
        if pre < 0 or post < 0 or pre + post < 1 or hold < 1:
            raise ValueError("require pre,post >= 0, pre+post >= 1, hold >= 1")
        self.pre, self.post, self.hold, self.stop_atr = pre, post, hold, stop_atr
        self.warmup = 15

    def params(self):
        return dict(pre=self.pre, post=self.post, hold=self.hold, stop_atr=self.stop_atr)

    def _in_window(self, d: _dt.date) -> bool:
        m_start = d.replace(day=1)
        m_next = (m_start + _dt.timedelta(days=32)).replace(day=1)
        total = int(np.busday_count(m_start, m_next))
        pos = int(np.busday_count(m_start, d))
        return bool(pos < self.post or (total - 1 - pos) < self.pre)

    def target(self, history: pd.DataFrame, state: PositionState) -> TargetPosition:
        if len(history) < self.warmup:
            return TargetPosition(0, None, 1.0, "warmup")
        recent = history.index[-self.hold:]
        if not any(self._in_window(d) for d in recent):
            return TargetPosition(0, None, 1.0, "outside_window")
        return _long(float(history["close"].iloc[-1]), atr(history), self.stop_atr, "tom_window")


class IbsDip(SwingStrategy):
    """Long after a close with IBS = 100 (C-L)/(H-L) below ``thr``; exit when the close is above the previous day's high, or after ``maxhold`` sessions."""

    name = "ibs_dip_ref"

    def __init__(self, thr: float = 10.0, maxhold: int = 60, stop_atr: float = 3.0):
        self.thr, self.maxhold, self.stop_atr = thr, maxhold, stop_atr
        self.warmup = 15

    def params(self):
        return dict(thr=self.thr, maxhold=self.maxhold, stop_atr=self.stop_atr)

    def target(self, history: pd.DataFrame, state: PositionState) -> TargetPosition:
        if len(history) < self.warmup:
            return TargetPosition(0, None, 1.0, "warmup")
        h, l, c = (float(history[k].iloc[-1]) for k in ("high", "low", "close"))
        prev_high = float(history["high"].iloc[-2])
        if state.side == 1:
            if c > prev_high or state.bars_held >= self.maxhold:
                return TargetPosition(0, None, 1.0, "exit")
            return TargetPosition(1, state.stop, 1.0, "hold")                       # the working stop is kept as is
        ibs = 100.0 * (c - l) / (h - l) if h > l else float("nan")
        if ibs == ibs and ibs < self.thr:
            return _long(c, atr(history), self.stop_atr, "ibs_dip")
        return TargetPosition(0, None, 1.0, "no_signal")


class TrendAtr(SwingStrategy):
    """Long while close > SMA(``n``); chandelier stop = highest close since entry - ``stop_atr`` x ATR(14), which only ever tightens. Long only, dumb on purpose."""

    name = "trend_atr_ref"

    def __init__(self, n: int = 100, stop_atr: float = 3.0):
        if n < 5:
            raise ValueError("n >= 5")
        self.n, self.stop_atr = n, stop_atr
        self.warmup = n

    def params(self):
        return dict(n=self.n, stop_atr=self.stop_atr)

    def target(self, history: pd.DataFrame, state: PositionState) -> TargetPosition:
        if len(history) < self.warmup:
            return TargetPosition(0, None, 1.0, "warmup")
        c = float(history["close"].iloc[-1])
        if c <= float(history["close"].iloc[-self.n:].mean()):
            return TargetPosition(0, None, 1.0, "below_sma")
        new = _long(c, atr(history), self.stop_atr, "above_sma")
        if new.side == 0:
            return new
        if state.side == 1 and state.stop is not None:
            if c <= state.stop:                                                   # would already have been stopped; stay flat
                return TargetPosition(0, None, 1.0, "stopped")
            return TargetPosition(1, max(state.stop, new.stop), 1.0, "trail")
        return new
