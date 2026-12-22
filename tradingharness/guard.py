"""Portfolio guard and persistent kill latch (plan 3.8, task T14).

An account-level breaker that does not depend on the strategy and survives restarts. Limits are PROTECTIVE bounds chosen by the user (decision D5),
not tuned parameters (the project's own B2 finding: a daily/weekly halt tuned in sample did not confirm out of sample).

Latch states (``LatchState``) and what sets them (all in percent of net liquidation):

=============================  ====================================================  ==========================================
trigger                        latch                                                 release
=============================  ====================================================  ==========================================
daily loss >= max_daily        NO_NEW_ENTRIES                                        automatic at the next UTC day
weekly loss >= max_weekly      NO_NEW_ENTRIES                                        automatic at the next ISO week (Monday)
consecutive losing trades      NO_NEW_ENTRIES                                        ``cooldown_days`` later (0 = manual release)
overnight gap >= gap_halt      NO_NEW_ENTRIES                                        ``max(cooldown_days, 1)`` days later
drawdown from high-water       FLATTEN_AND_HALT (KILL file with flatten + HALTED)     manual ``release`` only
tampered / unreadable state    FLATTEN_AND_HALT                                       manual ``release`` only
=============================  ====================================================  ==========================================

A latch only escalates by itself; it never weakens except by its own expiry (soft latches) or an explicit ``release``. The guard blocks ENTRIES
only: a reduce-only order, or any order that reduces the current position, is always allowed, and stops are never touched.

State file: JSON written atomically, carrying the SHA-256 of the limits (``limits_digest``) and an integrity hash over the whole content. This
protects against accidental or casual edits (clearing a latch by hand makes the hash fail and the guard comes up HALTED); it is not a defence
against someone who deliberately recomputes the hash. Loosening any limit in the config against an existing state is refused
(``LimitsChanged``); tightening re-pins. The hard latch also writes the per-bot KILL file (flatten) and the HALTED marker of
``tradingharness/live/control.py`` (exit code ``EXIT_RULE_HALT``, never restarted by the launcher); deleting those files does not clear the latch
(``reassert_controls`` rewrites them at start-up).
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from tradingharness.live import EXIT_FLATTEN_FAILED, EXIT_KILLED, EXIT_RULE_HALT
from tradingharness.live.control import KillSwitch, read_json, write_halt_marker, write_json_atomic, write_kill
from tradingharness.orders import BrokerDisconnected, OrderRequest
from tradingharness.clock import NS_PER_S
from tradingharness.config import PortfolioLimits

__all__ = ["LatchState", "GuardDecision", "GuardAction", "PortfolioGuard", "LimitsChanged", "FlattenResult", "run_kill_flatten", "enforce", "limits_digest"]


class LatchState(str, Enum):
    NONE = "NONE"
    NO_NEW_ENTRIES = "NO_NEW_ENTRIES"
    FLATTEN_AND_HALT = "FLATTEN_AND_HALT"


_RANK = {LatchState.NONE: 0, LatchState.NO_NEW_ENTRIES: 1, LatchState.FLATTEN_AND_HALT: 2}
_SALT = "tradingharness-swing-guard-v1"


class LimitsChanged(RuntimeError):
    """The configured limits are looser than the ones pinned in the guard state (or the mix is not strictly tighter-or-equal)."""


def limits_digest(limits: PortfolioLimits) -> str:
    return hashlib.sha256(json.dumps(asdict(limits), sort_keys=True).encode()).hexdigest()


def _tighter_or_equal(old: dict, new: PortfolioLimits) -> bool:
    n = asdict(new)
    for k in ("max_daily_loss_pct", "max_weekly_loss_pct", "max_drawdown_pct", "max_consecutive_losses", "gap_halt_pct"):
        if n[k] > old[k]:
            return False
    return n["cooldown_days"] >= old["cooldown_days"]


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str = ""


@dataclass(frozen=True)
class GuardAction:
    kind: str          # "latch" | "flatten" | "halt" | "release" | "expire"
    state: str
    reason: str


def _date(ts_ns: int) -> _dt.date:
    return _dt.datetime.fromtimestamp(ts_ns / NS_PER_S, tz=_dt.timezone.utc).date()


def _week_key(d: _dt.date) -> str:
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _next_monday(d: _dt.date) -> _dt.date:
    return d + _dt.timedelta(days=7 - d.weekday())


class PortfolioGuard:
    def __init__(self, limits: PortfolioLimits, state_path, clock, *, state_dir=None, name: Optional[str] = None, audit=None,
                 notify: Optional[Callable] = None) -> None:
        self.limits, self.clock, self.audit, self.notify = limits, clock, audit, notify
        self.path = Path(state_path)
        self.state_dir, self.name = state_dir, name
        self._digest = limits_digest(limits)
        self._s = self._fresh()
        if self.path.exists():
            self._load()
        else:
            self._save()

    # ------------------------------------------------------------------ persistence
    def _fresh(self) -> dict:
        return {"version": 1, "limits_digest": self._digest, "limits": asdict(self.limits), "hwm": None, "last_equity": None, "day": None,
                "day_start": None, "week": None, "week_start": None, "consec": 0,
                "latch": {"state": "NONE", "reason": "", "since_ns": 0, "until_day": None}, "history": []}

    @staticmethod
    def _mac(s: dict) -> str:
        body = {k: v for k, v in s.items() if k != "mac"}
        return hashlib.sha256((_SALT + json.dumps(body, sort_keys=True)).encode()).hexdigest()

    def _save(self) -> None:
        self._s["mac"] = self._mac(self._s)
        write_json_atomic(self.path, self._s)

    def _load(self) -> None:
        d = read_json(self.path)
        if d is None or d.get("version") != 1 or d.get("mac") != self._mac(d) or "latch" not in d:
            self._s = self._fresh()
            self._s["latch"] = {"state": LatchState.FLATTEN_AND_HALT.value, "reason": "guard state unreadable or tampered", "since_ns": int(self.clock.now_ns()),
                                "until_day": None}
            self._log("latch", "state_tampered")
            self._hard_controls("guard state unreadable or tampered")
            self._save()
            return
        if d["limits_digest"] != self._digest:
            if not _tighter_or_equal(d["limits"], self.limits):
                raise LimitsChanged(f"configured limits are looser than the pinned ones ({d['limits']}): refusing to start; tighten them or release by hand")
            d["limits_digest"], d["limits"] = self._digest, asdict(self.limits)       # a tighter config re-pins
            self._s = d
            self._log("repin", "limits tightened")
            self._save()
            return
        self._s = d

    def _log(self, kind: str, detail: str) -> None:
        self._s["history"] = (self._s["history"] + [{"t": int(self.clock.now_ns()), "kind": kind, "detail": detail}])[-200:]
        if self.audit is not None:
            self.audit.write("guard", event=kind, detail=detail, latch=self._s["latch"]["state"])

    # ------------------------------------------------------------------ latch
    @property
    def latched(self) -> LatchState:
        self._expire()
        return LatchState(self._s["latch"]["state"])

    @property
    def latch_reason(self) -> str:
        return self._s["latch"]["reason"]

    def _expire(self) -> None:
        lt = self._s["latch"]
        if lt["state"] == LatchState.NO_NEW_ENTRIES.value and lt["until_day"] is not None and _date(self.clock.now_ns()).isoformat() >= lt["until_day"]:
            self._s["latch"] = {"state": "NONE", "reason": "", "since_ns": 0, "until_day": None}
            self._log("expire", f"soft latch expired ({lt['reason']})")
            self._save()

    def _set_latch(self, state: LatchState, reason: str, until: Optional[_dt.date]) -> list:
        cur = LatchState(self._s["latch"]["state"])
        until_s = None if until is None else until.isoformat()
        if _RANK[state] < _RANK[cur]:
            return []
        if state is cur:
            old = self._s["latch"]["until_day"]
            if old is None or (until_s is not None and until_s <= old):
                return []                                   # same state, not longer: nothing new
        self._s["latch"] = {"state": state.value, "reason": reason, "since_ns": int(self.clock.now_ns()), "until_day": until_s}
        self._log("latch", f"{state.value}: {reason}")
        out = [GuardAction("latch", state.value, reason)]
        if state is LatchState.FLATTEN_AND_HALT:
            self._hard_controls(reason)
            out += [GuardAction("flatten", state.value, reason), GuardAction("halt", state.value, reason)]
        self._save()
        if self.notify is not None:
            for a in out:
                self.notify(a)
        return out

    def _hard_controls(self, reason: str) -> None:
        if self.state_dir is not None and self.name:
            write_kill(self.state_dir, self.name, flatten=True, reason=f"portfolio guard: {reason}", ts_ns=int(self.clock.now_ns()))
            write_halt_marker(self.state_dir, self.name, EXIT_RULE_HALT, f"portfolio guard: {reason}", int(self.clock.now_ns()))

    def reassert_controls(self) -> None:
        """Start-up: a hard latch whose KILL/HALTED files were deleted by hand gets them back."""
        if self.latched is LatchState.FLATTEN_AND_HALT:
            self._hard_controls(self.latch_reason)

    def release(self, by: str, reason: str, reset_high_water: bool = False) -> None:
        """The ONLY way to clear a hard latch (and an early way to clear a soft one). Recorded in the history and the audit log."""
        if not by or not reason:
            raise ValueError("release needs who and why")
        self._s["latch"] = {"state": "NONE", "reason": "", "since_ns": 0, "until_day": None}
        self._s["consec"] = 0
        if reset_high_water and self._s["last_equity"] is not None:
            self._s["hwm"] = self._s["last_equity"]
        self._log("release", f"{by}: {reason}")
        self._save()

    # ------------------------------------------------------------------ inputs
    def on_equity(self, ts_ns: int, net_liq: float) -> list:
        """Mark the account. Daily loss and weekly loss are measured from the last mark of the previous day/week; drawdown from the high-water mark."""
        if not net_liq > 0:
            return self._set_latch(LatchState.FLATTEN_AND_HALT, f"net liquidation {net_liq}", None)
        s, day = self._s, _date(ts_ns)
        if s["hwm"] is None:
            s.update(hwm=net_liq, last_equity=net_liq, day=day.isoformat(), day_start=net_liq, week=_week_key(day), week_start=net_liq)
        if day.isoformat() != s["day"]:
            s["day"], s["day_start"] = day.isoformat(), s["last_equity"]
            if _week_key(day) != s["week"]:
                s["week"], s["week_start"] = _week_key(day), s["last_equity"]
        s["hwm"] = max(s["hwm"], net_liq)
        s["last_equity"] = net_liq
        self._expire()
        L, out = self.limits, []
        dd = (s["hwm"] - net_liq) / s["hwm"] * 100.0
        if dd >= L.max_drawdown_pct > 0:
            out += self._set_latch(LatchState.FLATTEN_AND_HALT, f"drawdown {dd:.2f}% >= {L.max_drawdown_pct}%", None)
        wk = (s["week_start"] - net_liq) / s["week_start"] * 100.0
        if wk >= L.max_weekly_loss_pct > 0:
            out += self._set_latch(LatchState.NO_NEW_ENTRIES, f"weekly loss {wk:.2f}% >= {L.max_weekly_loss_pct}%", _next_monday(day))
        dl = (s["day_start"] - net_liq) / s["day_start"] * 100.0
        if dl >= L.max_daily_loss_pct > 0:
            out += self._set_latch(LatchState.NO_NEW_ENTRIES, f"daily loss {dl:.2f}% >= {L.max_daily_loss_pct}%", day + _dt.timedelta(days=1))
        self._save()
        return out

    def record_trade(self, pnl: float, ts_ns: Optional[int] = None) -> list:
        """A closed trade. ``max_consecutive_losses`` losers in a row latch NO_NEW_ENTRIES for ``cooldown_days`` (0 = until released)."""
        self._s["consec"] = self._s["consec"] + 1 if pnl < 0 else 0
        out = []
        if self._s["consec"] >= self.limits.max_consecutive_losses:
            day = _date(self.clock.now_ns() if ts_ns is None else ts_ns)
            cd = self.limits.cooldown_days
            out = self._set_latch(LatchState.NO_NEW_ENTRIES, f"{self._s['consec']} consecutive losses", None if cd == 0 else day + _dt.timedelta(days=cd))
            self._s["consec"] = 0
        self._save()
        return out

    def on_gap(self, symbol: str, gap_pct: float, ts_ns: Optional[int] = None) -> list:
        """An overnight move of ``gap_pct`` percent (signed) in a held or traded symbol; a gap of at least ``gap_halt_pct`` stops new entries for a cooldown."""
        if abs(gap_pct) < self.limits.gap_halt_pct or self.limits.gap_halt_pct <= 0:
            return []
        day = _date(self.clock.now_ns() if ts_ns is None else ts_ns)
        return self._set_latch(LatchState.NO_NEW_ENTRIES, f"{symbol} gap {gap_pct:+.2f}% >= {self.limits.gap_halt_pct}%", day + _dt.timedelta(days=max(self.limits.cooldown_days, 1)))

    # ------------------------------------------------------------------ decisions
    def check_entry(self, req: OrderRequest, acct=None, position_qty: int = 0) -> GuardDecision:
        """Entries only. Exits (reduce-only, or opposite to the position and not larger than it) and stops are ALWAYS allowed."""
        if req.reduce_only or (position_qty != 0 and req.side == -(1 if position_qty > 0 else -1) and req.qty <= abs(position_qty)):
            return GuardDecision(True, "exit")
        st = self.latched
        if st is not LatchState.NONE:
            return GuardDecision(False, f"latched {st.value}: {self.latch_reason}")
        if acct is not None and acct.excess_liquidity <= 0:
            return GuardDecision(False, "no excess liquidity")
        return GuardDecision(True)


@dataclass(frozen=True)
class FlattenResult:
    verified: bool
    exit_code: int
    tries: int
    reason: str


def run_kill_flatten(broker, *, step: Callable[[], None], reconnect: Optional[Callable[[], None]] = None, max_tries: int = 5, exit_code: int = EXIT_KILLED,
                     reason: str = "", audit=None) -> FlattenResult:
    """Verified flatten: cancel + market-close every position, let the market act (``step``: the real runner waits/polls, the fake advances a bar), read the
    broker's own positions, repeat (through disconnects, calling ``reconnect``) until flat or ``max_tries``. ``flatten`` cancels the symbol's working
    orders first, so a repeated call never doubles the exit. When verified flat every remaining order is cancelled. Failure returns EXIT_FLATTEN_FAILED."""
    for attempt in range(1, max_tries + 1):
        try:
            pos = broker.server_positions()
            if not pos:
                broker.cancel_all()
                if audit is not None:
                    audit.write("flatten_verify", ok=True, tries=attempt, reason=reason)
                return FlattenResult(True, exit_code, attempt, reason)
            for sym in sorted(pos):
                broker.flatten(sym)
            step()
            if not broker.server_positions():
                broker.cancel_all()
                if audit is not None:
                    audit.write("flatten_verify", ok=True, tries=attempt, reason=reason)
                return FlattenResult(True, exit_code, attempt, reason)
        except BrokerDisconnected:
            if audit is not None:
                audit.write("flatten_verify", ok=False, tries=attempt, reason="disconnected")
            if reconnect is not None:
                try:
                    reconnect()
                except BrokerDisconnected:
                    pass
    if audit is not None:
        audit.write("escalation", reason="flatten not verified", tries=max_tries)
    return FlattenResult(False, EXIT_FLATTEN_FAILED, max_tries, reason or "flatten not verified")


def enforce(kill: KillSwitch, guard: Optional[PortfolioGuard], broker, *, step, reconnect=None, max_tries: int = 5, audit=None) -> Optional[FlattenResult]:
    """One poll of the control plane: a KILL file (global or per bot) or a hard latch ends in a verified flatten (when flatten is requested)
    and the exit code the unchanged launcher classifies (kill 10, guard halt 11, unverified flatten 13). ``None`` means nothing to do."""
    req = kill.check()
    hard = guard is not None and guard.latched is LatchState.FLATTEN_AND_HALT
    if req is None and not hard:
        return None
    flatten = hard or (req is not None and req.flatten)
    code = EXIT_RULE_HALT if hard and req is None else EXIT_KILLED
    why = (guard.latch_reason if hard else "") or (req.reason if req is not None else "")
    if audit is not None:
        audit.write("kill", scope="guard" if req is None else req.scope, flatten=flatten, reason=why)
    if not flatten:
        try:
            for o in list(broker.server_open_orders()):
                if not (o.req.reduce_only and o.req.stop_price is not None):          # entries go, protective stops stay
                    broker.cancel(o.client_id)
        except BrokerDisconnected:
            pass
        return FlattenResult(True, code, 0, why)
    return run_kill_flatten(broker, step=step, reconnect=reconnect, max_tries=max_tries, exit_code=code, reason=why, audit=audit)
