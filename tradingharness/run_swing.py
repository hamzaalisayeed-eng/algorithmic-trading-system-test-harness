"""Swing runner process (T17, plan 3.9/4): composition root, ONE process per account, heartbeat, state persistence, planned restart.

    python -m tradingharness.run_swing --fake-demo [--days 20] [--workdir DIR] [--seed 5]      # 20 simulated days against the fake world, no network
    python -m tradingharness.run_swing --config bot.toml                                       # real world: NOT wired (see below)

What it composes (all from the T1-T16/T19 modules, nothing re-implemented): strict config -> recorder (audit, journal, equity ledger, report, heartbeat,
notifier as a pure observer) -> intent ledger -> portfolio guard -> stop manager -> EOD pipeline + scheduler. Each ``tick()``: heartbeat, graceful STOP
request (exit 0, no order is cancelled: all durable state is already on disk and the broker keeps its orders), ``guard.enforce`` (KILL files and hard latches end in a verified flatten), naked-position halt, scheduler tick (decide, order window, stops), journal
bookkeeping, end-of-day mark and report once per completed session, planned restart. All durable state is in files (ledger, guard, journal, runner state),
so a new process over the same directory continues exactly where the old one stopped.

Exit codes are the unchanged ``tradingharness.live`` contract (the launcher's ``classify_exit`` reads them): 0 clean stop, 1 crash (restarted with backoff), 2 config
error, 10 kill switch, 11 guard halt, 12 start-up check failed, 13 unverified flatten, 14 safety stop (position without protection and ``on_naked=HALT``),
20 planned restart. Human exits write the HALTED marker (``tradingharness.live.control``) so the launcher does not restart them.
Account label policy: a ``live`` label is refused unless ``allow_live``, the confirm id AND the gate file the USER creates by hand exist (config load and
start-up check ``live_gate_file``); this module never creates that file. ``mode = "shadow"`` computes decisions and journals them but sends NO order.
The real broker is NOT wired here: first real-API contact is the user's gate G3 (plan 3.13); ``main`` without ``--fake-demo`` refuses with exit 2.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import signal
import sys
import tempfile
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from tradingharness.live import EXIT_CONFIG, EXIT_FLATTEN_FAILED, EXIT_KILLED, EXIT_OK, EXIT_PLANNED_RESTART, EXIT_RULE_HALT, EXIT_SAFETY, EXIT_STARTUP
from tradingharness.live.config import bot_dir
from tradingharness.live.control import AccountLock, KillSwitch, LockHeld, StatusFile, clear_stop, read_json, stop_requested, write_halt_marker, write_json_atomic
from tradingharness.orders import BrokerDisconnected
from tradingharness.clock import NS_PER_S, ManualClock, day_close_ns
from tradingharness.config import SwingBotConfig, SwingConfigError, parse_swing_config
from tradingharness.eod import EodPipeline, EodScheduler, EodSettings, EodSymbol
from tradingharness.fake_broker import FakeBrokerConfig, FakeSwingBroker
from tradingharness.guard import LatchState, enforce
from tradingharness.ledger import IntentLedger
from tradingharness.recorder import SwingRecorder
from tradingharness.roll import RollManager, RollRule
from tradingharness.sizing import SizingSpec
from tradingharness.startup import StartupContext, config_digest, run_startup
from tradingharness.stops import StopManager, StopPolicy
from tradingharness.strategy import PositionState, SwingStrategy, TargetPosition
from tradingharness.synth import synthetic_daily_bars
from tradingharness.trading_calendar import SwingCalendar

__all__ = ["SwingRunner", "ShadowBroker", "DemoFixture", "demo_config", "run_demo", "build_real_broker", "gate_path_for", "RealBrokerRefused", "main"]


class ShadowBroker:
    """``mode = "shadow"``: every read goes to the real broker object, every WRITE is swallowed and audited. The pipeline decides and journals; nothing is sent."""

    _WRITES = ("submit", "cancel", "cancel_all", "modify", "flatten", "place_protective_stop", "link_oca")

    def __init__(self, inner, audit=None) -> None:
        self._inner, self._audit = inner, audit
        self.suppressed: list = []

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name in self._WRITES:
            def blocked(*a, **k):
                self.suppressed.append(name)
                if self._audit is not None:
                    self._audit.write("shadow_blocked", call=name)
                return None
            return blocked
        return attr


class SwingRunner:
    def __init__(self, cfg: SwingBotConfig, broker, clock, symbols: list, *, workdir, state_dir=None, calendar: Optional[SwingCalendar] = None,
                 notifier=None, settings: Optional[EodSettings] = None, restart_after_days: int = 0, step: Optional[Callable] = None,
                 reconnect: Optional[Callable] = None, fee_loader: Optional[Callable] = None, start_balance: Optional[float] = None,
                 on_stop_policy: str = "RESTORE", max_unprotected_seconds: float = 300.0, free_mb_fn=None, margin_buffer_pct: Optional[float] = None,
                 rolls_factory: Optional[Callable] = None, close_fn: Optional[Callable] = None) -> None:
        self.cfg, self.clock = cfg, clock
        self.state_dir = Path(state_dir if state_dir is not None else cfg.state_dir)
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.calendar = calendar or SwingCalendar()
        self.symbols = list(symbols)
        self.restart_after_days = int(restart_after_days)
        self.step = step or (lambda: None)
        self.reconnect = reconnect
        self.fee_loader = fee_loader
        self.free_mb_fn = free_mb_fn
        self.close_fn = close_fn                              # (symbol, day) -> close or None: marks held contracts that are not a configured symbol (a rolled-into month)
        self._stop_flag = False
        self._marks_this_run = 0
        self.exit_code: Optional[int] = None
        self.exit_reason = ""
        self.state_path = self.workdir / "runner_state.json"
        self.state = read_json(self.state_path) or {}
        mult = {s.traded: s.sizing.multiplier for s in self.symbols}
        bal = self.state.get("start_balance")
        if bal is None:
            bal = float(start_balance if start_balance is not None else broker.account_state().equity)
            self.state["start_balance"] = bal
            self._save_state()
        self.recorder = SwingRecorder(self.workdir, bot_name=cfg.name, start_balance=bal, multiplier_of=lambda s: mult.get(s) or next((x.sizing.multiplier for x in self.symbols if s.startswith(x.root)), 1.0), now_ns=clock.now_ns,
                                      notifier=notifier, margin_buffer_pct=margin_buffer_pct if margin_buffer_pct is not None else cfg.risk.margin_buffer_pct,
                                      notes=(f"label {cfg.account_label}, mode {cfg.mode}",))
        self.raw_broker = broker
        self.broker = broker if cfg.mode == "live" else ShadowBroker(broker, self.recorder.audit)
        self.ledger = IntentLedger(self.workdir / "ledger.json")
        self.stops = StopManager(self.broker, self.ledger, StopPolicy(max_unprotected_seconds=max_unprotected_seconds, on_naked=on_stop_policy), clock,
                                 self.recorder.audit)
        from tradingharness.guard import PortfolioGuard
        self.guard = PortfolioGuard(cfg.portfolio, self.workdir / "guard.json", clock, state_dir=self.state_dir, name=cfg.name, audit=self.recorder.audit)
        self.rolls = None if rolls_factory is None else rolls_factory(self.broker, self.ledger, self.stops, clock, self.recorder.audit)     # T11 manager, wired
        self.pipeline = EodPipeline(broker=self.broker, ledger=self.ledger, stops=self.stops, guard=self.guard, calendar=self.calendar, schedule=cfg.schedule,
                                    budget=cfg.risk, symbols=self.symbols, clock=clock, settings=settings or EodSettings(), rolls=self.rolls, audit=self.recorder.audit,
                                    notify=lambda text: self.recorder.audit.write("eod_note", text=text))
        orig = self.pipeline.on_events

        def routed(events):                                   # the pipeline is the single consumer of broker events: the recorder sees them first
            events = list(events)
            for ev in events:
                self.recorder.on_event(ev)
            return orig(events)
        self.pipeline.on_events = routed
        self.sched = EodScheduler(self.pipeline)
        self.kill = KillSwitch(self.state_dir, cfg.name)
        self.status = StatusFile(self.state_dir, cfg.name)
        self.lock = AccountLock(self.state_dir, zlib.crc32(cfg.account_id.encode()) % 10**9)

    # ------------------------------------------------------------------ small helpers
    def _save_state(self) -> None:
        write_json_atomic(self.state_path, self.state)

    def request_stop(self) -> None:
        """Graceful stop (SIGTERM / launcher): finish the current tick, leave protective stops, exit 0. Everything durable is already on disk."""
        self._stop_flag = True

    def _last_bar_day(self):
        s = self.symbols[0]
        h = s.history_fn(self._latest_session(self.clock.now_ns()) or _dt.date.max)
        return None if len(h) == 0 else h.index[-1]

    def _latest_session(self, now_ns: int):
        d = _dt.datetime.fromtimestamp(now_ns / NS_PER_S, tz=_dt.timezone.utc).date() + _dt.timedelta(days=1)
        for _ in range(14):
            d -= _dt.timedelta(days=1)
            if self.calendar.is_trading_day(d) and self.calendar.close_ns(d) <= now_ns:
                return d
        return None

    def _finish(self, code: int, reason: str) -> int:
        self.exit_code, self.exit_reason = code, reason
        self.recorder.audit.write("runner_exit", code=code, reason=reason)
        if code in (EXIT_KILLED, EXIT_RULE_HALT, EXIT_STARTUP, EXIT_FLATTEN_FAILED, EXIT_SAFETY, EXIT_CONFIG):
            write_halt_marker(self.state_dir, self.cfg.name, code, reason, self.clock.now_ns())
        self.recorder.heartbeat(f"exit_{code}")
        self.status.write({"state": "exited", "code": code, "reason": reason, "ts_ns": self.clock.now_ns()})
        self.recorder.close()
        try:
            self.lock.release()
        except Exception:                                    # noqa: BLE001
            pass
        return code

    # ------------------------------------------------------------------ start-up
    def start(self) -> Optional[int]:
        """None = running; an int = the exit code of a refused start."""
        try:
            self.lock.acquire()
        except LockHeld as e:
            return self._finish(EXIT_STARTUP, f"account lock: {e}")
        self.guard.reassert_controls()
        pin_path = self.workdir / "config_digest.json"
        pinned = (read_json(pin_path) or {}).get("digest")
        ctx = StartupContext(cfg=self.cfg, broker=self.raw_broker, ledger=self.ledger, stops=StopManager(self.raw_broker, self.ledger, self.stops.policy, self.clock,
                                                                                                           self.recorder.audit),
                             calendar=self.calendar, now_ns=self.clock.now_ns, state_dir=self.state_dir, last_bar_day=self._last_bar_day, pinned_digest=pinned,
                             fee_loader=self.fee_loader, margin_buffer_pct=0.0, audit=self.recorder.audit,
                             **({"free_mb_fn": self.free_mb_fn} if self.free_mb_fn else {}))
        rep = run_startup(ctx)
        for line in rep.lines():
            self.recorder.audit.write("startup_check", line=line)
        if not rep.ok:
            self.recorder.notifier.send(__import__("tradingharness.notifier", fromlist=["msg_gateway"]).msg_gateway(False, "start-up refused: " + "; ".join(r.name for r in rep.failures)),
                                        self.clock.now_ns())
            return self._finish(EXIT_STARTUP, "start-up refused: " + "; ".join(r.line() for r in rep.failures))
        if pinned is None:
            write_json_atomic(pin_path, {"digest": config_digest(self.cfg)})
        self.recorder.heartbeat("started")
        self.status.write({"state": "running", "ts_ns": self.clock.now_ns(), "mode": self.cfg.mode, "label": self.cfg.account_label})
        return None

    # ------------------------------------------------------------------ one pass
    def tick(self) -> Optional[int]:
        """One supervised pass. Returns an exit code when the process must end, else None."""
        now = self.clock.now_ns()
        self.recorder.heartbeat("tick")
        if self._stop_flag or stop_requested(self.state_dir, self.cfg.name):
            clear_stop(self.state_dir, self.cfg.name)          # nothing is cancelled: working orders and stops stay at the broker, the next process reconciles
            return self._finish(EXIT_OK, "stop requested")
        res = enforce(self.kill, self.guard, self.raw_broker, step=self.step, reconnect=self.reconnect, audit=self.recorder.audit)
        if res is not None:
            self.recorder.guard_latch(self.guard.latched.name, res.reason)
            code = EXIT_RULE_HALT if (res.exit_code == EXIT_KILLED and self.guard.latched is LatchState.FLATTEN_AND_HALT) else res.exit_code   # the guard wrote its own KILL file
            return self._finish(code, f"control plane: {res.reason or 'kill'} (verified={res.verified}, tries={res.tries})")
        reports = self.sched.tick()
        self._journal(reports)
        if getattr(self.stops, "halted", False):
            return self._finish(EXIT_SAFETY, f"unprotected position: {getattr(self.stops, 'halt_reason', '')}")
        self._end_of_day(now)
        self.status.write({"state": "running", "ts_ns": now, "last_mark": self.state.get("last_mark"), "latch": self.guard.latched.name})
        if self.restart_after_days and self._marks_this_run >= self.restart_after_days:
            return self._finish(EXIT_PLANNED_RESTART, f"planned restart after {self._marks_this_run} session(s)")
        return None

    def _journal(self, reports) -> None:
        done = set(self.state.get("journaled", []))
        for rep in reports:
            by_sym = {s.traded: s for s in self.symbols}
            for d in rep.decisions:
                key = d.get("order_id") or ""
                if d["action"] not in ("enter", "exit") or key in done or key not in rep.orders and self.pipeline.broker.get_order(key) is None:
                    continue
                if d["action"] == "enter":
                    self.recorder.journal.intend(d["symbol"], strategy=d.get("strategy", ""), side=d["side"], qty=d["qty"], intended_entry=d["ref_price"],
                                                 stop=d["stop"], signal_day=rep.day.isoformat(), snapshot={"ref_price": d["ref_price"], "reason": d["reason"]},
                                                 now_ns=self.clock.now_ns(), predicted_entry=d["ref_price"])
                else:
                    self.recorder.journal.expect_exit(d["symbol"], "signal")
                done.add(key)
        self.state["journaled"] = sorted(done)
        self._save_state()

    def _end_of_day(self, now: int) -> None:
        day = self._latest_session(now)
        last = self.state.get("last_mark")
        if day is None or (last is not None and day.isoformat() <= last):
            return
        try:
            self.pipeline.housekeeping()                                   # book the fills of the completed session first
            closes = {s.traded: float(s.history_fn(day)["close"].iloc[-1]) for s in self.symbols}
            if self.close_fn is not None:
                for sym in self.raw_broker.server_positions():
                    if sym not in closes:
                        c = self.close_fn(sym, day)
                        if c is None:
                            raise ValueError(f"no close for held contract {sym}")
                        closes[sym] = float(c)
            if any(s.history_fn(day).index[-1] != day for s in self.symbols):
                raise ValueError("no bar for the session")
            eq = self.raw_broker.account_state().equity
            margin = self.raw_broker.margin_snapshot()
            self.recorder.end_of_day(day, now, closes, eq, margin)
        except (BrokerDisconnected, ValueError, KeyError, IndexError) as e:      # retried on the next tick; the pipeline does not depend on it
            self.recorder.audit.write("mark_deferred", day=day.isoformat(), reason=str(e))
            return
        self.state["last_mark"] = day.isoformat()
        self._marks_this_run += 1
        self._save_state()

    def run_forever(self, sleep: Callable[[float], None], poll_s: float = 30.0) -> int:
        """Real-time loop (the demo and the tests call ``tick`` directly). SIGTERM/SIGINT request a graceful stop."""
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, lambda *_: self.request_stop())
            except (ValueError, OSError):
                pass
        rc = self.start()
        while rc is None:
            try:
                rc = self.tick()
            except BrokerDisconnected:
                rc = None
            if rc is None:
                sleep(poll_s)
        return rc


# ---------------------------------------------------------------------------------------------------------------------- the fake world
class DemoFixture(SwingStrategy):
    """PLUMBING FIXTURE, NOT AN EDGE: buy after a down close, sell after 2 sessions, 3% server-side stop. Only here so that 20 simulated days have trades."""
    name = "demo_plumbing"
    warmup = 3

    def target(self, history, state: PositionState) -> TargetPosition:
        if len(history) < 3:
            return TargetPosition(0)
        c, p = float(history["close"].iloc[-1]), float(history["close"].iloc[-2])
        if state.side == 1:
            return TargetPosition(0) if state.bars_held >= 2 else TargetPosition(1, state.stop if state.stop else round(c * 0.97, 2))
        return TargetPosition(1, round(c * 0.97, 2)) if c < p else TargetPosition(0)


class RollHoldFixture(SwingStrategy):
    """PLUMBING FIXTURE, NOT AN EDGE (roll demo): go long once on the first decision day and hold, with the stop it entered with. Uses only ``len(history)``."""
    name = "demo_roll_hold"
    warmup = 3

    def __init__(self, enter_at_len: int) -> None:
        self.enter_at_len = enter_at_len

    def target(self, history, state: PositionState) -> TargetPosition:
        if state.side == 1:
            return TargetPosition(1, state.stop)
        return TargetPosition(1, round(float(history["close"].iloc[-1]) * 0.97, 2)) if len(history) == self.enter_at_len else TargetPosition(0)


class _DemoFees:
    fully_verified = True                                                      # TEST STUB for the fake world only; the real profile is UNVERIFIED (T5)


def demo_config(workdir, name: str = "swing_demo", mode: str = "live") -> SwingBotConfig:
    return parse_swing_config({
        "bot": {"name": name, "account_id": "DEMO-FAKE-0001", "account_label": "paper", "mode": mode, "symbols": ["MES"], "fee_profile": "example_fee_profile",
                "state_dir": str(Path(workdir) / "state")},
        "risk": {"risk_per_trade_pct": 1.0, "max_total_open_risk_pct": 5.0, "max_leverage": 20.0, "margin_buffer_pct": 10.0, "min_liquidation_distance_pct": 5.0,
                 "max_positions": 1},
        "portfolio": {"max_daily_loss_pct": 50.0, "max_weekly_loss_pct": 60.0, "max_drawdown_pct": 90.0, "max_consecutive_losses": 1000, "cooldown_days": 0,
                      "gap_halt_pct": 100.0},
        "schedule": {"decision_time": "17:30", "order_window_start": "09:30", "order_window_end": "09:45", "tz": "America/New_York",
                     "order_style": "market_in_window"}})


@dataclass
class DemoResult:
    exit_codes: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    fills: int = 0
    stop_fills: int = 0
    gap_fills: int = 0
    restarts: int = 0
    interrupts: int = 0
    naked_marks: int = 0
    n_days: int = 0
    workdir: str = ""
    snapshot: str = ""
    ok: bool = False
    # the live objects after the run, for post-run scenario checks (T20): the last runner, the fake broker and clock, and a factory for a NEW process over the same files
    runner: object = field(default=None, repr=False)
    broker: object = field(default=None, repr=False)
    clock: object = field(default=None, repr=False)
    make: object = field(default=None, repr=False)
    crashes: int = 0


def run_demo(workdir, days: int = 20, seed: int = 5, faults: bool = True, restart_after_days: int = 8, notifier=None, balance: float = 200_000.0,
             mode: str = "live", interrupt_at_tick: Optional[int] = None, between_ticks: Optional[Callable] = None, cfg_edit: Optional[Callable] = None,
             real_fees: bool = False, roll: bool = False, start: Optional[_dt.date] = None, crash_at_tick: Optional[int] = None) -> DemoResult:
    """``days`` simulated sessions through the REAL runner, pipeline, stop manager, guard and recorder over the fake broker. Faults (when on): a disconnect over
    one close, a -4% gap, and a planned restart (exit 20, new objects over the same files) every ``restart_after_days`` sessions. ``interrupt_at_tick``: a
    graceful stop request (what SIGTERM does) before that tick; the exit-0 process is replaced by a new one over the same files. ``between_ticks(runner, k)`` is a
    test hook. Synthetic data only. ``roll=True``: the traded symbol is a DATED contract (``MESH4``) that expires inside the run; the T11 roll manager is wired
    into the runner and a long position entered on the first decision day is rolled into ``MESM4`` (open new, stop moved by the observed basis, close old)."""
    if roll:
        from tradingharness import instruments as _I
        names = ("MESH4", "MESM4")
        saved = {n: _I.INSTRUMENTS.get(n) for n in names}
        for n in names:
            _I.INSTRUMENTS[n] = _I.INSTRUMENTS["MES"]                  # the fake looks instruments up by root: register the month symbols for the length of this call
        try:
            return _run_demo(workdir, days, seed, faults, restart_after_days, notifier, balance, mode, interrupt_at_tick, between_ticks, cfg_edit, real_fees, True,
                             start or _dt.date(2024, 2, 12), crash_at_tick)
        finally:
            for n, v in saved.items():
                if v is None:
                    _I.INSTRUMENTS.pop(n, None)
                else:
                    _I.INSTRUMENTS[n] = v
    return _run_demo(workdir, days, seed, faults, restart_after_days, notifier, balance, mode, interrupt_at_tick, between_ticks, cfg_edit, real_fees, False, start, crash_at_tick)


def _run_demo(workdir, days, seed, faults, restart_after_days, notifier, balance, mode, interrupt_at_tick, between_ticks, cfg_edit, real_fees, roll, start, crash_at_tick=None) -> DemoResult:
    wd = Path(workdir)
    cal = SwingCalendar()
    cfg = demo_config(wd, mode=mode)
    if cfg_edit is not None:
        cfg = cfg_edit(cfg)
    warm = 12
    old_sym, new_sym = ("MESH4", "MESM4") if roll else ("MES", "")
    raw = synthetic_daily_bars(seed, days + warm + 40, daily_vol=0.012, **({"start": start, "contract": old_sym} if start else {}))
    bars = [b for b in raw if cal.is_trading_day(b.day)][: days + warm]
    bars_by = {old_sym: bars}
    if roll:                                                                          # the next month trades 0.2% above the old one (a fixed basis)
        q4 = lambda x: round(x * 1.002 * 4) / 4                                      # noqa: E731
        bars_by[new_sym] = [replace(b, open=q4(b.open), high=q4(b.high), low=q4(b.low), close=q4(b.close), settle=q4(b.close), contract=new_sym) for b in bars]
    spec = SizingSpec("MES", 5.0, 1200.0, 1100.0, 0.25)
    clock = ManualClock(day_close_ns(bars[0].day) - 30 * 3600 * NS_PER_S)
    broker = FakeSwingBroker(bars_by, FakeBrokerConfig(start_balance=balance, account_label=cfg.account_label), clock)
    broker.advance_to(day_close_ns(bars[warm - 1].day), deliver=False)           # warm-up history: processed, no decisions
    clock.advance_to(day_close_ns(bars[warm - 1].day) + 3600 * NS_PER_S)
    res = DemoResult(workdir=str(wd), n_days=days)

    def history(d):                                                                   # the broker's own processed bars (they carry the injected gap)
        pb = [b for b in broker.processed_bars(old_sym) if b.day <= d]
        return pd.DataFrame({"open": [b.open for b in pb], "high": [b.high for b in pb], "low": [b.low for b in pb], "close": [b.close for b in pb],
                             "volume": [b.volume for b in pb]}, index=[b.day for b in pb])

    def make():
        syms = [EodSymbol("MES", RollHoldFixture(warm + 1) if roll else DemoFixture(), spec, history, symbol=old_sym if roll else "")]
        extra = {} if not roll else {
            "rolls_factory": lambda b, led, st, clk, aud: RollManager(b, led, st, RollRule(days_before_expiry=5, hard_days_before_expiry=2), clk, aud),
            "close_fn": lambda sym, d: next((x.close for x in broker.processed_bars(sym) if x.day == d), None)}
        return SwingRunner(cfg, broker, clock, syms, workdir=wd / "work", state_dir=wd / "state", calendar=cal, notifier=notifier,
                           restart_after_days=restart_after_days if faults else 0, fee_loader=None if real_fees else (lambda n: _DemoFees()), start_balance=balance,
                           free_mb_fn=lambda p: 10_000.0, step=lambda: broker.advance_to(clock.now_ns() + 24 * 3600 * NS_PER_S), **extra)

    def finish(runner):
        res.rows = [{"day": r.day, "journal_equity": r.journal_equity, "broker_equity": r.broker_equity, "diff_cents": r.diff_cents, "n_open": r.n_open}
                    for r in runner.recorder.ledger.rows]
        res.fills = len(broker.inner.fills)
        res.stop_fills = sum(1 for f in broker.inner.fills if f.reason == "stop")
        res.gap_fills = sum(1 for f in broker.inner.fills if f.reason == "gap_stop")
        res.snapshot = json.dumps(broker.snapshot(), sort_keys=True)
        res.runner, res.broker, res.clock, res.make = runner, broker, clock, make
        return res

    runner = make()
    rc = runner.start()
    if rc is not None:
        res.exit_codes.append(rc)
        return finish(runner)
    sched = cfg.schedule
    n_tick = 0
    for k in range(warm, warm + days):
        d = bars[k].day
        broker.advance_to(day_close_ns(d), deliver=False)
        if faults and k == warm + 6:
            broker.disconnect_for(2 * 3600)                                           # down over the close, back before the order window
        if faults and k == warm + 10:
            broker.inject_gap(old_sym, -0.04)
        t = cal.day_times(d, sched.decision_time, sched.order_window_start, sched.order_window_end, sched.tz) if k < warm + days - 1 else None
        ticks = [day_close_ns(d) + 60 * NS_PER_S] + ([] if t is None else [t.decision_ns, t.window_start_ns, t.window_end_ns])
        for ns in ticks:
            if ns > clock.now_ns():
                broker.advance_to(ns, deliver=False)
            if interrupt_at_tick is not None and n_tick == interrupt_at_tick:
                runner.request_stop()
            if crash_at_tick is not None and n_tick == crash_at_tick:                  # a hard crash: no graceful exit, nothing flushed; the OS frees the account lock
                runner.lock.release()
                res.crashes += 1
                runner = make()
                rc = runner.start()
                if rc is not None:
                    res.exit_codes.append(rc)
                    return finish(runner)
            if between_ticks is not None:
                between_ticks(runner, n_tick)
            n_tick += 1
            rc = runner.tick()
            if rc is None:
                continue
            res.exit_codes.append(rc)
            if rc not in (EXIT_PLANNED_RESTART, EXIT_OK):
                return finish(runner)
            res.restarts += rc == EXIT_PLANNED_RESTART
            res.interrupts += rc == EXIT_OK
            runner = make()                                                           # what the launcher does on exit 20 (and what a supervisor does after SIGTERM)
            rc = runner.start()
            if rc is not None:
                res.exit_codes.append(rc)
                return finish(runner)
        if runner.stops.naked_positions():
            covered = any(EodPipeline._exit_pending(o, p) for o in runner.raw_broker.server_open_orders() for p in runner.raw_broker.server_positions())
            res.naked_marks += 0 if covered else 1
    finish(runner)
    runner.request_stop()
    res.exit_codes.append(runner.tick())
    res.ok = (res.naked_marks == 0 and len(res.rows) >= days - 1 and all(r["diff_cents"] == 0 for r in res.rows) and res.exit_codes[-1] == EXIT_OK)
    return res


# ---------------------------------------------------------------------------------------------------------------------- real broker (gated)
PAPER_GATE_NAME = "GATE_G3_PAPER_OK"


class RealBrokerRefused(RuntimeError):
    """The real-broker composition was refused (gate file missing). Nothing was imported, built or opened."""


def gate_path_for(cfg: SwingBotConfig) -> Path:
    """The file the USER creates by hand to allow real-API contact: gate G4 (``live_gate_file``) for the ``live`` label, gate G3 (``<state_dir>/GATE_G3_PAPER_OK``)
    for the ``paper`` label. No code in this repository creates either."""
    return Path(cfg.live_gate_file) if cfg.account_label == "live" else Path(cfg.state_dir) / PAPER_GATE_NAME


def build_real_broker(cfg: SwingBotConfig, *, host: str, port: int, client_id: int, clock=None, transport_factory: Optional[Callable] = None, audit=None):
    """Build (NOT connect) the IBKR adapter for a real account, ONLY when the user's gate file for this label exists. ``transport_factory`` defaults to
    ``make_real_transport`` (lazy library import; raises ``IbkrLibraryMissing`` with a clear message when the library is absent); tests pass a fake transport.
    No socket is opened here: ``IbkrBroker.connect()`` is the first contact and belongs to the user-run gate scripts."""
    gate = gate_path_for(cfg)
    if not gate.is_file():
        raise RealBrokerRefused(f"refused: the gate file {str(gate)!r} does not exist. Only the USER creates it, after approving gate "
                                f"{'G4 (live)' if cfg.account_label == 'live' else 'G3 (paper)'} in the live-ready checklist.")
    from tradingharness.brokers.ibkr import IbkrBroker, IbkrConfig, make_real_transport
    from tradingharness.clock import SystemClock
    ib_cfg = IbkrConfig(host=host, port=int(port), client_id=int(client_id), account_id=cfg.account_id, account_label=cfg.account_label, allow_live=cfg.allow_live,
                        expected_live_account_id=cfg.live_confirm_account_id)
    transport = (transport_factory or make_real_transport)(ib_cfg)
    return IbkrBroker(ib_cfg, transport, clock or SystemClock(), audit=audit)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="run_swing", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--fake-demo", action="store_true")
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--seed", type=int, default=5)
    ap.add_argument("--workdir")
    ap.add_argument("--ib-host")
    ap.add_argument("--ib-port", type=int)
    ap.add_argument("--ib-client-id", type=int)
    a = ap.parse_args(argv)
    if a.fake_demo:
        wd = a.workdir or tempfile.mkdtemp(prefix="swing_demo_")
        r = run_demo(wd, a.days, a.seed)
        print(json.dumps({"ok": r.ok, "exit_codes": r.exit_codes, "days": r.n_days, "marks": len(r.rows), "fills": r.fills, "stop_fills": r.stop_fills,
                          "gap_fills": r.gap_fills, "restarts": r.restarts, "naked_marks": r.naked_marks, "workdir": r.workdir}, sort_keys=True))
        return EXIT_OK if r.ok else 1
    if not a.config:
        print("run_swing: --config or --fake-demo is required", file=sys.stderr)
        return EXIT_CONFIG
    try:
        from tradingharness.config import load_swing_config
        cfg = load_swing_config(a.config)                    # refuses a live label without allow_live, confirm id and the user-created gate file
    except (SwingConfigError, OSError) as e:
        print(f"run_swing: configuration error: {e}", file=sys.stderr)
        return EXIT_CONFIG
    gate = gate_path_for(cfg)
    if not gate.is_file():
        print(f"run_swing: config {cfg.name!r} ({cfg.account_label}/{cfg.mode}) is valid, but real-broker contact is refused: the user-created gate file "
              f"{str(gate)!r} does not exist (gate {'G4' if cfg.account_label == 'live' else 'G3'} of the live-ready checklist). Use --fake-demo.", file=sys.stderr)
        return EXIT_CONFIG
    if a.ib_host is None or a.ib_port is None or a.ib_client_id is None:
        print("run_swing: --ib-host, --ib-port and --ib-client-id are required (no default connection is assumed)", file=sys.stderr)
        return EXIT_CONFIG
    try:
        build_real_broker(cfg, host=a.ib_host, port=a.ib_port, client_id=a.ib_client_id)
    except Exception as e:                                                                      # noqa: BLE001 - IbkrLibraryMissing / IbkrError: print, exit 2
        print(f"run_swing: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_CONFIG
    print("run_swing: the real broker adapter was built (not connected), but no strategy is configured for a real run (none exists yet): nothing was started.",
          file=sys.stderr)
    return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
