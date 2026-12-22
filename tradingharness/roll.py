"""Contract roll scheduler (plan 3.6, task T11).

A futures position held toward expiry is rolled by the bot in a controlled, resumable way. The roll DATE comes from the repo's single roll rule
(``tradingharness.data.roll``: volume dominance, ``RollEvent.roll_date`` = last session the old contract is the front month, the new one is front from the
NEXT session, so the roll executes on the first trading day after it), capped by a hard deadline ``hard_days_before_expiry`` trading days (weekdays;
no exchange holiday calendar yet) before expiry so a position never reaches the liquidity cliff. With no schedule entry the fallback is
``days_before_expiry`` trading days before expiry (policy D8: roll, bounded; the alternative "stay flat across expiry" is the ``flat`` outcome below).

Execution (``RollManager.execute``) is a RESUMABLE state machine over broker state, safe to call again after a disconnect, a restart or a partial fill:

1. reconcile (blocks on a mismatch; also books in-flight fills);
2. spread check on the new contract (``spread_ticks`` callback): wider than ``max_spread_ticks`` defers one day, at most ``max_defer_days`` times or until
   the deadline, then the position is FLATTENED instead (bounded, never an open-ended wait);
3. write-ahead: the new contract's intent is written before any order; the entry order ``roll-<to>-<day>-open`` (deterministic id, idempotent);
4. when the new leg is fully filled: its stop is the old stop shifted by the observed basis (new fill price minus old last price) and is placed at once;
5. then the old leg is closed by a reduce-only market order ``roll-<from>-<day>-close`` OCA-linked to the old stop (a fill of either cancels the
   other, so a gap through the old stop can never be followed by an exit that flips the position); when the old leg is flat its stops are cancelled
   and the old intent removed.

Strategy identity (strategy name, opened day, target size) moves unchanged to the new contract; signals are computed on the adjusted series
(``tradingharness/swing/data.py``) so a roll never creates one.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, replace
from typing import Callable, Optional

from tradingharness.orders import WORKING_STATES, OrderStatus, BrokerDisconnected, OrderError, OrderRequest, OrderType
from tradingharness.clock import NS_PER_S
from tradingharness.ledger import DROP_INTENT, Intent, IntentLedger, ReconcilePolicy, reconcile, working_stops
from tradingharness.stops import StopManager

__all__ = ["RollRule", "RollPlan", "RollResult", "TimeWindow", "HeldContract", "next_roll", "trading_days_before", "next_trading_day", "RollManager"]


@dataclass(frozen=True)
class RollRule:
    days_before_expiry: int = 5               # fallback roll date when the volume schedule has no entry for the contract
    hard_days_before_expiry: int = 2          # deadline: rolled (or flat) by this many trading days before expiry
    max_spread_ticks: float = 4.0
    max_defer_days: int = 1

    def __post_init__(self) -> None:
        if not (self.days_before_expiry >= self.hard_days_before_expiry >= 1):
            raise ValueError("need days_before_expiry >= hard_days_before_expiry >= 1")
        if self.max_defer_days < 0 or not self.max_spread_ticks > 0:
            raise ValueError("max_defer_days >= 0 and max_spread_ticks > 0 required")


@dataclass(frozen=True)
class HeldContract:
    root: str
    symbol: str
    expiry: _dt.date


@dataclass(frozen=True)
class RollPlan:
    root: str
    from_symbol: str
    to_symbol: str
    roll_day: _dt.date                        # first trading day on which the roll may run
    deadline_day: _dt.date                    # last trading day it may run (after it: flat)
    reason: str                               # "volume_dominance" | "expiry_window" | "deadline"
    expiry: _dt.date
    source_roll_date: Optional[_dt.date] = None     # tradingharness.data.roll RollEvent.roll_date when the schedule supplied it
    to_contract_id: str = ""
    to_expiry: Optional[_dt.date] = None

    def due(self, today: _dt.date) -> bool:
        return today >= self.roll_day


@dataclass(frozen=True)
class RollResult:
    status: str        # done pending deferred flattened blocked aborted_reconcile outside_window stopped_during_roll nothing
    detail: str = ""


@dataclass(frozen=True)
class TimeWindow:
    start_ns: int
    end_ns: int

    def contains(self, ns: int) -> bool:
        return self.start_ns <= ns <= self.end_ns


def next_trading_day(d: _dt.date) -> _dt.date:
    d += _dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += _dt.timedelta(days=1)
    return d


def trading_days_before(d: _dt.date, n: int) -> _dt.date:
    """The weekday ``n`` trading days before ``d`` (weekends only; exchange holidays are not modelled yet)."""
    while n > 0:
        d -= _dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def next_roll(spec, today: _dt.date, rule: RollRule, schedule=None) -> Optional[RollPlan]:
    """Roll plan of the held contract ``spec`` (anything with ``root``, ``symbol``, ``expiry``), or ``None`` once it has expired.

    ``schedule`` is a ``tradingharness.data.roll.RollSchedule``; the event whose ``from_contract`` is this contract month gives the volume roll date."""
    if today > spec.expiry:
        return None
    deadline = trading_days_before(spec.expiry, rule.hard_days_before_expiry)
    src, reason = None, "expiry_window"
    roll_day = trading_days_before(spec.expiry, rule.days_before_expiry)
    if schedule is not None:
        for e in schedule.events:
            if e.from_contract.root == spec.root and e.from_contract.expiry() == spec.expiry:
                src, reason = e.roll_date, "volume_dominance"
                roll_day = next_trading_day(e.roll_date)
                break
    if roll_day > deadline:
        roll_day, reason = deadline, "deadline"
    return RollPlan(spec.root, spec.symbol, "", roll_day, deadline, reason, spec.expiry, src)


def _plan_to_json(p: RollPlan) -> dict:
    return {"root": p.root, "from_symbol": p.from_symbol, "to_symbol": p.to_symbol, "roll_day": p.roll_day.isoformat(), "deadline_day": p.deadline_day.isoformat(),
            "reason": p.reason, "expiry": p.expiry.isoformat(), "source_roll_date": None if p.source_roll_date is None else p.source_roll_date.isoformat(),
            "to_contract_id": p.to_contract_id, "to_expiry": None if p.to_expiry is None else p.to_expiry.isoformat()}


def _plan_from_json(d: dict) -> RollPlan:
    dd = _dt.date.fromisoformat
    return RollPlan(d["root"], d["from_symbol"], d["to_symbol"], dd(d["roll_day"]), dd(d["deadline_day"]), d["reason"], dd(d["expiry"]),
                    None if d["source_roll_date"] is None else dd(d["source_roll_date"]), d["to_contract_id"], None if d["to_expiry"] is None else dd(d["to_expiry"]))


def _sgn(x: int) -> int:
    return (x > 0) - (x < 0)


def _day(ns: int) -> _dt.date:
    return _dt.datetime.fromtimestamp(ns / NS_PER_S, tz=_dt.timezone.utc).date()


class RollManager:
    def __init__(self, broker, ledger: IntentLedger, stops: StopManager, rule: Optional[RollRule], clock, audit=None, schedule=None,
                 spread_ticks: Optional[Callable[[str], float]] = None, policy: Optional[ReconcilePolicy] = None) -> None:
        self.broker, self.ledger, self.stops, self.rule, self.clock = broker, ledger, stops, rule or RollRule(), clock
        self.audit, self.schedule, self.spread_ticks, self.policy = audit, schedule, spread_ticks, policy or ReconcilePolicy()

    def _log(self, kind: str, **f) -> None:
        if self.audit is not None:
            self.audit.write("roll", event=kind, **f)

    # ------------------------------------------------------------------ planning
    def plan(self, today: _dt.date) -> list:
        """Roll plans for held positions that are due today (or overdue, or already in progress). Positions with unknown expiry are logged, not skipped silently."""
        out, seen = [], set()
        for k in self.ledger.meta_keys("roll:"):                         # rolls already under way finish with their ORIGINAL plan (stable order ids)
            st = self.ledger.get_meta(k)
            if st and "plan" in st:
                out.append(_plan_from_json(st["plan"]))
                seen.add(k[len("roll:"):])
        for sym, it in sorted(self.ledger.get().items()):
            if sym in seen or (it.held_qty == 0 and not self.ledger.get_meta(f"roll:{sym}")):
                continue
            if it.expiry is None:
                self._log("unknown_expiry", symbol=sym)
                continue
            p = next_roll(HeldContract(it.root_symbol, sym, it.expiry), today, self.rule, self.schedule)
            if p is None:
                self._log("past_expiry", symbol=sym, expiry=it.expiry.isoformat())
                p = RollPlan(it.root_symbol, sym, "", today, today, "deadline", it.expiry)
            if not p.due(today):
                continue
            to = self.broker.resolve_contract(it.root_symbol, int(_dt.datetime.combine(it.expiry + _dt.timedelta(days=1), _dt.time(12),
                                                                                    tzinfo=_dt.timezone.utc).timestamp()) * NS_PER_S)
            out.append(replace(p, to_symbol=to.symbol, to_contract_id=to.contract_id, to_expiry=to.expiry))
        return out

    # ------------------------------------------------------------------ execution
    def _stopped(self, frm: str, to: str, key: str, newq: int, st: dict) -> RollResult:
        pos = self.broker.server_positions()
        newq = pos[to].qty if to in pos else 0
        """The old leg was closed by its own stop mid-roll: the position is over, so the new leg is cancelled/flattened and nothing re-enters."""
        it = self.ledger.intent(to)
        self.broker.cancel(st["open_id"])
        if newq != 0:
            if it is not None:
                self.ledger.set(to, replace(it, target_qty=0))
            self.broker.flatten(to)
        elif it is not None:
            self.ledger.remove(to)
        self.ledger.remove(frm)
        self.ledger.set_meta(key, {})
        self._log("stopped_during_roll", symbol=frm, to=to)
        return RollResult("stopped_during_roll", "old leg closed by its stop; new leg cancelled or flattened, no re-entry")

    def execute(self, plan: RollPlan, window: TimeWindow) -> RollResult:
        try:
            return self._execute(plan, window)
        except BrokerDisconnected as e:
            self._log("blocked", symbol=plan.from_symbol, reason=str(e))
            return RollResult("blocked", str(e))

    def _execute(self, plan: RollPlan, window: TimeWindow) -> RollResult:
        now = int(self.clock.now_ns())
        if not window.contains(now):
            return RollResult("outside_window", f"{now} not in [{window.start_ns}, {window.end_ns}]")
        today = _day(now)
        frm, to = plan.from_symbol, plan.to_symbol
        key = f"roll:{frm}"
        st = dict(self.ledger.get_meta(key, {"defers": 0}))
        st.setdefault("plan", _plan_to_json(plan))
        pol = replace(self.policy, on_missing_position=DROP_INTENT) if "size" in st else self.policy     # mid-roll: a vanished old leg means its stop filled
        rep = reconcile(self.ledger, self.broker, pol, self.audit)
        if rep.blocked:
            return RollResult("blocked", rep.reason)
        if rep.halt:
            self._log("aborted_reconcile", symbol=frm, kinds=rep.kinds())
            return RollResult("aborted_reconcile", ",".join(rep.kinds()))
        old = self.ledger.intent(frm)
        pos = self.broker.server_positions()
        oldq = pos[frm].qty if frm in pos else 0
        newq = pos[to].qty if to in pos else 0
        if st.get("flat"):                                               # bounded-deferral outcome: wait for the flatten to fill
            if old is None or oldq == 0:
                self.ledger.remove(frm)
                self.ledger.set_meta(key, {})
                return RollResult("flattened", "flat")
            return RollResult("pending", "flatten working")
        if old is None:
            if st.get("closing"):
                return self._finish(frm, to, key, st)
            if "size" in st:
                return self._stopped(frm, to, key, newq, st)
            self.ledger.set_meta(key, {})
            return RollResult("nothing", "no intent for the old contract")
        last = dict(self.broker.account_state().last_price or {})

        if "size" not in st:                                             # ---- not started: spread check, then write-ahead
            if oldq == 0:
                return RollResult("nothing", "old contract flat")
            sp = self.spread_ticks(to) if self.spread_ticks is not None else 0.0
            if sp > self.rule.max_spread_ticks:
                st["defers"] = st.get("defers", 0) + 1
                if st["defers"] > self.rule.max_defer_days or today >= plan.deadline_day:
                    self.ledger.set(frm, replace(old, target_qty=0))
                    self.broker.flatten(frm)
                    st["flat"] = True
                    self.ledger.set_meta(key, st)
                    self._log("flattened", symbol=frm, spread=sp, defers=st["defers"])
                    return RollResult("flattened", f"new contract spread {sp} ticks after {st['defers']} deferrals: flat instead")
                self.ledger.set_meta(key, st)
                self._log("deferred", symbol=frm, spread=sp, defers=st["defers"])
                return RollResult("deferred", f"spread {sp} ticks > {self.rule.max_spread_ticks}")
            st.update(plan=_plan_to_json(plan), size=oldq, old_stop=old.stop, open_id=f"roll-{to}-{plan.roll_day.isoformat()}-open",
                      close_id=f"roll-{frm}-{plan.roll_day.isoformat()}-close")
            self.ledger.set(to, Intent(to, oldq, old.stop, old.opened_day, old.strategy, plan.to_contract_id, 0, plan.to_expiry, old.root_symbol))
            self.ledger.set_meta(key, st)
            self._log("started", symbol=frm, to=to, size=oldq)
        size = st["size"]

        # ---- the old leg vanished before we closed it (its stop took it out): do not re-enter
        if oldq == 0 and not st.get("closing"):
            return self._stopped(frm, to, key, newq, st)

        if abs(newq) < abs(size):                                        # ---- open the new leg
            req = OrderRequest(to, _sgn(size), abs(size), OrderType.MARKET, client_id=st["open_id"], tag="roll_open")
            self.broker.submit(req)
            return RollResult("pending", "new leg working")
        it_new = self.ledger.intent(to)                                  # ---- new leg is open: protect it before anything else
        if not st.get("stop_moved"):
            lp = last.get(frm)
            basis = (pos[to].avg_price - lp) if (lp is not None and to in pos) else 0.0
            shifted = None if st.get("old_stop") is None else float(st["old_stop"]) + basis
            self.ledger.set(to, replace(it_new, stop=shifted))
            st["stop_moved"], st["basis"] = True, basis
            self.ledger.set_meta(key, st)
            self.stops.ensure_stops([to])
            self._log("stop_moved", symbol=to, stop=shifted, basis=basis)
        elif self.stops.naked_positions():
            self.stops.ensure_stops([to])

        if oldq != 0:                                                    # ---- close the old leg
            if not st.get("closing"):
                self.ledger.set(frm, replace(old, target_qty=0))
                st["closing"] = True
                self.ledger.set_meta(key, st)
            cl = self.broker.submit(OrderRequest(frm, -_sgn(oldq), abs(oldq), OrderType.MARKET, reduce_only=True, client_id=st["close_id"], tag="roll_close"))
            if cl.status in WORKING_STATES:
                olds = working_stops(self.broker.server_open_orders(), frm, oldq)
                if olds:
                    try:
                        self.broker.link_oca([cl.client_id] + [o.client_id for o in olds], f"roll-oca-{frm}")
                    except OrderError:
                        pass
            return RollResult("pending", "old leg closing")
        return self._finish(frm, to, key, st)

    def _finish(self, frm: str, to: str, key: str, st: dict) -> RollResult:
        co = self.broker.get_order(st.get("close_id", ""))
        if co is None or co.status is not OrderStatus.FILLED:           # the old leg is flat but not by our close order: its stop got there first (OCA cancelled the close)
            return self._stopped(frm, to, key, 0, st)
        for o in working_stops(self.broker.server_open_orders(), frm):   # old leg is flat: clean up and finish
            self.broker.cancel(o.client_id)
        self.ledger.remove(frm)
        self.stops.after_roll(frm, to)
        self.ledger.set_meta(key, {})
        self._log("done", symbol=frm, to=to, basis=st.get("basis"))
        return RollResult("done", f"{frm} -> {to}")
