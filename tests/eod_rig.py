"""Reusable rig of the T15 tests (and of T10's replay gate): a FakeSwingBroker over synthetic daily bars driven through ``EodPipeline`` on a manual clock.
Synthetic data only. ``build`` makes a fresh set of objects over the same files, which is exactly what a process restart does."""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from datetime import time

import pandas as pd

from tradingharness.clock import day_close_ns
from tradingharness.config import DailySchedule, PortfolioLimits, RiskBudget
from tradingharness.eod import EodPipeline, EodScheduler, EodSettings, EodSymbol
from tradingharness.guard import PortfolioGuard
from tradingharness.ledger import IntentLedger
from tradingharness.sizing import SizingSpec
from tradingharness.stops import StopManager, StopPolicy
from tradingharness.synth import synthetic_daily_bars
from tradingharness.trading_calendar import SwingCalendar
from tests.swing_helpers import Rec, mk

CAL = SwingCalendar()
MIN = 60 * 10**9
SCHEDULE = DailySchedule(time(17, 30), time(9, 30), time(9, 45), "America/New_York", "market_in_window")
# test-only numbers (a 200k paper account so that one-lot minimums do not reject everything); NOT recommendations
BUDGET = RiskBudget(risk_per_trade_pct=1.0, max_total_open_risk_pct=5.0, max_leverage=20.0, margin_buffer_pct=10.0, min_liquidation_distance_pct=5.0,
                    max_positions=1)
LIMITS = PortfolioLimits(max_daily_loss_pct=50.0, max_weekly_loss_pct=60.0, max_drawdown_pct=90.0, max_consecutive_losses=1000, cooldown_days=0,
                         gap_halt_pct=100.0)
SPEC = {"MES": SizingSpec("MES", 5.0, 1200.0, 1100.0, 0.25), "MNQ": SizingSpec("MNQ", 2.0, 1200.0, 1100.0, 0.25)}


def trading_bars(seed, n, start=dt.date(2024, 1, 2), contract="MESH4", start_price=5000.0):
    """``n`` synthetic bars on CME trading days only (weekday holidays removed, as a real data feed would have them)."""
    raw = synthetic_daily_bars(seed, n + 40, start=start, contract=contract, start_price=start_price)
    return [b for b in raw if CAL.is_trading_day(b.day)][:n]


def frame_of(bars) -> pd.DataFrame:
    return pd.DataFrame({"open": [b.open for b in bars], "high": [b.high for b in bars], "low": [b.low for b in bars], "close": [b.close for b in bars],
                         "volume": [b.volume for b in bars]}, index=[b.day for b in bars])


class Rig:
    def __init__(self, tmp_path, bars_by_sym: dict, strategies: dict, *, balance=200_000.0, schedule=SCHEDULE, settings=None, limits=LIMITS, budget=BUDGET,
                 broker_wrap=None, rolls_factory=None, notify=None):
        self.dir = tmp_path
        self.bars = bars_by_sym
        self.frames = {s: frame_of(b) for s, b in bars_by_sym.items()}
        self.strategies, self.schedule, self.settings, self.limits, self.budget = strategies, schedule, settings or EodSettings(), limits, budget
        self.broker = mk(bars_by_sym, start_balance=balance)
        self.clock = self.broker.clock
        self.wrap = broker_wrap or (lambda b: b)
        self.rolls_factory = rolls_factory
        self.audit = Rec()
        self.notes = []
        self.notify = notify or self.notes.append
        self.build()

    def build(self):
        """Fresh objects over the same on-disk state = a process restart (the broker and its clock live on)."""
        b = self.wrap(self.broker)
        self.ledger = IntentLedger(self.dir / "ledger.json")
        self.stops = StopManager(b, self.ledger, StopPolicy(max_unprotected_seconds=1e9), self.clock, self.audit)
        self.guard = PortfolioGuard(self.limits, self.dir / "guard.json", self.clock, audit=self.audit)
        syms = [EodSymbol(r, self.strategies[r], SPEC[r], (lambda d, r=r: self.frames[r].loc[:d])) for r in sorted(self.bars)]
        rolls = self.rolls_factory(b, self.ledger, self.stops) if self.rolls_factory else None
        self.pipe = EodPipeline(broker=b, ledger=self.ledger, stops=self.stops, guard=self.guard, calendar=CAL, schedule=self.schedule, budget=self.budget,
                                symbols=syms, clock=self.clock, settings=self.settings, rolls=rolls, audit=self.audit, notify=self.notify)
        self.sched = EodScheduler(self.pipe)
        return self.pipe

    def times(self, day):
        s = self.schedule
        return CAL.day_times(day, s.decision_time, s.order_window_start, s.order_window_end, s.tz, self.settings.early_close_policy)

    def bar(self, day):
        """The day's bar completes at the broker (events stay queued for the pipeline)."""
        self.broker.advance_to(day_close_ns(day), deliver=False)

    def at(self, ns):
        self.clock.advance_to(ns)

    def tick_times(self, day, coarse=30):
        """Every instant a runner might tick between the decision time and the end of the order window: coarse before the window, every minute inside."""
        t = self.times(day)
        out, x = [], t.decision_ns
        while x < t.window_start_ns - 2 * MIN:
            out.append(x)
            x += coarse * MIN
        x = t.window_start_ns - 2 * MIN
        while x <= t.window_end_ns + MIN:
            out.append(x)
            x += MIN
        return out

    def cycle(self, day, ticks=None, restart_at=None):
        """Bar completes, then ticks until the window is over. ``restart_at``: index of the tick before which all objects are rebuilt."""
        self.bar(day)
        reps = []
        for k, ns in enumerate(ticks if ticks is not None else self.tick_times(day)):
            if restart_at is not None and k == restart_at:
                self.build()
            if ns > self.clock.now_ns():
                self.at(ns)
            reps.append(self.pipe.run_once(day))
        return reps

    def snap(self):
        return json.dumps(self.broker.snapshot(), sort_keys=True)

    def n_orders(self):
        return len(self.broker.inner._orders)
