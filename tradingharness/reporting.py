"""Swing equity ledger and daily report (plan 3.11).

``EquityLedger`` rebuilds the account equity from the TRADE JOURNAL alone (start balance + realized P&L of every fill net of the journal's costs +
open P&L of the open trades marked at the day's close) and compares it with the broker's own equity every day, in whole cents. The daily report
states both numbers; on the 250-day fake run they agree to the cent every day (tests). Costs: a broker that already books costs (a real one) is
compared as is; a broker that books none (the fakes) is compared after adding back the journal's own costs (``broker_applies_costs``).

Pure functions plus atomic / fsynced file writes; time and dates are passed in. No broker library.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
from decimal import ROUND_HALF_UP, Decimal
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from tradingharness.journal import TradeJournal
from tradingharness.secrets import redact_text
from tradingharness.types import MarginSnapshot

__all__ = ["usd2", "EquityRow", "EquityLedger", "positions_detail", "render_swing_daily_report", "write_swing_daily_report", "cents"]


def cents(x: float) -> int:
    """Whole cents, half away from zero, after removing float noise below 1e-6 (so 1e-12 differences cannot straddle a half cent)."""
    return int((Decimal(str(round(float(x), 6))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100).to_integral_value())


def usd2(x: float) -> str:
    """The cent-rounded amount as text (the same rounding as ``cents``)."""
    c = cents(x)
    return f"{'-' if c < 0 else ''}{abs(c) // 100}.{abs(c) % 100:02d}"


@dataclass(frozen=True)
class EquityRow:
    day: str
    ts_ns: int
    journal_equity: float
    broker_equity: Optional[float]
    expected_broker_equity: float          # what the broker should show if the journal is right
    diff_cents: Optional[int]              # cents(broker_equity) - cents(expected); 0 = reproduced to the cent
    realized_net_cum: float
    open_pnl: float
    fees_cum: float
    n_open: int


class EquityLedger:
    def __init__(self, path, journal: TradeJournal, start_balance: float, *, broker_applies_costs: bool = False) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.journal = journal
        self.start = float(start_balance)
        self.broker_applies_costs = bool(broker_applies_costs)
        self.rows: list = []
        if self.path.exists():
            self.rows = [EquityRow(**json.loads(x)) for x in self.path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def mark(self, day: _dt.date, ts_ns: int, closes: dict, broker_equity: Optional[float] = None) -> EquityRow:
        j = self.journal
        realized = j.realized_net_upto(ts_ns)
        opnl = j.open_pnl(closes)
        eq = self.start + realized + opnl
        fees = j.fees_upto(ts_ns)
        expected = eq if self.broker_applies_costs else eq + fees
        diff = None if broker_equity is None else cents(broker_equity) - cents(expected)
        row = EquityRow(day.isoformat(), int(ts_ns), round(eq, 6), None if broker_equity is None else round(float(broker_equity), 6), round(expected, 6),
                        diff, round(realized, 6), round(opnl, 6), round(fees, 6), len(j.open))
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(asdict(row), sort_keys=True) + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        self.rows.append(row)
        return row

    def max_abs_diff_cents(self) -> int:
        return max((abs(r.diff_cents) for r in self.rows if r.diff_cents is not None), default=0)


def positions_detail(journal: TradeJournal, closes: dict) -> list:
    """Open positions with the distance from the last price to the working stop (from the journal's stop history)."""
    out = []
    for sym, t in sorted(journal.open.items()):
        last = float(closes.get(sym, t["avg_entry"]))
        stop = t["stop_history"][-1][1] if t["stop_history"] else None
        mult = float(journal.multiplier_of(sym))
        d = None if stop is None else t["side"] * (last - stop)              # > 0: the stop is on the protective side
        out.append({"symbol": sym, "qty": t["side"] * t["qty"], "avg_entry": t["avg_entry"], "last": last, "stop": stop,
                    "dist_pts": d, "dist_pct": None if d is None else 100.0 * d / last, "dist_usd": None if d is None else d * t["qty"] * mult,
                    "open_pnl": t["side"] * t["qty"] * mult * (last - t["avg_entry"])})
    return out


def _f(x, nd: int = 2) -> str:
    return "n/a" if x is None else f"{x:,.{nd}f}"


def render_swing_daily_report(*, bot: str, day: str, row: EquityRow, day_trades: list, positions: list, margin: Optional[MarginSnapshot] = None,
                              latch: str = "NONE", prev_equity: Optional[float] = None, notes: tuple = ()) -> str:
    day_pnl = None if prev_equity is None else row.journal_equity - prev_equity
    out = [f"# Swing daily report {day}: bot {bot}", "", "## Equity", "",
           f"- equity (rebuilt from the trade journal): {usd2(row.journal_equity)} USD",
           f"- equity (broker): {'n/a' if row.broker_equity is None else usd2(row.broker_equity)} USD   difference to the cent: {'n/a' if row.diff_cents is None else row.diff_cents} cents",
           f"- day P&L: {_f(day_pnl)} USD   realized net cumulative: {row.realized_net_cum:.2f}   open P&L: {row.open_pnl:.2f}   journal costs cumulative: {row.fees_cum:.2f}",
           f"- guard latch: {latch}", "", "## Open positions", ""]
    if positions:
        out += ["| symbol | qty | avg entry | last | stop | dist pts | dist % | dist USD | open P&L |", "|---|---|---|---|---|---|---|---|---|"]
        for p in positions:
            out.append(f"| {p['symbol']} | {p['qty']:+d} | {p['avg_entry']:.4f} | {p['last']:.4f} | {'NONE' if p['stop'] is None else format(p['stop'], '.4f')} | "
                       f"{_f(p['dist_pts'])} | {_f(p['dist_pct'])} | {_f(p['dist_usd'])} | {p['open_pnl']:.2f} |")
    else:
        out.append("flat")
    out += ["", "## Margin", ""]
    if margin is None:
        out.append("not read")
    else:
        out.append(f"- net liquidation {margin.net_liquidation:.2f}, initial {margin.init_margin:.2f}, maintenance {margin.maint_margin:.2f}, excess liquidity {margin.excess_liquidity:.2f}")
    out += ["", "## Trades closed today", ""]
    if day_trades:
        out += ["| id | symbol | side | qty | intended | actual | slip pts | exit | reason | gross | costs | net | R |", "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for t in day_trades:
            out.append(f"| {t['trade_id']} | {t['symbol']} | {'long' if t['side'] > 0 else 'short'} | {t['qty']} | {_f(t['intended_entry'], 4)} | {t['actual_entry']:.4f} | "
                       f"{_f(t['entry_slippage_pts'], 4)} | {t['exit_price']:.4f} | {t['exit_reason']} | {t['gross_usd']:.2f} | {t['costs_usd']:.2f} | {t['net_usd']:.2f} | {_f(t['r_multiple'])} |")
    else:
        out.append("no closed trades")
    out += ["", "## Notes", ""] + ([f"- {n}" for n in notes] if notes else ["none"]) + [""]
    return redact_text("\n".join(out))


def write_swing_daily_report(path, **kw) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(render_swing_daily_report(**kw), encoding="utf-8", newline="\n")
    os.replace(tmp, p)
    return p
