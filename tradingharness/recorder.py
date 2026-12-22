"""``SwingRecorder``: the one object the swing runner (T17) talks to for audit, trade journal, equity ledger, daily report, heartbeat and
notifications. It OWNS the engine-side files (audit.jsonl, journal/, equity.jsonl, reports/, heartbeat.json) and treats the notifier as a pure
observer: nothing the notifier does or fails to do is ever written into those files or returned to the caller, so the engine's output is
byte-identical with the notifier on, off or failing (tested).

Every public method is safe to call twice with the same event (fills are de-duplicated). No broker library, no network.
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path
from typing import Callable, Optional, Sequence

from tradingharness.orders import BrokerEvent, EventKind
from tradingharness.audit import SwingAuditLog
from tradingharness.journal import TradeJournal
from tradingharness.notifier import SwingNotifier, msg_daily_summary, msg_gap_event, msg_gateway, msg_guard_latch, msg_margin_warning, msg_reconcile_mismatch, msg_roll_due, msg_rolled, msg_stop_missing, write_heartbeat
from tradingharness.reporting import EquityLedger, EquityRow, positions_detail, write_swing_daily_report
from tradingharness.types import MarginSnapshot

__all__ = ["SwingRecorder"]


class SwingRecorder:
    def __init__(self, workdir, *, bot_name: str, start_balance: float, multiplier_of: Callable[[str], float], now_ns: Callable[[], int],
                 fee_per_side_usd: float = 0.0, notifier: Optional[SwingNotifier] = None, broker_applies_costs: bool = False,
                 margin_buffer_pct: Optional[float] = None, notes: Sequence = ()) -> None:
        self.dir = Path(workdir)
        self.bot = bot_name
        self.now_ns = now_ns
        self.audit = SwingAuditLog(self.dir / "audit.jsonl", now_ns)
        self.journal = TradeJournal(self.dir / "journal", multiplier_of, fee_per_side_usd, audit=self.audit)
        self.ledger = EquityLedger(self.dir / "equity.jsonl", self.journal, start_balance, broker_applies_costs=broker_applies_costs)
        self.notifier = notifier if notifier is not None else SwingNotifier()
        self.heartbeat_path = self.dir / "heartbeat.json"
        self.margin_buffer_pct = margin_buffer_pct
        self.notes = tuple(notes)
        self._seen: set = set()
        self._closed_reported = len(self.journal.closed)
        self._last_close: dict = {}
        self.latch = "NONE"

    # ------------------------------------------------------------------ broker events
    def on_event(self, ev: BrokerEvent) -> None:
        if ev.kind not in (EventKind.FILL, EventKind.PARTIAL_FILL) or ev.fill is None:
            return
        f = ev.fill
        key = (f.order_id, f.ts_ns, f.price, f.qty, f.side, ev.seq)
        if key in self._seen:
            return
        self._seen.add(key)
        self.audit.write("fill", client_id=f.order_id, symbol=f.symbol, side=f.side, qty=f.qty, price=f.price, reason=f.reason, seq=ev.seq)
        if f.reason == "gap_stop":
            last = self._last_close.get(f.symbol)
            gap = 0.0 if not last else 100.0 * (f.price / last - 1.0)
            self.audit.write("gap_event", symbol=f.symbol, gap_pct=round(gap, 4), fill_price=f.price)
            self.notifier.send(msg_gap_event(f.symbol, gap, True, f.price), self.now_ns())
        self.journal.on_fill(f)

    # ------------------------------------------------------------------ announcements (audit row first, then the observer)
    def stop_missing(self, symbol: str, qty: int, action: str) -> None:
        self.audit.write("stop_missing", symbol=symbol, qty=qty, action=action)
        self.notifier.send(msg_stop_missing(symbol, qty, action), self.now_ns())

    def roll_due(self, symbol: str, expiry: str, days_left: int) -> None:
        self.audit.write("roll_plan", symbol=symbol, expiry=expiry, days_left=days_left)
        self.notifier.send(msg_roll_due(symbol, expiry, days_left), self.now_ns())

    def rolled(self, symbol: str, old: str, new: str) -> None:
        self.audit.write("rolled", symbol=symbol, old=old, new=new)
        self.notifier.send(msg_rolled(symbol, old, new), self.now_ns())

    def reconcile_mismatch(self, problems: Sequence) -> None:
        self.audit.write("reconcile_mismatch", problems=[str(p) for p in problems])
        self.notifier.send(msg_reconcile_mismatch(problems), self.now_ns())

    def guard_latch(self, state: str, reason: str) -> None:
        self.latch = state
        self.audit.write("guard_latch", state=state, reason=reason)
        self.notifier.send(msg_guard_latch(state, reason), self.now_ns())

    def gateway(self, up: bool, detail: str = "") -> None:
        self.audit.write("gateway_up" if up else "gateway_down", detail=detail)
        self.notifier.send(msg_gateway(up, detail), self.now_ns())

    def heartbeat(self, state: str, day: str = "") -> None:
        write_heartbeat(self.heartbeat_path, self.now_ns(), state=state, day=day)

    # ------------------------------------------------------------------ end of day
    def end_of_day(self, day: _dt.date, ts_ns: int, closes: dict, broker_equity: Optional[float], margin: Optional[MarginSnapshot] = None) -> EquityRow:
        prev = self.ledger.rows[-1].journal_equity if self.ledger.rows else self.ledger.start
        row = self.ledger.mark(day, ts_ns, closes, broker_equity)
        self._last_close.update({k: float(v) for k, v in closes.items()})
        self.audit.write("equity_mark", day=row.day, journal_equity=row.journal_equity, broker_equity=row.broker_equity, diff_cents=row.diff_cents,
                         n_open=row.n_open)
        todays = self.journal.closed[self._closed_reported:]
        self._closed_reported = len(self.journal.closed)
        pos = positions_detail(self.journal, closes)
        notes = list(self.notes)
        if row.diff_cents:
            notes.append(f"EQUITY MISMATCH: journal and broker differ by {row.diff_cents} cents")
        write_swing_daily_report(self.dir / "reports" / f"swing_daily_{row.day}.md", bot=self.bot, day=row.day, row=row, day_trades=todays, positions=pos,
                                 margin=margin, latch=self.latch, prev_equity=prev, notes=tuple(notes))
        self.audit.write("report", day=row.day, n_trades=len(todays))
        mdict = None if margin is None else {"init": margin.init_margin, "maint": margin.maint_margin, "excess": margin.excess_liquidity,
                                              "leverage": 0.0 if not margin.net_liquidation else sum(abs(p["qty"]) * p["last"] * self.journal.multiplier_of(p["symbol"])
                                                                                                     for p in pos) / margin.net_liquidation}
        now = self.now_ns()
        self.notifier.send(msg_daily_summary(row.day, equity=row.journal_equity, day_pnl=row.journal_equity - prev, n_trades=len(todays), positions=pos,
                                             margin=mdict, latch=self.latch), now)
        if margin is not None and self.margin_buffer_pct is not None and margin.net_liquidation > 0:
            if 100.0 * margin.excess_liquidity / margin.net_liquidation < self.margin_buffer_pct:
                self.audit.write("margin_warning", excess=margin.excess_liquidity, net_liq=margin.net_liquidation)
                self.notifier.send(msg_margin_warning(margin.excess_liquidity, margin.net_liquidation, self.margin_buffer_pct), now)
        self.heartbeat("eod_done", row.day)
        return row

    def close(self) -> None:
        self.audit.close()
        self.notifier.close()
