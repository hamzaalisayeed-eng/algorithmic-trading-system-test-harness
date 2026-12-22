"""Swing start-up checks (T18, plan section 4). Same pattern as ``tradingharness/live/startup.py`` (``CheckResult``, ``StartupReport``, ``run_startup``) with the
prop-firm checks replaced. Every check is a small function returning a :class:`CheckResult`; :func:`run_startup` runs them in a safe order (local first, broker
after), NEVER raises (an exception inside a check is a failed check), and the runner refuses to trade unless :attr:`StartupReport.ok`. Secrets never appear in
a detail string (``tradingharness.secrets.redact_text`` is applied to every one). Nothing here imports a broker library or anything under the prop-firm code.

Order: kill files, label policy, live gate file, fee profile, config digest, disk (local); then broker health, label vs account, clock, contract, margin,
reconcile, stop present for every position, data freshness (a failed local check skips the broker checks; a failed reconcile skips the checks after it).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from tradingharness.live.control import KillSwitch, read_halt_marker
from tradingharness.live.host import free_disk_mb
from tradingharness.orders import BrokerDisconnected
from tradingharness.ledger import ReconcilePolicy, reconcile
from tradingharness.secrets import redact_text
from tradingharness.stops import StopManager

__all__ = ["CheckResult", "StartupReport", "StartupContext", "run_startup", "config_digest", "check_kill_files", "check_label_policy", "check_live_gate",
           "check_fee_profile", "check_config_digest", "check_disk", "check_label_vs_account", "check_clock", "check_contract", "check_margin",
           "check_reconcile", "check_stops_present", "check_data_freshness"]

NS = 1_000_000_000


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""
    severity: str = "fail"             # "fail" refuses when not ok; "warn" never refuses

    @property
    def refuses(self) -> bool:
        return (not self.ok) and self.severity == "fail"

    def line(self) -> str:
        tag = "ok" if self.ok else ("WARN" if self.severity == "warn" else "FAIL")
        return f"[{tag}] {self.name}: {redact_text(self.detail)}"


def _ok(name: str, detail: str = "") -> CheckResult:
    return CheckResult(name, True, redact_text(detail), "info")


def _fail(name: str, detail: str) -> CheckResult:
    return CheckResult(name, False, redact_text(detail), "fail")


def _warn(name: str, detail: str) -> CheckResult:
    return CheckResult(name, True, redact_text(detail), "warn")


@dataclass
class StartupReport:
    results: list = field(default_factory=list)
    artifacts: dict = field(default_factory=dict)

    @property
    def failures(self) -> list:
        return [r for r in self.results if r.refuses]

    @property
    def warnings(self) -> list:
        return [r for r in self.results if r.ok and r.severity == "warn"]

    @property
    def ok(self) -> bool:
        return not self.failures

    def add(self, r: CheckResult) -> CheckResult:
        self.results.append(r)
        return r

    def lines(self) -> list:
        return [r.line() for r in self.results]


def _safe(name: str, fn: Callable, *a, **k):
    """Run a check; any exception becomes a failed check (a start-up check never raises)."""
    try:
        return fn(*a, **k)
    except Exception as e:                                          # noqa: BLE001 - by design
        return _fail(name, f"check crashed: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------------------------------------------------- local checks
def check_kill_files(state_dir, name: str) -> CheckResult:
    if (Path(state_dir) / "KILL_ALL").exists() or KillSwitch(state_dir, name).check() is not None:
        return _fail("kill_files", "a KILL file exists; clear it deliberately before starting")
    m = read_halt_marker(state_dir, name)
    if m is not None:
        return _fail("kill_files", f"halt marker present (exit {m.get('exit_code')}: {m.get('reason')}); check the account, then clear it")
    return _ok("kill_files", "no KILL file, no halt marker")


def check_label_policy(cfg) -> CheckResult:
    if cfg.account_label not in ("paper", "live"):
        return _fail("label_policy", f"unknown label {cfg.account_label!r}")
    if cfg.account_label == "live" and not (cfg.allow_live is True and cfg.live_confirm_account_id == cfg.account_id):
        return _fail("label_policy", "label live without allow_live and a matching live_confirm_account_id")
    return _ok("label_policy", f"label {cfg.account_label}, mode {cfg.mode}")


def check_live_gate(cfg) -> CheckResult:
    """The live gate file is created by the USER by hand; this check only ever READS it."""
    if cfg.account_label != "live":
        return _ok("live_gate_file", "not live: no gate file needed")
    p = Path(cfg.live_gate_file) if cfg.live_gate_file else None
    if p is None or not p.is_file():
        return _fail("live_gate_file", f"live needs the gate file created by the user ({cfg.live_gate_file!r} is missing)")
    return _ok("live_gate_file", "gate file present")


def check_fee_profile(cfg, load: Callable) -> CheckResult:
    from tradingharness.fees import PlaceholderInLiveError, require_verified_for_live
    try:
        prof = load(cfg.fee_profile)
        require_verified_for_live(prof, cfg)
    except PlaceholderInLiveError as e:
        return _fail("fee_profile", str(e))
    except (OSError, ValueError, KeyError) as e:
        return _fail("fee_profile", f"cannot load fee profile {cfg.fee_profile!r}: {e}")
    return _ok("fee_profile", "profile loaded" + ("" if prof.fully_verified else " (UNVERIFIED placeholders; allowed while not live)"))


def config_digest(cfg) -> str:
    """SHA-256 over every setting that changes behaviour (name, account, label, mode, symbols, fee profile, risk, portfolio, schedule)."""
    body = {"name": cfg.name, "account_id": cfg.account_id, "label": cfg.account_label, "mode": cfg.mode, "symbols": list(cfg.symbols), "fee": cfg.fee_profile,
            "risk": asdict(cfg.risk), "portfolio": asdict(cfg.portfolio), "schedule": {k: str(v) for k, v in asdict(cfg.schedule).items()}}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def check_config_digest(cfg, pinned: Optional[str]) -> CheckResult:
    """``pinned`` = the digest stored by the previous run (None on the very first run). A change is refused: a human re-pins by deleting the pin file."""
    now = config_digest(cfg)
    if pinned is None:
        return _warn("config_digest", f"first run: digest {now[:12]} will be pinned")
    if pinned != now:
        return _fail("config_digest", f"config changed since the last run (pinned {pinned[:12]}, now {now[:12]}); delete the pin file after reviewing the change")
    return _ok("config_digest", f"digest {now[:12]} matches the pin")


def check_disk(path, min_mb: float, free_mb_fn: Callable = free_disk_mb) -> CheckResult:
    mb = free_mb_fn(path)
    return _ok("disk", f"{mb:.0f} MB free") if mb >= min_mb else _fail("disk", f"only {mb:.0f} MB free (need {min_mb:.0f})")


# ---------------------------------------------------------------------------------------------------------------------- broker checks
def check_label_vs_account(cfg, broker) -> CheckResult:
    try:
        h = broker.health()
    except BrokerDisconnected as e:
        return _fail("label_vs_account", f"broker not connected: {e}")
    if not h.connected:
        return _fail("label_vs_account", "broker not connected")
    if h.account_label != cfg.account_label:
        return _fail("label_vs_account", f"config says {cfg.account_label!r} but the broker's account is {h.account_label!r}")
    return _ok("label_vs_account", f"account label {h.account_label}")


def check_clock(now_ns: int, server_ns: Optional[int], limit_s: float, allow_unmeasured: bool = False) -> CheckResult:
    if server_ns is None:
        return _warn("clock", "broker time not measured") if allow_unmeasured else _fail("clock", "broker time not measured")
    skew = abs(int(server_ns) - int(now_ns)) / NS
    return _ok("clock", f"skew {skew:.2f}s") if skew <= limit_s else _fail("clock", f"skew {skew:.1f}s exceeds {limit_s:g}s")


def check_contract(broker, roots, now_ns: int, min_days_to_expiry: int = 1) -> tuple:
    import datetime as _dt
    today = _dt.datetime.fromtimestamp(now_ns / NS, tz=_dt.timezone.utc).date()
    specs = {}
    for r in roots:
        try:
            s = broker.resolve_contract(r, now_ns)
        except Exception as e:                                      # noqa: BLE001
            return _fail("contract", f"{r}: cannot resolve a contract ({type(e).__name__}: {e})"), specs
        if s.expiry is None or (s.expiry - today).days < min_days_to_expiry:
            return _fail("contract", f"{r}: contract {s.symbol} expires {s.expiry} (< {min_days_to_expiry} day(s) away)"), specs
        specs[r] = s
    return _ok("contract", ", ".join(f"{r}->{s.symbol} exp {s.expiry}" for r, s in specs.items())), specs


def check_margin(broker, min_excess_pct: float = 0.0) -> tuple:
    try:
        m = broker.margin_snapshot()
    except BrokerDisconnected as e:
        return _fail("margin", f"margin not readable: {e}"), None
    if not m.net_liquidation > 0:
        return _fail("margin", f"net liquidation {m.net_liquidation} is not positive"), m
    pct = 100.0 * m.excess_liquidity / m.net_liquidation
    if pct < min_excess_pct:
        return _fail("margin", f"excess liquidity {pct:.1f}% of equity below the buffer {min_excess_pct:g}%"), m
    return _ok("margin", f"net liq {m.net_liquidation:.2f}, excess {pct:.1f}%"), m


def check_reconcile(ledger, broker, policy: Optional[ReconcilePolicy] = None, audit=None) -> tuple:
    rep = reconcile(ledger, broker, policy or ReconcilePolicy(), audit)
    if rep.blocked:
        return _fail("reconcile", f"broker unreadable: {rep.reason}"), rep
    if rep.halt:
        return _fail("reconcile", f"unexplained difference between intent and broker: {', '.join(rep.kinds())}"), rep
    return _ok("reconcile", "clean" if not rep.findings else f"resolved by policy: {', '.join(rep.kinds())}"), rep


def check_stops_present(stops: StopManager) -> CheckResult:
    from tradingharness.eod import EodPipeline
    b = stops.broker
    pending = {o.symbol for o in b.server_open_orders() if EodPipeline._exit_pending(o, o.symbol)}      # a verified exit on its way covers the position
    naked = [s for s in stops.naked_positions() if s not in pending]
    return _fail("stops_present", f"position(s) without a full-size working stop: {naked}") if naked else _ok("stops_present", "every position has its stop")


def check_data_freshness(last_bar_day, now_ns: int, calendar, max_missing_days: int = 0) -> CheckResult:
    """The newest completed session before ``now`` must be in the data: ``last_bar_day`` older than that by more than ``max_missing_days`` trading days
    is stale (a stale day blocks the run, plan T18)."""
    import datetime as _dt
    if last_bar_day is None:
        return _fail("data_freshness", "no daily bar at all")
    d = _dt.datetime.fromtimestamp(now_ns / NS, tz=_dt.timezone.utc).date() + _dt.timedelta(days=1)
    latest = None
    for _ in range(14):
        d -= _dt.timedelta(days=1)
        if calendar.is_trading_day(d) and calendar.close_ns(d) <= now_ns:
            latest = d
            break
    if latest is None:
        return _fail("data_freshness", "cannot determine the latest completed session")
    missing = calendar.trading_days_between(last_bar_day, latest)
    if missing > max_missing_days:
        return _fail("data_freshness", f"last bar {last_bar_day}, latest completed session {latest}: {missing} trading day(s) missing")
    return _ok("data_freshness", f"last bar {last_bar_day} (latest completed session {latest})")


# ---------------------------------------------------------------------------------------------------------------------- the runner of the checks
@dataclass
class StartupContext:
    cfg: object                                    # SwingBotConfig
    broker: object                                 # SwingBroker
    ledger: object
    stops: object                                  # StopManager
    calendar: object
    now_ns: Callable[[], int]
    state_dir: Path
    last_bar_day: Callable[[], object]             # () -> date of the newest completed daily bar available to the strategy
    pinned_digest: Optional[str] = None
    fee_loader: Optional[Callable] = None
    min_free_disk_mb: float = 200.0
    max_clock_skew_s: float = 5.0
    allow_unmeasured_skew: bool = False
    min_days_to_expiry: int = 1
    margin_buffer_pct: float = 0.0
    max_missing_days: int = 0
    policy: Optional[ReconcilePolicy] = None
    audit: object = None
    free_mb_fn: Callable = free_disk_mb


def run_startup(ctx: StartupContext) -> StartupReport:
    cfg, rep = ctx.cfg, StartupReport()
    add = rep.add
    now = ctx.now_ns()
    if ctx.fee_loader is None:
        from tradingharness.fees import load_fee_profile
        ctx.fee_loader = load_fee_profile
    add(_safe("kill_files", check_kill_files, ctx.state_dir, cfg.name))
    add(_safe("label_policy", check_label_policy, cfg))
    add(_safe("live_gate_file", check_live_gate, cfg))
    add(_safe("fee_profile", check_fee_profile, cfg, ctx.fee_loader))
    add(_safe("config_digest", check_config_digest, cfg, ctx.pinned_digest))
    add(_safe("disk", check_disk, ctx.state_dir, ctx.min_free_disk_mb, ctx.free_mb_fn))
    if rep.failures:
        add(_fail("broker_checks", "skipped because a local check failed"))
        return rep
    r = add(_safe("label_vs_account", check_label_vs_account, cfg, ctx.broker))
    if r.refuses:
        add(_fail("broker_checks", "skipped because the broker/account check failed"))
        return rep
    try:
        server_ns = ctx.broker.health().server_time_ns
    except Exception:                                               # noqa: BLE001
        server_ns = None
    add(_safe("clock", check_clock, now, server_ns, ctx.max_clock_skew_s, ctx.allow_unmeasured_skew))
    pair = _safe("contract", check_contract, ctx.broker, list(cfg.symbols), now, ctx.min_days_to_expiry)
    if isinstance(pair, CheckResult):
        add(pair)
    else:
        add(pair[0])
        rep.artifacts["contracts"] = pair[1]
    pair = _safe("margin", check_margin, ctx.broker, ctx.margin_buffer_pct)
    if isinstance(pair, CheckResult):
        add(pair)
    else:
        add(pair[0])
        rep.artifacts["margin"] = pair[1]
    pair = _safe("reconcile", check_reconcile, ctx.ledger, ctx.broker, ctx.policy, ctx.audit)
    if isinstance(pair, CheckResult):
        add(pair)
    else:
        add(pair[0])
        rep.artifacts["reconcile"] = pair[1]
    if rep.failures:                                               # nothing is checked on, or traded on, an unreconciled account
        add(_fail("remaining_checks", "stop and data checks skipped because an earlier check failed"))
        return rep
    add(_safe("stops_present", check_stops_present, ctx.stops))
    add(_safe("data_freshness", lambda: check_data_freshness(ctx.last_bar_day(), now, ctx.calendar, ctx.max_missing_days)))
    return rep
