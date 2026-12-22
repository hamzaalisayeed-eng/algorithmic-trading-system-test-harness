"""End-of-day pipeline and scheduler (plan 3.9, task T15): decide once per day on a COMPLETED daily bar, trade inside a fixed window.

``EodPipeline.run_once(day)`` is a TICK, safe to call at any moment and any number of times (a runner calls it every minute; a restart simply builds new
objects over the same files). For the decision day ``day`` it does, depending on the clock:

    not_due        before the decision time (the day's bar is not final yet): nothing but housekeeping
    decide         at/after the decision time: reconcile -> guard equity mark -> per symbol: completed-bar history -> strategy target -> size -> guard ->
                   diff against the broker's positions -> the PLAN, written once, atomically, to the ledger meta ``eod:<day>`` (write-ahead)
    wait           plan stored, order window not open yet
    submit         inside the window: for every plan item (exits, entries, stop moves) a deterministic client id ``swing-<strategy>-<day>-<symbol>-<leg>``;
                   the broker's order for that id is looked up FIRST (idempotent), the intent is written BEFORE the order is sent
    done / skipped terminal states; a second call returns ``already_done`` and creates no order

Housekeeping (every tick): fills from ``broker.events()`` are booked in the ledger and handed to the ``StopManager`` (entry fill -> stop), then
``ensure_stops`` repairs anything naked. Rules: the plan is computed once and re-used after any restart (so a crash between steps never changes the
decision); a missed window is a logged, notified SKIP (``allow_late_catchup`` is off by default and, when on, only reaches the order day's close); a
holiday/closed day does not run; an early close shifts pre-bell window times (``trading_calendar``); a broker clock further than ``max_clock_skew_s`` from
ours refuses the tick; reconcile problems (HALT) skip the day; a latched guard blocks entries (exits and stops always pass).

Conventions worth knowing (not hidden): a target on the other side of the current position closes only (no same-day flip; the strategy re-enters on a
later day if the signal persists); a same-side target keeps the quantity and may only tighten the stop (``StopManager.move_stop``); sizing uses the last
completed close as the entry reference; ``size_hint`` scales the sized quantity down (never up, at least one lot when the sizer allowed one);
order style ``MOC`` is refused (a close-auction order needs a pre-close decision on an incomplete bar); ``limit_in_window`` sends a marketable limit
``limit_offset_ticks`` through the last close (DAY, so it cannot linger overnight).
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

import pandas as pd

from tradingharness.orders import BUY, SELL, TIF, BrokerDisconnected, EventKind, OrderError, OrderRequest, OrderType, WORKING_STATES
from tradingharness.clock import NS_PER_S
from tradingharness.config import DailySchedule, RiskBudget
from tradingharness.guard import LatchState
from tradingharness.ledger import Intent, IntentLedger, ReconcilePolicy, reconcile
from tradingharness.roll import TimeWindow
from tradingharness.sizing import AccountSnapshot, SizingSpec, size_position
from tradingharness.stops import StopManager
from tradingharness.strategy import PositionState, SwingStrategy
from tradingharness.trading_calendar import ScheduleError, SwingCalendar

__all__ = ["EodSettings", "EodSymbol", "EodReport", "EodPipeline", "EodScheduler", "order_id"]

TERMINAL = ("done", "skipped")


def order_id(strategy: str, day: _dt.date, symbol: str, leg: str) -> str:
    """Deterministic client id (plan 3.9). The ``swing-`` prefix is what ``ReconcilePolicy`` recognises as this bot's own order."""
    return f"swing-{strategy}-{day.isoformat()}-{symbol}-{leg}"


@dataclass(frozen=True)
class EodSettings:
    max_clock_skew_s: float = 5.0
    allow_late_catchup: bool = False
    early_close_policy: str = "shift"          # shift | skip   (see trading_calendar)
    limit_offset_ticks: int = 4
    max_backlog_days: int = 10                 # the scheduler never looks further back than this after downtime

    def __post_init__(self) -> None:
        if not self.max_clock_skew_s >= 0 or self.limit_offset_ticks < 0 or self.max_backlog_days < 1:
            raise ValueError("bad EodSettings")
        if self.early_close_policy not in ("shift", "skip"):
            raise ValueError("early_close_policy must be 'shift' or 'skip'")


@dataclass(frozen=True)
class EodSymbol:
    root: str
    strategy: SwingStrategy
    sizing: SizingSpec
    history_fn: Callable[[_dt.date], pd.DataFrame]     # completed daily bars up to AND INCLUDING the decision day (adjusted series)
    symbol: str = ""                                    # the traded symbol; blank = the root
    fixed_qty: Optional[int] = None                     # REPLAY/TEST ONLY: bypass the sizer (as ``run_swing(fixed_qty=...)``); the live runner never sets it

    @property
    def traded(self) -> str:
        return self.symbol or self.root


@dataclass
class EodReport:
    day: _dt.date
    status: str = ""             # not_due decided waiting submitted already_done skipped no_trade_day blocked halted refused_clock_skew
    detail: str = ""
    decisions: list = field(default_factory=list)
    orders: list = field(default_factory=list)          # client ids submitted by THIS call
    stop_actions: list = field(default_factory=list)

    @property
    def new_orders(self) -> int:
        return len(self.orders)


def _sgn(x) -> int:
    return (x > 0) - (x < 0)


class EodPipeline:
    def __init__(self, *, broker, ledger: IntentLedger, stops: StopManager, guard, calendar: SwingCalendar, schedule: DailySchedule, budget: RiskBudget,
                 symbols: list, clock, settings: Optional[EodSettings] = None, rolls=None, policy: Optional[ReconcilePolicy] = None, audit=None,
                 notify: Optional[Callable] = None) -> None:
        if schedule.order_style == "MOC":
            raise ScheduleError("order_style MOC needs a decision before the close on an incomplete bar: not supported by the end-of-day pipeline")
        if not symbols:
            raise ValueError("at least one EodSymbol is needed")
        if len({s.traded for s in symbols}) != len(symbols):
            raise ValueError("duplicate traded symbols")
        self.broker, self.ledger, self.stops, self.guard = broker, ledger, stops, guard
        self.calendar, self.schedule, self.budget, self.symbols, self.clock = calendar, schedule, budget, list(symbols), clock
        self.settings = settings or EodSettings()
        self.rolls, self.policy, self.audit, self.notify = rolls, policy or ReconcilePolicy(), audit, notify
        self._mult = {s.traded: s.sizing.multiplier for s in symbols}

    # ------------------------------------------------------------------ small helpers
    def _log(self, event: str, **f) -> None:
        if self.audit is not None:
            self.audit.write("eod", event=event, **f)

    def _times(self, day: _dt.date):
        s = self.schedule
        return self.calendar.day_times(day, s.decision_time, s.order_window_start, s.order_window_end, s.tz, self.settings.early_close_policy)

    @staticmethod
    def _key(day: _dt.date) -> str:
        return f"eod:{day.isoformat()}"

    def state(self, day: _dt.date) -> Optional[dict]:
        return self.ledger.get_meta(self._key(day))

    def _put(self, day: _dt.date, st: dict) -> None:
        self.ledger.set_meta(self._key(day), st)

    def _skip(self, day: _dt.date, reason: str, rep: EodReport, *, notify: bool = True) -> EodReport:
        st = dict(self.state(day) or {})
        st.update(state="skipped", reason=reason)
        self._put(day, st)
        self._log("skip", day=day.isoformat(), reason=reason)
        if notify and self.notify is not None:
            self.notify(f"EOD {day}: skipped ({reason})")
        rep.status, rep.detail = "skipped", reason
        return rep

    # ------------------------------------------------------------------ fills and stops
    def on_events(self, events) -> list:
        out = []
        for ev in events:
            if ev.kind in (EventKind.FILL, EventKind.PARTIAL_FILL) and ev.fill is not None:
                out.extend(self._on_fill(ev.fill))
        return out

    def _on_fill(self, fill) -> list:
        if self.ledger.apply_fill(fill):
            self._book_trade(fill)
        return self.stops.on_fill(fill)

    def _book_trade(self, fill) -> None:
        """Track the average price of the open position to report each CLOSED trade's P&L to the guard (consecutive-loss latch)."""
        mult = self._mult.get(fill.symbol)
        if mult is None:
            return
        key = f"book:{fill.symbol}"
        q, avg, pnl = self.ledger.get_meta(key, [0, 0.0, 0.0])
        d = fill.side * fill.qty
        if q == 0 or _sgn(q) == _sgn(d):
            avg = (avg * abs(q) + fill.price * abs(d)) / (abs(q) + abs(d))
            q += d
        else:
            closing = min(abs(q), abs(d))
            pnl += (fill.price - avg) * _sgn(q) * closing * mult
            rest = abs(d) - closing
            q += d
            if rest > 0:
                avg = fill.price
        if q == 0:
            if self.guard is not None:
                self.guard.record_trade(pnl, fill.ts_ns)
            self.ledger.set_meta(key, [0, 0.0, 0.0])
        else:
            self.ledger.set_meta(key, [q, avg, pnl])

    def housekeeping(self, rep: Optional[EodReport] = None) -> list:
        """Book new fills, place/repair stops. Tolerates a disconnected broker."""
        out = []
        try:
            out.extend(self.on_events(self.broker.events()))
            out.extend(self.stops.ensure_stops())
        except BrokerDisconnected:
            pass
        if rep is not None:
            rep.stop_actions.extend(a for a in out if a.action != "ok")
        return out

    # ------------------------------------------------------------------ the tick
    def run_once(self, day: _dt.date) -> EodReport:
        rep = EodReport(day)
        now = int(self.clock.now_ns())
        times = self._times(day)
        if times is None:
            kind = self.calendar.session(day).kind
            rep.status = "no_trade_day"
            rep.detail = "closed" if kind == "closed" else f"{kind} not run under early_close_policy"
            if kind != "closed" and self.state(day) is None:
                self._skip(day, "early_close_policy", rep, notify=False)
                rep.status = "no_trade_day"
            return rep
        self.housekeeping(rep)
        st = self.state(day)
        if st and st.get("state") in TERMINAL:
            rep.status = "already_done" if st["state"] == "done" else "skipped"
            rep.detail = st.get("reason", "")
            return rep
        try:
            skew = abs(int(self.broker.health().server_time_ns) - now) / NS_PER_S
        except BrokerDisconnected:
            skew = 0.0
        if skew > self.settings.max_clock_skew_s:
            rep.status, rep.detail = "refused_clock_skew", f"broker clock differs by {skew:.1f}s"
            self._log("refused", day=day.isoformat(), reason=rep.detail)
            if self.notify is not None:
                self.notify(f"EOD {day}: refused, {rep.detail}")
            return rep
        if now < times.decision_ns:
            rep.status = "not_due"
            return rep
        late_ok = self.settings.allow_late_catchup and now <= self.calendar.close_ns(times.order_day)
        if now > times.window_end_ns and not late_ok:
            return self._skip(day, "missed_window", rep)
        if st is None:
            if not self._decide(day, times, now, rep):
                return rep
            st = self.state(day)
        rep.decisions = list(st.get("decisions", []))
        if now < times.window_start_ns:
            rep.status = "decided"
            return rep
        self._submit(day, times, st, rep)
        return rep

    # ------------------------------------------------------------------ decide
    def _decide(self, day: _dt.date, times, now: int, rep: EodReport) -> bool:
        try:
            note = None if self.notify is None else (lambda f: self.notify(f"reconcile {f.kind} {f.symbol}: {f.detail}"))
            rec = reconcile(self.ledger, self.broker, self.policy, self.audit, note, today=day)
            if rec.blocked:
                rep.status, rep.detail = "blocked", rec.reason
                return False
            if rec.halt:
                self._skip(day, "halt_reconcile: " + ",".join(rec.kinds()), rep)
                rep.status = "halted"
                return False
            self._drop_dead_intents()
            snap = self.broker.margin_snapshot()
            if self.guard is not None:
                self.guard.on_equity(now, snap.net_liquidation)
                if self.guard.latched is LatchState.FLATTEN_AND_HALT:
                    self._skip(day, f"guard_halt: {self.guard.latch_reason}", rep)
                    rep.status = "halted"
                    return False
            positions = self.broker.server_positions()
            orders = list(self.broker.server_open_orders())
            rolling = self._rolling(times.order_day)
            decisions = [self._decide_symbol(day, s, snap, positions, orders, rolling) for s in self.symbols]
        except BrokerDisconnected as e:
            rep.status, rep.detail = "blocked", f"broker unreachable: {e}"
            return False
        plan = [d for d in decisions if d["action"] in ("enter", "exit", "move_stop")]
        self._put(day, {"state": "decided", "order_day": times.order_day.isoformat(), "decisions": decisions, "plan": plan, "submitted": [],
                        "decided_ns": now})
        for d in decisions:
            self._log("decision", day=day.isoformat(), **{k: v for k, v in d.items() if k != "history_rows"})
        return True

    @staticmethod
    def _exit_pending(o, sym: str) -> bool:
        """A working reduce-only MARKET order on ``sym``: an exit is already on its way (a second one could flip the position)."""
        return o.symbol == sym and o.status in WORKING_STATES and o.req.reduce_only and o.req.type is OrderType.MARKET

    def _drop_dead_intents(self) -> None:
        orders = list(self.broker.server_open_orders())
        pos = self.broker.server_positions()
        for sym, it in self.ledger.get().items():
            if it.held_qty == 0 and sym not in pos and not any(o.symbol == sym and o.status in WORKING_STATES for o in orders):
                self.ledger.remove(sym)

    def _expiry_of(self, s: "EodSymbol"):
        """Expiry stamped on a new intent ONLY when a roll manager is wired (the manager needs it; without it a held future would never be rolled and would be logged
        ``unknown_expiry``). The broker's front contract is used when it IS the traded symbol; otherwise None (the manager logs it, never skips silently)."""
        if self.rolls is None:
            return None
        try:
            spec = self.broker.resolve_contract(s.root, int(self.clock.now_ns()))
        except Exception:                                                                        # noqa: BLE001 - a failed lookup must not block the order
            return None
        return spec.expiry if spec.symbol == s.traded else None

    def _rolling(self, order_day: _dt.date) -> set:
        if self.rolls is None:
            return set()
        return {p.from_symbol for p in self.rolls.plan(order_day)}

    def _position_state(self, hist: pd.DataFrame, bp, it: Optional[Intent], day: _dt.date) -> PositionState:
        if bp is None or bp.qty == 0:
            return PositionState()
        idx = list(hist.index)
        opened = it.opened_day if it is not None else None
        held = max(0, len(idx) - 1 - idx.index(opened) - 1) if opened in idx else 0
        return PositionState(_sgn(bp.qty), float(bp.avg_price), opened, held, None if it is None else it.stop)

    def _account(self, snap, positions, ref_prices: dict) -> AccountSnapshot:
        notional = risk = 0.0
        for sym, p in positions.items():
            m = self._mult.get(sym, 1.0)
            notional += abs(p.qty) * ref_prices.get(sym, p.avg_price) * m
            it = self.ledger.intent(sym)
            if it is not None and it.stop is not None:
                risk += abs(p.avg_price - it.stop) * abs(p.qty) * m
        return AccountSnapshot(snap.net_liquidation, snap.init_margin, snap.maint_margin, risk, notional, sum(1 for p in positions.values() if p.qty != 0))

    def _decide_symbol(self, day, s: EodSymbol, snap, positions, orders, rolling) -> dict:
        sym = s.traded
        rec = {"symbol": sym, "root": s.root, "action": "none", "reason": "", "side": 0, "qty": 0, "stop": None, "ref_price": None, "order_id": ""}
        if sym in rolling:
            rec["reason"] = "rolling"
            return rec
        if any(o.symbol == sym and o.status in WORKING_STATES and o.client_id.startswith("swing-") and not o.req.reduce_only for o in orders):
            rec["reason"] = "own_order_working"
            return rec
        if any(self._exit_pending(o, sym) for o in orders):                  # e.g. the StopManager flattened a position whose stop was already through the market
            rec["reason"] = "exit_pending"
            return rec
        hist = s.history_fn(day)
        if len(hist) == 0 or hist.index[-1] != day or not hist.index.is_monotonic_increasing or hist.index[-1] > day:
            rec["reason"] = "bad_history: last bar is not the decision day"
            return rec
        bp = positions.get(sym)
        cur = 0 if bp is None else bp.qty
        it = self.ledger.intent(sym)
        state = self._position_state(hist, bp, it, day)
        tgt = s.strategy.target(hist, state)
        ref = float(hist["close"].iloc[-1])
        rec.update(side=tgt.side, ref_price=ref, stop=tgt.stop, strategy=s.strategy.name)
        if tgt.side == 0:
            if cur == 0:
                rec["reason"] = "flat"
                return rec
            rec.update(action="exit", qty=abs(cur), side=-_sgn(cur), reason="target_flat", order_id=order_id(s.strategy.name, day, sym, "exit"))
            return rec
        if cur != 0 and _sgn(cur) != tgt.side:
            rec.update(action="exit", qty=abs(cur), side=-_sgn(cur), reason="opposite_target_close_only", order_id=order_id(s.strategy.name, day, sym, "exit"))
            return rec
        if cur != 0:
            if it is not None and (it.stop is None or abs(it.stop - tgt.stop) > 1e-9):
                rec.update(action="move_stop", qty=abs(cur), reason="stop_update")
            else:
                rec["reason"] = "hold"
            return rec
        if s.fixed_qty is not None:
            qty = int(s.fixed_qty)
        else:
            acct = self._account(snap, positions, {sym: ref})
            sz = size_position(self.budget, acct, s.sizing, ref, tgt.stop, tgt.side)
            if sz.qty <= 0:
                rec["reason"] = f"size_zero: {sz.reason_if_zero}"
                return rec
            qty = max(1, int(sz.qty * tgt.size_hint))
        req = self._request(s, tgt.side, qty, ref, order_id(s.strategy.name, day, sym, "entry"), reduce_only=False)
        gd = self.guard.check_entry(req, snap, 0) if self.guard is not None else None
        if gd is not None and not gd.allowed:
            rec["reason"] = f"guard: {gd.reason}"
            return rec
        wi = self.broker.what_if_margin(req)
        if wi.would_reject:
            rec["reason"] = f"margin: {wi.reason}"
            return rec
        rec.update(action="enter", qty=qty, reason=tgt.reason or "entry", order_id=req.client_id)
        return rec

    def _request(self, s: EodSymbol, side: int, qty: int, ref: float, cid: str, *, reduce_only: bool) -> OrderRequest:
        style = self.schedule.order_style
        if style == "limit_in_window" and not reduce_only:
            off = self.settings.limit_offset_ticks * s.sizing.tick
            return OrderRequest(s.traded, BUY if side > 0 else SELL, qty, OrderType.LIMIT, limit_price=round(ref + side * off, 6), client_id=cid, tif=TIF.DAY,
                                tag="swing_entry")
        return OrderRequest(s.traded, BUY if side > 0 else SELL, qty, OrderType.MARKET, client_id=cid, tif=TIF.DAY, reduce_only=reduce_only,
                            tag="swing_exit" if reduce_only else "swing_entry")

    # ------------------------------------------------------------------ submit
    def _submit(self, day: _dt.date, times, st: dict, rep: EodReport) -> None:
        by_sym = {s.traded: s for s in self.symbols}
        st = dict(st)
        st["submitted"] = list(st.get("submitted", []))
        order_rank = {"exit": 0, "enter": 1, "move_stop": 2}
        try:
            if self.rolls is not None:
                for p in self.rolls.plan(times.order_day):
                    res = self.rolls.execute(p, TimeWindow(times.window_start_ns, times.window_end_ns))
                    self._log("roll", day=day.isoformat(), symbol=p.from_symbol, status=res.status)
            positions = self.broker.server_positions()
            for item in sorted(st.get("plan", []), key=lambda d: (order_rank[d["action"]], d["symbol"])):
                key = item["order_id"] or f"{item['action']}:{item['symbol']}"
                if key in st["submitted"]:
                    continue
                s = by_sym[item["symbol"]]
                if item["action"] == "move_stop":
                    self.stops.move_stop(s.traded, float(item["stop"]), "strategy")
                    st["submitted"].append(key)
                    self._put(day, st)
                    continue
                cid = item["order_id"]
                if self.broker.get_order(cid) is not None:                # already at the broker (a restart after submit): never twice
                    st["submitted"].append(key)
                    self._put(day, st)
                    continue
                cur = positions.get(s.traded).qty if s.traded in positions else 0
                if item["action"] == "exit":
                    if any(self._exit_pending(o, s.traded) for o in self.broker.server_open_orders()):
                        self._log("order_skip", day=day.isoformat(), order_id=cid, reason="exit_pending")
                        st["submitted"].append(key)
                        self._put(day, st)
                        continue
                    qty = min(int(item["qty"]), abs(cur))
                    if qty <= 0 or _sgn(cur) == item["side"]:
                        self._log("order_skip", day=day.isoformat(), order_id=cid, reason="position_gone")
                        st["submitted"].append(key)
                        self._put(day, st)
                        continue
                    it = self.ledger.intent(s.traded)
                    if it is not None and it.target_qty != 0:
                        self.ledger.set(s.traded, replace(it, target_qty=0))
                    req = self._request(s, item["side"], qty, float(item["ref_price"]), cid, reduce_only=True)
                else:
                    if cur != 0:
                        self._log("order_skip", day=day.isoformat(), order_id=cid, reason="position_appeared")
                        st["submitted"].append(key)
                        self._put(day, st)
                        continue
                    req = self._request(s, item["side"], int(item["qty"]), float(item["ref_price"]), cid, reduce_only=False)
                    if self.guard is not None and not self.guard.check_entry(req, None, 0).allowed:
                        self._log("order_skip", day=day.isoformat(), order_id=cid, reason="guard_latched")
                        st["submitted"].append(key)
                        self._put(day, st)
                        continue
                    self.ledger.set(s.traded, Intent(s.traded, item["side"] * req.qty, float(item["stop"]), day, s.strategy.name, "", 0, self._expiry_of(s), s.root))
                try:
                    self.broker.submit(req)
                except OrderError as e:
                    self._log("order_error", day=day.isoformat(), order_id=cid, error=str(e))
                    raise
                self._log("order", day=day.isoformat(), order_id=cid, symbol=req.symbol, side=req.side, qty=req.qty, type=req.type.value)
                rep.orders.append(cid)
                st["submitted"].append(key)
                self._put(day, st)
        except BrokerDisconnected as e:
            rep.status, rep.detail = "blocked", f"broker unreachable: {e}"
            return
        st["state"] = "done"
        self._put(day, st)
        rep.status = "submitted"
        rep.detail = f"{len(rep.orders)} new order(s)"


class EodScheduler:
    """Turns clock time into ``run_once`` calls. After downtime it visits every due day since the last terminal one (bounded by ``max_backlog_days``);
    each past day is judged by ITS OWN window, so with the default settings only the latest day can still trade and older ones are logged skips."""

    def __init__(self, pipeline: EodPipeline) -> None:
        self.p = pipeline

    LAST = "eod_last_terminal"

    def due_days(self) -> list:
        p, now = self.p, int(self.p.clock.now_ns())
        d = _dt.datetime.fromtimestamp(now / NS_PER_S, tz=_dt.timezone.utc).date() + _dt.timedelta(days=1)
        latest = None
        for _ in range(14):
            d -= _dt.timedelta(days=1)
            if not p.calendar.is_trading_day(d):
                continue
            t = p._times(d)
            if t is not None and t.decision_ns <= now:
                latest = d
                break
        if latest is None:
            return []
        last = p.ledger.get_meta(self.LAST)
        days, cur = [], latest
        while len(days) < p.settings.max_backlog_days and cur is not None:
            if last is not None and cur <= _dt.date.fromisoformat(last):
                break
            days.append(cur)
            if last is None:
                break
            cur = p.calendar.prev_trading_day(cur)
        return sorted(days)

    def tick(self) -> list:
        out = []
        for d in self.due_days():
            rep = self.p.run_once(d)
            out.append(rep)
            st = self.p.state(d)
            if (st and st.get("state") in TERMINAL) or rep.status == "no_trade_day":
                self.p.ledger.set_meta(self.LAST, d.isoformat())
        if not out:
            self.p.housekeeping()
        return out
