"""Swing notifier messages (plan 3.11). Message BUILDERS are pure functions; ``SwingNotifier`` sends them through any inner notifier
(``NullNotifier``, ``LiveNotifier``/``SwingLiveNotifier``, or anything with ``event``) and swallows every error: the engine behaves identically
with the notifier on, off or failing (the recorder never uses a return value and the notifier never writes into the engine's own files).

Reuses the existing transport (dry-run default, webhook secret only from the environment / ``.env``, throttle, quiet hours, circuit breaker) via
``tradingharness.live.notify``; Discord delivery itself is untested until the user enables a webhook. Every title / line is redacted by
``tradingharness.secrets`` before it leaves. A dead bot cannot notify: ``write_heartbeat`` / ``heartbeat_age_s`` give an EXTERNAL check a file to read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Mapping, NamedTuple, Optional, Sequence

from tradingharness.live.control import read_json, write_json_atomic
from tradingharness.live.notify import LiveNotifier, NullNotifier
from tradingharness.notify.render import Message, clean
from tradingharness.notify.sender import SafeLog, Sender
from tradingharness.notify.secret import Secret, WebhookError, read_webhook
from tradingharness.notify.settings import NotifyConfig
from tradingharness.secrets import redact_text

__all__ = ["Msg", "SwingNotifier", "SwingLiveNotifier", "build_swing_notifier", "write_heartbeat", "heartbeat_age_s", "MESSAGE_KINDS",
           "msg_daily_summary", "msg_stop_missing", "msg_roll_due", "msg_rolled", "msg_gap_event", "msg_margin_warning", "msg_reconcile_mismatch",
           "msg_guard_latch", "msg_gateway", "msg_heartbeat_missing"]

MESSAGE_KINDS = ("daily_summary", "stop_missing", "roll_due", "rolled", "gap_event", "margin_warning", "reconcile_mismatch", "guard_latch",
                 "gateway_down", "gateway_up", "heartbeat_missing")


class Msg(NamedTuple):
    kind: str
    severity: str            # info | warning | critical
    title: str
    lines: tuple
    key: str                 # throttle key ("" = never throttled)


def _usd(x: float, sign: bool = False) -> str:
    return f"{x:+,.2f}" if sign else f"{x:,.2f}"


def msg_daily_summary(day: str, *, equity: float, day_pnl: float, n_trades: int, positions: Sequence = (), margin: Optional[dict] = None,
                      latch: str = "NONE") -> Msg:
    """``positions``: items with symbol, qty, dist_pts, dist_pct (distance from the last price to the working stop; None = NO STOP)."""
    lines = [f"equity {_usd(equity)}  day {_usd(day_pnl, True)}  trades closed today {n_trades}  guard latch {latch}"]
    for p in positions:
        d = p.get("dist_pct")
        away = "NONE" if d is None else "%.2f%% / %.2f pts away" % (d, p["dist_pts"])
        lines.append("%s %+d stop %s" % (p["symbol"], p["qty"], away))
    if not positions:
        lines.append("flat")
    if margin:
        lines.append(f"margin init {_usd(margin['init'])} maint {_usd(margin['maint'])} excess {_usd(margin['excess'])} leverage {margin.get('leverage', 0.0):.2f}x")
    return Msg("daily_summary", "info", f"swing daily {day}", tuple(lines), f"daily|{day}")


def msg_stop_missing(symbol: str, qty: int, action: str) -> Msg:
    return Msg("stop_missing", "critical", f"STOP MISSING {symbol}", (f"position {qty:+d} has no working stop; action: {action}",), f"stop_missing|{symbol}")


def msg_roll_due(symbol: str, expiry: str, days_left: int) -> Msg:
    return Msg("roll_due", "warning", f"roll due {symbol}", (f"contract expires {expiry} ({days_left} days left)",), f"roll_due|{symbol}|{expiry}")


def msg_rolled(symbol: str, old: str, new: str) -> Msg:
    return Msg("rolled", "info", f"rolled {symbol}", (f"{old} -> {new}; stop moved to the new contract",), f"rolled|{symbol}|{new}")


def msg_gap_event(symbol: str, gap_pct: float, stop_filled: bool, fill_px: Optional[float] = None) -> Msg:
    big = abs(gap_pct) >= 2.0
    lines = [f"opening gap {gap_pct:+.2f}%"] + ([f"stop filled at {fill_px} (gap fill, not at the stop price)"] if stop_filled and fill_px is not None else [])
    return Msg("gap_event", "critical" if (big or stop_filled) else "warning", f"gap {symbol}", tuple(lines), f"gap|{symbol}")


def msg_margin_warning(excess: float, net_liq: float, min_buffer_pct: float) -> Msg:
    pct = 100.0 * excess / net_liq if net_liq else 0.0
    sev = "critical" if pct < min_buffer_pct / 2 else "warning"
    return Msg("margin_warning", sev, "margin buffer low", (f"excess liquidity {_usd(excess)} = {pct:.1f}% of equity (minimum {min_buffer_pct:.1f}%)",), "margin_warning")


def msg_reconcile_mismatch(problems: Sequence) -> Msg:
    return Msg("reconcile_mismatch", "critical", "RECONCILE MISMATCH", tuple(str(p) for p in list(problems)[:8]), "reconcile_mismatch")


def msg_guard_latch(state: str, reason: str) -> Msg:
    return Msg("guard_latch", "critical", f"guard latch {state}", (reason,), f"guard|{state}")


def msg_gateway(up: bool, detail: str = "") -> Msg:
    return Msg("gateway_up" if up else "gateway_down", "info" if up else "critical", "broker gateway up" if up else "BROKER GATEWAY DOWN", (detail,) if detail else (), "gateway")


def msg_heartbeat_missing(age_s: float, max_age_s: float) -> Msg:
    return Msg("heartbeat_missing", "critical", "BOT HEARTBEAT MISSING", (f"last heartbeat {age_s:.0f}s ago (limit {max_age_s:.0f}s)",), "heartbeat_missing")


class SwingNotifier:
    """Observer only. ``errors`` counts swallowed failures; nothing is raised, nothing is returned that an engine could branch on."""

    def __init__(self, inner=None) -> None:
        self.inner = inner if inner is not None else NullNotifier()
        self.errors = 0
        self.sent: list = []                 # kinds handed to the inner notifier (for tests / status)

    def send(self, m: Msg, now_ns: int) -> None:
        try:
            title = clean(redact_text(m.title))
            lines = tuple(clean(redact_text(x)) for x in m.lines)
            if m.kind == "daily_summary" and hasattr(self.inner, "swing_daily"):
                self.inner.swing_daily(title, lines, now_ns=int(now_ns), key=m.key)
            else:
                self.inner.event(m.severity, title, lines, key=m.key, now_ns=int(now_ns))
            self.sent.append(m.kind)
        except Exception:
            self.errors += 1

    def check_heartbeat(self, path, now_ns: int, max_age_s: float) -> bool:
        """True if the heartbeat is fresh; otherwise notify (critical) and return False. Never raises."""
        try:
            age = heartbeat_age_s(path, now_ns)
            if age is None or age > max_age_s:
                self.send(msg_heartbeat_missing(float("inf") if age is None else age, max_age_s), now_ns)
                return False
            return True
        except Exception:
            self.errors += 1
            return False

    def close(self) -> None:
        try:
            getattr(self.inner, "close", lambda: None)()
        except Exception:
            self.errors += 1


class SwingLiveNotifier(LiveNotifier):
    """``LiveNotifier`` plus a ``daily_summary`` typed message (the stock ``event`` always uses type ``events``, which min_severity filters)."""

    def swing_daily(self, title: str, lines: Sequence, *, now_ns: int, key: str = "") -> None:
        if not self.cfg.enabled:
            return
        def go():
            self._init()
            self._emit(Message("daily_summary", "info", f"[{self.bot}] {clean(title)}", tuple(clean(x)[:200] for x in lines),
                               key=f"daily_summary|{self.bot}|{key}" if key else ""), int(now_ns))
            self._save()
        self._guard("swing_daily", go)


def build_swing_notifier(cfg: NotifyConfig, workdir, *, bot_name: str, account_label: str = "", env: Optional[Mapping[str, str]] = None, env_file=None,
                         client=None, wall_ns: Optional[Callable[[], int]] = None, **sender_kw) -> SwingNotifier:
    """Inert unless ``cfg.enabled``; dry-run unless ``dry_run = false`` AND a webhook URL is found in the environment / ``.env`` (never in a config
    file). Same rules as ``build_live_notifier``."""

    if not cfg.enabled:
        return SwingNotifier(NullNotifier())
    out = Path(cfg.out_dir) if cfg.out_dir else Path(workdir) / "notify"
    secret: Optional[Secret] = None
    log = SafeLog(out / "notify_status.log")
    if not cfg.dry_run:
        try:
            secret = read_webhook(env, env_file)
            if secret is None:
                log.line("no webhook configured (DISCORD_WEBHOOK_URL): running as dry-run")
        except WebhookError as e:
            log.line(f"{e}: running as dry-run")
    log.secret = secret
    sender = Sender(cfg, out, secret=secret, client=client, log=log, threaded=False, **sender_kw)
    kw: dict = {}
    if wall_ns is not None:
        kw["wall_ns"] = wall_ns
    return SwingNotifier(SwingLiveNotifier(cfg, workdir, sender, bot_name=bot_name, account_label=account_label, **kw))


# ---------------------------------------------------------------------------------------------------- heartbeat file
def write_heartbeat(path, ts_ns: int, *, state: str, day: str = "") -> None:
    write_json_atomic(Path(path), {"ts_ns": int(ts_ns), "state": str(state), "day": str(day)})


def heartbeat_age_s(path, now_ns: int) -> Optional[float]:
    d = read_json(Path(path))
    if d is None or "ts_ns" not in d:
        return None
    return max(0.0, (int(now_ns) - int(d["ts_ns"])) / 1e9)
