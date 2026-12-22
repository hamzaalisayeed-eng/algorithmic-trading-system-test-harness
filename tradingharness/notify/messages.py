"""Builders for every message type. Pure functions of plain data (rows read from the ledgers, a snapshot of the prop account): no I/O.
Only numbers and the names listed in the pre-registration appear; every ledger-derived string passes :func:`clean`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

from tradingharness.notify.render import Message, clean, usd

__all__ = ["PropSnapshot", "prop_snapshot", "daily_summary", "dropper_event", "failsafe_event", "attempt_events", "prop_status",
           "heartbeat", "reconciliation_event", "digest_message", "failsafe_severity"]

MAX_DETAIL = 200


# ---------------------------------------------------------------------------------------------------------------- severity map
_CRIT_KINDS = {"flatten", "feed_failed", "gap_unfilled"}
_WARN_KINDS = {"session_flat", "feed_disconnect", "feed_heartbeat_stale", "feed_late_dropped"}
_INFO_KINDS = {"resume", "roll", "feed_reconnect", "gap_replay", "gap_backfilled", "feed_gap_replay", "feed_gap_backfilled",
               "feed_roll", "feed_closed"}


def failsafe_severity(kind: str, scope: str) -> str:
    k, s = str(kind), str(scope)
    if k == "halt":
        if s.startswith("day:daily_loss") or s.startswith("day:gap_unfilled"):
            return "critical"
        return "info" if s == "warmup" else "warning"
    if k in _CRIT_KINDS:
        return "critical"
    if k in _WARN_KINDS:
        return "warning"
    if k in _INFO_KINDS:
        return "info"
    return "warning"


# ---------------------------------------------------------------------------------------------------------------- events
def failsafe_event(row: dict) -> Message:
    kind, scope, detail = row.get("kind", ""), row.get("scope", ""), clean(row.get("detail", ""))[:MAX_DETAIL]
    sev = failsafe_severity(kind, scope)
    title = f"Failsafe: {clean(kind)}" + (f" ({clean(scope)})" if scope else "")
    lines = [f"time {clean(row.get('ts', ''))}"] + ([detail] if detail else [])
    return Message("events", sev, title, tuple(lines), key=f"events|failsafe|{kind}|{scope}")


def dropper_event(row: dict) -> Optional[Message]:
    a, b = row.get("from_state", ""), row.get("to_state", "")
    if a == b:
        return None                                                 # a review row without a state change
    sev = "info" if b in ("active", "probation") and a in ("benched", "shadow", "retired") else "warning"
    cell = clean(row.get("cell", ""))
    lines = [f"time {clean(row.get('ts', ''))}", f"rule {clean(row.get('rule', ''))}",
             f"observed {clean(row.get('observed', ''))}   threshold {clean(row.get('threshold', ''))}",
             f"state {clean(a)} -> {clean(b)}"]
    if row.get("detail"):
        lines.append(clean(row["detail"])[:MAX_DETAIL])
    return Message("events", sev, f"Dropper: {cell} {clean(a)} -> {clean(b)}", tuple(lines),
                   key=f"events|dropper|{cell}|{row.get('rule', '')}|{b}")


def reconciliation_event(problems: Sequence) -> Message:
    lines = [f"- {clean(p)[:MAX_DETAIL]}" for p in list(problems)[:8]]
    if len(problems) > 8:
        lines.append(f"... and {len(problems) - 8} more")
    return Message("events", "critical", "Start-up reconciliation REFUSED: the engine did not start",
                   tuple(["The persisted state, ledgers or clock are inconsistent; nothing was repaired."] + lines),
                   key="events|reconciliation|refused")


def attempt_events(row: dict) -> list[Message]:
    """PASS, BREACH, TIMEOUT and RESET messages for one finished row of ``prop_attempts.csv``."""

    def f(k, default=0.0):
        try:
            return float(row.get(k, default))
        except (TypeError, ValueError):
            return default

    out_ = row.get("outcome", "")
    aid, prof = clean(row.get("attempt_id", "?")), clean(row.get("profile", ""))
    body = (f"attempt {aid} ({prof})", f"trading days {clean(row.get('trading_days', ''))}   trades {clean(row.get('n_trades', ''))}",
            f"start balance {usd(f('start_balance'))}   end balance {usd(f('end_balance'))}   "
            f"result {usd(f('end_balance') - f('start_balance'), True)}",
            f"peak equity {usd(f('peak_equity'))}   trough equity {usd(f('trough_equity'))}",
            f"fees paid {usd(f('fees_paid'))}   reset fee {usd(f('reset_fee_paid'))}")
    msgs: list[Message] = []
    if out_ == "pass":
        msgs.append(Message("prop_status", "info", "PROP PASS", body, key=f"prop|pass|{aid}"))
    elif out_ == "breach":
        msgs.append(Message("prop_status", "critical", f"PROP BREACH ({clean(row.get('fail_reason', ''))})", body, key=f"prop|breach|{aid}"))
    elif out_ == "timeout":
        msgs.append(Message("prop_status", "warning", f"PROP TIMEOUT ({clean(row.get('fail_reason', ''))})", body,
                            key=f"prop|timeout|{aid}"))
    else:
        return msgs
    if out_ in ("breach", "timeout") and f("reset_fee_paid") > 0:
        msgs.append(Message("prop_status", "info", "PROP RESET", (f"attempt {aid} ended; a new attempt follows",
                                                                    f"reset fee {usd(f('reset_fee_paid'))}   attempt fees {usd(f('fees_paid'))}"),
                            key=f"prop|reset|{aid}"))
    return msgs


def digest_message(items: Sequence[Message], total: int) -> Message:
    lines = [f"[{m.severity[:4].upper()}] {m.title}" for m in items[:25]]
    more = total - len(lines)
    if more > 0:
        lines.append(f"... and {more} more")
    return Message("events", "info", f"Quiet-hours digest: {total} event(s) held", tuple(lines))


# ---------------------------------------------------------------------------------------------------------------- daily summary
def daily_summary(date_text: str, cells: dict, *, equity: Optional[float], prev_equity: Optional[float], peak: Optional[float],
                  positions: Optional[Sequence], n_trades: int, halts: Iterable[str], report_name: str = "") -> Message:
    """``cells``: ``{cell_id: (n_realized, realized_usd, n_shadow, shadow_net_bp)}`` for the day's activity."""

    rows = sorted(cells.items())
    tot_n = sum(v[0] for _, v in rows)
    tot_usd = sum(v[1] for _, v in rows)
    shown = rows
    other = None
    if len(rows) > 10:
        by = sorted(rows, key=lambda kv: (-kv[1][1], kv[0]))
        shown = by[:5] + by[-5:]
        rest = by[5:-5]
        other = (len(rest), sum(v[1][0] for v in rest), sum(v[1][1] for v in rest), sum(v[1][2] for v in rest), sum(v[1][3] for v in rest))
    w = min(30, max([len(clean(c)) for c, _ in shown] + [4]))
    table = [f"{'cell':<{w}} {'real':>4} {'P&L USD':>10} {'shadow':>6} {'net bp':>8}"]
    for c, v in shown:
        table.append(f"{clean(c)[:w]:<{w}} {v[0]:>4} {v[1]:>+10,.2f} {v[2]:>6} {v[3]:>+8.1f}")
    if other:
        table.append(f"{'+' + str(other[0]) + ' other cells':<{w}} {other[1]:>4} {other[2]:>+10,.2f} {other[3]:>6} {other[4]:>+8.1f}")
    table.append(f"{'TOTAL':<{w}} {tot_n:>4} {tot_usd:>+10,.2f} {sum(v[2] for _, v in rows):>6} {sum(v[3] for _, v in rows):>+8.1f}")
    lines = []
    if equity is None:
        lines.append("equity n/a")
    else:
        chg = f"{usd(equity - prev_equity, True)}" if prev_equity is not None else "n/a"
        dd = ""
        if peak is not None and peak > 0:
            dd = f"   drawdown from peak {usd(peak - equity)} ({(peak - equity) / peak * 100:.2f}%)"
        lines.append(f"equity {usd(equity)} USD   day change {chg}{dd}")
    if positions is None:
        lines.append("open positions: n/a (files only)")
    elif not positions:
        lines.append("open positions: none")
    else:
        lines.append("open positions: " + ", ".join(f"{clean(c)} {clean(s)} x{n}" for c, s, n in list(positions)[:12])
                     + (" ..." if len(positions) > 12 else ""))
    lines.append(f"trades today {n_trades}" + (f"   halts: {', '.join(sorted(clean(h) for h in halts))}" if halts else "   halts: none"))
    if report_name:
        lines.append(f"report file {clean(report_name)}")
    fields = (("Equity", usd(equity) if equity is not None else "n/a"), ("Realized today", usd(tot_usd, True)),
              ("Trades", str(n_trades)))
    return Message("daily_summary", "info", f"Daily summary {clean(date_text)}", tuple(lines), tuple(table), fields,
                   key="")


# ---------------------------------------------------------------------------------------------------------------- prop status
@dataclass(frozen=True)
class PropSnapshot:
    banner: str
    attempt_no: int
    active: bool
    balance: float
    equity: float
    floor: float
    daily_loss_used: float
    daily_loss_limit: float            # 0 = none / not recorded
    days_traded: int
    min_days: int
    best_day: float
    profit: float
    consistency_pct: float             # 0 = rule does not apply
    target: float
    time_limit_days: int = 0
    elapsed_days: int = 0
    unknown_fields: tuple = ()


def prop_snapshot(runtime) -> Optional[PropSnapshot]:
    """A read-only snapshot of a :class:`PropRuntime`'s account (None when there is no enforcing account). Reads attributes only."""

    acct = getattr(runtime, "account", None)
    prof = getattr(runtime, "profile", None)
    if acct is None or prof is None:
        return None
    unreal = float(getattr(acct, "unreal_close", 0.0) or 0.0)
    applies = prof.consistency_pct > 0 and prof.consistency_applies_to in ("evaluation", "both")
    return PropSnapshot(
        banner=prof.banner, attempt_no=int(acct.attempt_no), active=bool(acct.active and not acct.ended), balance=float(acct.balance),
        equity=float(acct.balance) + unreal, floor=float(acct.floor), daily_loss_used=max(0.0, -float(acct.day_realized)),
        daily_loss_limit=float(prof.daily_loss_limit if prof.knows("daily_loss") else 0.0), days_traded=int(acct.days_counted()),
        min_days=int(prof.min_trading_days if prof.knows("min_trading_days") else 0),
        best_day=float(max(acct.best_day, acct.day_realized)), profit=float(acct.profit),
        consistency_pct=float(prof.consistency_pct if applies and prof.knows("consistency") else 0.0),
        target=float(prof.profit_target), time_limit_days=int(prof.time_limit_trading_days if prof.knows("time_limit") else 0),
        elapsed_days=int(acct.elapsed_days), unknown_fields=tuple(prof.unknown_fields))


def prop_status(s: PropSnapshot) -> Message:
    dist = s.equity - s.floor
    pct = (s.profit / s.target * 100.0) if s.target > 0 else float("nan")
    if s.daily_loss_limit > 0:
        dl = f"{usd(s.daily_loss_used)} / {usd(s.daily_loss_limit)} ({s.daily_loss_used / s.daily_loss_limit * 100:.0f}%)"
    else:
        dl = f"{usd(s.daily_loss_used)} / n/a"
    if s.consistency_pct > 0 and s.profit > 0:
        cons = f"{s.best_day / s.profit * 100:.1f}% of profit (limit {s.consistency_pct:.0f}%)"
    else:
        cons = "n/a"
    days = f"{s.days_traded}" + (f" / {s.min_days} min" if s.min_days else "")
    if s.time_limit_days:
        days += f"   elapsed {s.elapsed_days} / {s.time_limit_days}"
    rows = [f"{'balance':<16}{usd(s.balance):>14}", f"{'equity (marked)':<16}{usd(s.equity):>14}",
            f"{'trailing floor':<16}{usd(s.floor):>14}", f"{'distance to floor':<16}{usd(dist):>14}",
            f"{'daily loss used':<16}{dl:>14}", f"{'days traded':<16}{days:>14}", f"{'best-day share':<16}{cons:>14}",
            f"{'target':<16}{usd(s.profit, True)} / {usd(s.target)} ({pct:.1f}%)"]
    fields = (("Balance", usd(s.balance)), ("Floor distance", usd(dist)), ("Target", f"{pct:.1f}%"), ("Daily loss", dl),
              ("Days traded", days), ("Best-day share", cons))
    lines = [clean(s.banner), f"attempt {s.attempt_no}" + ("" if s.active else " (not active)")]
    if s.unknown_fields:
        lines.append("rules not recorded: " + ", ".join(clean(u) for u in s.unknown_fields))
    return Message("prop_status", "info", "Prop evaluation status", tuple(lines), tuple(rows), fields, key="")


# ---------------------------------------------------------------------------------------------------------------- heartbeat
def heartbeat(clock_text: str, *, last_bar_text: str, equity: Optional[float], halts: Iterable[str], stats: dict) -> Message:
    h = sorted(clean(x) for x in halts)
    lines = (f"alive; engine clock {clean(clock_text)}", f"last bar {clean(last_bar_text)}",
             f"equity {usd(equity) if equity is not None else 'n/a'} USD   halts: {', '.join(h) if h else 'none'}",
             f"notifier: sent {stats.get('sent', 0)}  dry-run {stats.get('dry_run', 0)}  dropped {stats.get('dropped', 0)}  "
             f"failed {stats.get('failed', 0)}")
    return Message("heartbeat", "info", "Heartbeat", lines, key="")
