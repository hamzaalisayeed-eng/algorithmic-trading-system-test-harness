"""N1's notifier wired into the runner (pre-registration section 4). N1's ``Notifier`` is an observer of the paper engine's CSV ledgers; the order runner has
no such ledgers, so :class:`LiveNotifier` SUBCLASSES it (no N1 module is edited): same sender (dry-run by default, secret from env / ``.env`` only,
throttle, quiet hours, queue, retries, circuit breaker), same message builders, but events are pushed by the runner instead of read from files.

Every public method swallows every exception: the engine behaves identically with the notifier on, off or failing (tested byte for byte).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Mapping, Optional, Sequence

from tradingharness.notify import messages as M
from tradingharness.notify.notifier import Notifier
from tradingharness.notify.render import Message, clean, usd
from tradingharness.notify.secret import Secret, WebhookError, read_webhook
from tradingharness.notify.sender import SafeLog, Sender
from tradingharness.notify.settings import NotifyConfig
from tradingharness.notify.sources import State
from tradingharness.timeutil import iso_utc

__all__ = ["LiveNotifier", "build_live_notifier", "NullNotifier"]


class NullNotifier:
    """The notifier that does nothing (a bot with the notifier off still calls the same methods)."""

    errors = 0

    def __getattr__(self, name):
        return lambda *a, **k: None


class LiveNotifier(Notifier):
    def __init__(self, cfg: NotifyConfig, workdir, sender: Optional[Sender], *, bot_name: str = "bot", account_label: str = "", **kw) -> None:
        super().__init__(cfg, workdir, sender, **kw)
        self.bot = clean(bot_name)
        self.label = clean(account_label)

    # ------------------------------------------------------------------ lifecycle (no ledger tails)
    def _init(self) -> None:
        if self._ready:
            return
        self.state = State(self.out / "notify_state.json")
        self.state.load()
        d = self.state.d
        d.setdefault("throttle", {})
        d.setdefault("heartbeat_ns", None)
        self.tails = {}
        self._ready = True

    def _save(self) -> None:
        self.state.save()

    # ------------------------------------------------------------------ entry points
    def poll(self, now_ns: int) -> None:
        if not self.cfg.enabled:
            return
        def go():
            self._init()
            self._release_quiet(int(now_ns))
            self._heartbeat(int(now_ns))
            self._save()
        self._guard("poll", go)

    def event(self, severity: str, title: str, lines: Sequence = (), *, key: str = "", now_ns: Optional[int] = None) -> None:
        """One event message (type ``events``): severity ``info`` / ``warning`` / ``critical``. ``key`` collapses repeats inside the throttle window."""

        if not self.cfg.enabled:
            return
        def go():
            self._init()
            m = Message("events", severity, f"[{self.bot}] {clean(title)}", tuple(clean(x)[:200] for x in lines), key=f"events|{self.bot}|{key}" if key else "")
            self._emit(m, int(now_ns if now_ns is not None else self._wall()))
            self._save()
        self._guard("event", go)

    def daily(self, date_text: str, *, n_trades: int, realized_usd: float, equity: Optional[float], prev_equity: Optional[float], peak: Optional[float],
              positions: Optional[Sequence], halts: Sequence, report_name: str, now_ns: int, snap=None) -> None:
        if not self.cfg.enabled:
            return
        def go():
            self._init()
            cells = {self.bot: (n_trades, realized_usd, 0, 0.0)}
            msg = M.daily_summary(date_text, cells, equity=equity, prev_equity=prev_equity, peak=peak, positions=positions, n_trades=n_trades,
                                  halts=halts, report_name=report_name)
            self._emit(msg, int(now_ns))
            if snap is not None:
                self._emit(M.prop_status(snap), int(now_ns))
            self._save()
        self._guard("daily", go)

    @staticmethod
    def prop_snapshot_of(monitor) -> Optional[M.PropSnapshot]:
        """Read-only snapshot of the L4 monitor's account (None when it cannot be built)."""

        try:
            return M.prop_snapshot(SimpleNamespace(account=monitor.acct, profile=monitor.profile))
        except Exception:
            return None


def build_live_notifier(cfg: NotifyConfig, workdir, *, bot_name: str, account_label: str = "", env: Optional[Mapping[str, str]] = None, env_file=None,
                        client=None, threaded: bool = False, halts: Optional[Callable] = None, last_bar_ns: Optional[Callable] = None,
                        equity: Optional[float] = None, wall_ns: Optional[Callable[[], int]] = None, **sender_kw):
    """Inert (:class:`NullNotifier`) unless ``cfg.enabled``; otherwise dry-run unless ``dry_run = false`` AND a webhook URL is found in the environment
    / ``.env`` (never in a config file). A missing or malformed URL falls back to dry-run with a value-free log line (N1 behaviour)."""

    if not cfg.enabled:
        return NullNotifier()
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
    sender = Sender(cfg, out, secret=secret, client=client, log=log, threaded=threaded, **sender_kw)
    log.line(f"live notifier started: bot={bot_name} dry_run={sender.dry} format={cfg.format} types={','.join(cfg.types)} min_severity={cfg.min_severity}")
    kw: dict = {"halts": halts, "last_bar_ns": last_bar_ns, "initial_equity": equity}
    if wall_ns is not None:
        kw["wall_ns"] = wall_ns
    return LiveNotifier(cfg, workdir, sender, bot_name=bot_name, account_label=account_label, **kw)
