"""SwingStrategy interface (T6): a pure function of COMPLETED daily bars and the caller-owned position state.

``target(history, state) -> TargetPosition``: ``history`` is a DataFrame of completed days only (index = ``datetime.date``; columns open high low close
volume, the ADJUSTED series from ``tradingharness.data.signal_series`` / ``DailyAccessor.history``). The last row is the decision day. A strategy must not
keep or read anything else (no global frame, no clock, no randomness). ``TargetPosition.stop`` is mandatory for a non-flat target: swing positions always
carry a server-side stop (plan D7) and the sizer needs the stop distance.

``replay_targets`` is the test harness: it feeds a frame day by day and keeps the position state with a deliberately plain convention (entry at the close of
the decision day, a stop is considered hit when the NEXT day's low/high crosses it). It computes NO profit statistics: these are plumbing fixtures.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, replace

import numpy as np
import pandas as pd

__all__ = ["TargetPosition", "PositionState", "SwingStrategy", "replay_targets", "check_prefix_invariance", "atr"]


@dataclass(frozen=True)
class TargetPosition:
    side: int                       # -1, 0 (flat), 1
    stop: float | None = None       # required when side != 0
    size_hint: float = 1.0          # relative size in (0, 1]; the sizer decides the lots
    reason: str = ""

    def __post_init__(self):
        if self.side not in (-1, 0, 1):
            raise ValueError("side must be -1, 0 or 1")
        if self.side != 0 and (self.stop is None or not np.isfinite(self.stop) or self.stop <= 0):
            raise ValueError("a non-flat target needs a positive finite stop")
        if self.side == 0 and self.stop is not None:
            raise ValueError("a flat target has no stop")
        if not 0 < self.size_hint <= 1:
            raise ValueError("size_hint must be in (0, 1]")


@dataclass(frozen=True)
class PositionState:
    """Owned by the caller (the runner or the replay), passed in read-only."""

    side: int = 0
    entry_price: float | None = None
    entry_day: object = None
    bars_held: int = 0              # completed sessions since entry (0 on the entry day itself)
    stop: float | None = None       # the stop currently working at the broker


FLAT = PositionState()


def atr(history: pd.DataFrame, n: int = 14) -> float:
    """Simple mean of the last ``n`` true ranges of the history (needs n+1 rows; NaN otherwise)."""
    if len(history) < n + 1:
        return float("nan")
    h, l, c = (history[k].to_numpy(float)[-(n + 1):] for k in ("high", "low", "close"))
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    return float(tr.mean())


class SwingStrategy(ABC):
    name: str = "base"
    warmup: int = 1                 # completed days needed before a non-flat target is possible

    @abstractmethod
    def target(self, history: pd.DataFrame, state: PositionState) -> TargetPosition: ...

    def params(self) -> dict:
        return {}


def replay_targets(strategy: SwingStrategy, frame: pd.DataFrame) -> tuple[list[TargetPosition], list[PositionState]]:
    """Run ``strategy`` over ``frame`` one completed day at a time. Returns (targets, states-before-decision), one entry per day."""
    targets, states = [], []
    st = FLAT
    for i in range(len(frame)):
        hist = frame.iloc[: i + 1]
        if st.side != 0:                                           # the stop is a resting order: did today's bar take it out?
            low, high = float(frame["low"].iloc[i]), float(frame["high"].iloc[i])
            if (st.side == 1 and low <= st.stop) or (st.side == -1 and high >= st.stop):
                st = FLAT
        states.append(st)
        tp = strategy.target(hist, st)
        targets.append(tp)
        day, close = frame.index[i], float(frame["close"].iloc[i])
        if tp.side == 0:
            st = FLAT
        elif st.side == tp.side:
            st = replace(st, bars_held=st.bars_held + 1, stop=tp.stop)
        else:
            st = PositionState(tp.side, close, day, 0, tp.stop)
    return targets, states


def check_prefix_invariance(strategy_factory, frame: pd.DataFrame, cut_points, *, garbage_seed: int = 0) -> list[str]:
    """Causality test (the repo's prefix-invariance gate on daily bars). Returns a list of violations (empty = causal).

    (a) the decisions for days < k computed on ``frame[:k]`` equal the first k decisions of the full run;
    (b) replacing every bar after k with garbage leaves the first k decisions unchanged.
    ``strategy_factory`` builds a FRESH strategy per run so a strategy cannot smuggle state between runs. A factory that takes one argument is
    handed the frame of that run (so a strategy that secretly holds the whole frame, i.e. a lookahead mutant, is exposed too).
    """
    import inspect
    takes_frame = len(inspect.signature(strategy_factory).parameters) > 0

    def make(fr):
        return strategy_factory(fr) if takes_frame else strategy_factory()

    full, _ = replay_targets(make(frame), frame)
    rng = np.random.default_rng(garbage_seed)
    bad: list[str] = []
    for k in cut_points:
        pre, _ = replay_targets(make(frame.iloc[:k]), frame.iloc[:k])
        if pre != full[:k]:
            bad.append(f"prefix {k}: decisions differ from the full run")
        g = frame.copy()
        n = len(g) - k
        if n > 0:
            junk = np.exp(rng.normal(0, 0.05, n).cumsum()) * float(frame["close"].iloc[k - 1])
            g.iloc[k:, g.columns.get_loc("close")] = junk
            g.iloc[k:, g.columns.get_loc("open")] = junk
            g.iloc[k:, g.columns.get_loc("high")] = junk * 1.01
            g.iloc[k:, g.columns.get_loc("low")] = junk * 0.99
            gar, _ = replay_targets(make(g), g)
            if gar[:k] != full[:k]:
                bad.append(f"cut {k}: decisions changed when later bars were replaced")
    return bad
