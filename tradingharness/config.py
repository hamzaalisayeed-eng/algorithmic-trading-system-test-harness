"""Strict swing bot config (T1). Unknown keys, missing safety keys and out-of-range numbers are errors.

Account-label policy: ``paper`` or ``live``. A ``live`` label is refused unless ALL of these hold:
  * ``allow_live = true`` in the file,
  * ``live_confirm_account_id`` equals ``account_id`` (typed twice on purpose),
  * the file named by ``live_gate_file`` exists (the USER creates it by hand; no agent or script may create it).
The checks run in ``SwingBotConfig.__post_init__`` so a config object cannot be built around them.
No broker library is imported here and no network is touched.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from datetime import time
from pathlib import Path

__all__ = ["SwingConfigError", "LABELS", "MODES", "ORDER_STYLES", "RiskBudget", "PortfolioLimits", "DailySchedule", "SwingBotConfig",
           "load_swing_config", "parse_swing_config"]

LABELS = ("paper", "live")
MODES = ("shadow", "live")          # shadow = decisions and journal only, never an order
ORDER_STYLES = ("MOC", "limit_in_window", "market_in_window")


class SwingConfigError(ValueError):
    pass


def _need(section: str, d: dict, cls) -> dict:
    known = {f.name for f in fields(cls)}
    extra = sorted(set(d) - known)
    if extra:
        raise SwingConfigError(f"unknown key(s) in [{section}]: {extra}")
    missing = sorted(k for k in known if k not in d)
    if missing:
        raise SwingConfigError(f"missing key(s) in [{section}]: {missing} (safety keys have no silent default)")
    return d


def _num(section: str, k: str, v, lo: float, hi: float, inclusive_lo: bool = False):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise SwingConfigError(f"[{section}] {k} must be a number, got {v!r}")
    if not ((v >= lo) if inclusive_lo else (v > lo)) or v > hi:
        raise SwingConfigError(f"[{section}] {k}={v} outside {'[' if inclusive_lo else '('}{lo}, {hi}]")
    return float(v)


@dataclass(frozen=True)
class RiskBudget:
    risk_per_trade_pct: float            # of net liquidation
    max_total_open_risk_pct: float
    max_leverage: float                  # notional / net liquidation
    margin_buffer_pct: float             # excess liquidity share of equity that must remain after the trade
    min_liquidation_distance_pct: float
    max_positions: int

    def __post_init__(self):
        s = "risk"
        _num(s, "risk_per_trade_pct", self.risk_per_trade_pct, 0, 10)
        _num(s, "max_total_open_risk_pct", self.max_total_open_risk_pct, 0, 50)
        _num(s, "max_leverage", self.max_leverage, 0, 50)
        _num(s, "margin_buffer_pct", self.margin_buffer_pct, 0, 100, inclusive_lo=True)
        _num(s, "min_liquidation_distance_pct", self.min_liquidation_distance_pct, 0, 100, inclusive_lo=True)
        if isinstance(self.max_positions, bool) or not isinstance(self.max_positions, int) or not 1 <= self.max_positions <= 20:
            raise SwingConfigError(f"[risk] max_positions must be an integer 1..20, got {self.max_positions!r}")
        if self.risk_per_trade_pct > self.max_total_open_risk_pct:
            raise SwingConfigError("[risk] risk_per_trade_pct exceeds max_total_open_risk_pct")


@dataclass(frozen=True)
class PortfolioLimits:
    max_daily_loss_pct: float
    max_weekly_loss_pct: float
    max_drawdown_pct: float
    max_consecutive_losses: int
    cooldown_days: int
    gap_halt_pct: float

    def __post_init__(self):
        s = "portfolio"
        for k in ("max_daily_loss_pct", "max_weekly_loss_pct", "max_drawdown_pct", "gap_halt_pct"):
            _num(s, k, getattr(self, k), 0, 100)
        for k in ("max_consecutive_losses", "cooldown_days"):
            v = getattr(self, k)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise SwingConfigError(f"[portfolio] {k} must be an integer >= 0, got {v!r}")
        if self.max_consecutive_losses < 1:
            raise SwingConfigError("[portfolio] max_consecutive_losses must be >= 1")
        if not self.max_daily_loss_pct <= self.max_weekly_loss_pct <= self.max_drawdown_pct:
            raise SwingConfigError("[portfolio] need max_daily_loss_pct <= max_weekly_loss_pct <= max_drawdown_pct")


def _hhmm(s: str, v) -> time:
    try:
        h, m = str(v).split(":")
        return time(int(h), int(m))
    except Exception:
        raise SwingConfigError(f"[schedule] {s} must be 'HH:MM', got {v!r}") from None


@dataclass(frozen=True)
class DailySchedule:
    decision_time: time
    order_window_start: time
    order_window_end: time
    tz: str
    order_style: str

    def __post_init__(self):
        if self.order_style not in ORDER_STYLES:
            raise SwingConfigError(f"[schedule] order_style must be one of {ORDER_STYLES}, got {self.order_style!r}")
        if not self.order_window_start < self.order_window_end:
            raise SwingConfigError("[schedule] order window start must be before its end")
        if not isinstance(self.tz, str) or not self.tz:
            raise SwingConfigError("[schedule] tz must be a non-empty IANA zone name")
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(self.tz)
        except Exception:
            raise SwingConfigError(f"[schedule] unknown tz {self.tz!r}") from None

    @property
    def order_window(self) -> tuple:
        return (self.order_window_start, self.order_window_end)


@dataclass(frozen=True)
class SwingBotConfig:
    name: str
    account_id: str
    account_label: str
    allow_live: bool
    live_confirm_account_id: str
    live_gate_file: str
    mode: str
    state_dir: str
    symbols: tuple
    fee_profile: str
    risk: RiskBudget
    portfolio: PortfolioLimits
    schedule: DailySchedule
    raw: dict = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self):
        if not self.name or not all(c.isalnum() or c in "-_" for c in self.name):
            raise SwingConfigError(f"[bot] name must be alphanumeric/-/_, got {self.name!r}")
        if not isinstance(self.account_id, str) or not self.account_id.strip():
            raise SwingConfigError("[bot] account_id must be a non-empty string")
        if self.account_label not in LABELS:
            raise SwingConfigError(f"[bot] account_label must be one of {LABELS}, got {self.account_label!r}")
        if self.mode not in MODES:
            raise SwingConfigError(f"[bot] mode must be one of {MODES}, got {self.mode!r}")
        if not self.symbols:
            raise SwingConfigError("[bot] symbols must not be empty")
        if self.account_label == "live":
            if self.allow_live is not True:
                raise SwingConfigError("account_label 'live' refused: allow_live is not true")
            if self.live_confirm_account_id != self.account_id:
                raise SwingConfigError("account_label 'live' refused: live_confirm_account_id does not match account_id")
            if not self.live_gate_file or not Path(self.live_gate_file).is_file():
                raise SwingConfigError(f"account_label 'live' refused: live gate file missing ({self.live_gate_file!r}); the USER creates it")

    @property
    def is_live(self) -> bool:
        """True when real money is addressed (label live). T5 and the start-up checks use this."""
        return self.account_label == "live"


_BOT_KEYS = {"name", "account_id", "account_label", "allow_live", "live_confirm_account_id", "live_gate_file", "mode", "state_dir", "symbols", "fee_profile"}
_BOT_REQUIRED = {"name", "account_id", "account_label", "symbols", "fee_profile"}
_BOT_DEFAULTS = {"allow_live": False, "live_confirm_account_id": "", "live_gate_file": "", "mode": "shadow", "state_dir": "state/swing"}
_TOP = {"bot", "risk", "portfolio", "schedule"}


def parse_swing_config(d: dict, base: Path | None = None) -> SwingBotConfig:
    extra = sorted(set(d) - _TOP)
    if extra:
        raise SwingConfigError(f"unknown key(s) in top level: {extra}")
    for sec in _TOP:
        if sec not in d:
            raise SwingConfigError(f"missing section [{sec}]")
    b = dict(d["bot"])
    extra = sorted(set(b) - _BOT_KEYS)
    if extra:
        raise SwingConfigError(f"unknown key(s) in [bot]: {extra}")
    miss = sorted(_BOT_REQUIRED - set(b))
    if miss:
        raise SwingConfigError(f"missing key(s) in [bot]: {miss}")
    for k, v in _BOT_DEFAULTS.items():
        b.setdefault(k, v)
    if not isinstance(b["allow_live"], bool):
        raise SwingConfigError("[bot] allow_live must be a boolean")
    if not isinstance(b["symbols"], list) or not all(isinstance(s, str) for s in b["symbols"]):
        raise SwingConfigError("[bot] symbols must be a list of strings")
    gate = b["live_gate_file"]
    if gate and base is not None and not Path(gate).is_absolute():
        gate = str(base / gate)
    risk = RiskBudget(**_need("risk", dict(d["risk"]), RiskBudget))
    port = PortfolioLimits(**_need("portfolio", dict(d["portfolio"]), PortfolioLimits))
    sc = dict(d["schedule"])
    known = {"decision_time", "order_window_start", "order_window_end", "tz", "order_style"}
    extra = sorted(set(sc) - known)
    if extra:
        raise SwingConfigError(f"unknown key(s) in [schedule]: {extra}")
    miss = sorted(known - set(sc))
    if miss:
        raise SwingConfigError(f"missing key(s) in [schedule]: {miss}")
    sched = DailySchedule(_hhmm("decision_time", sc["decision_time"]), _hhmm("order_window_start", sc["order_window_start"]),
                          _hhmm("order_window_end", sc["order_window_end"]), sc["tz"], sc["order_style"])
    return SwingBotConfig(name=b["name"], account_id=str(b["account_id"]), account_label=b["account_label"], allow_live=b["allow_live"],
                          live_confirm_account_id=str(b["live_confirm_account_id"]), live_gate_file=gate, mode=b["mode"], state_dir=b["state_dir"],
                          symbols=tuple(b["symbols"]), fee_profile=b["fee_profile"], risk=risk, portfolio=port, schedule=sched, raw=d)


def load_swing_config(path) -> SwingBotConfig:
    p = Path(path)
    try:
        d = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise SwingConfigError(f"{p}: {e}") from None
    return parse_swing_config(d, p.parent)
