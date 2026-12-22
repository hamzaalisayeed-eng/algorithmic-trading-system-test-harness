"""``[notify]`` configuration. Defaults: OFF, dry-run, events of severity warning and up, all four message types.

The table lives in the same TOML files as the rest of the paper configuration but is parsed HERE (``tradingharness/paper/config.py`` is not
touched, so no engine config digest can change).
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

__all__ = ["NotifyConfig", "NotifyConfigError", "load_notify_config", "notify_config_from_dict", "SEVERITIES", "TYPES", "FORMATS"]

SEVERITIES = ("info", "warning", "critical")
TYPES = ("daily_summary", "events", "prop_status", "heartbeat")
FORMATS = ("plain", "embed")
MAX_PER_MINUTE_CAP = 25                     # Discord allows about 30 per minute per webhook; we stay well below


class NotifyConfigError(ValueError):
    pass


@dataclass(frozen=True)
class NotifyConfig:
    enabled: bool = False
    dry_run: bool = True
    min_severity: str = "warning"
    types: tuple = TYPES
    format: str = "plain"
    quiet_hours_et: Optional[tuple] = None          # (start "HH:MM", end "HH:MM") in US/Eastern; criticals are never held
    heartbeat_hours: float = 24.0                   # 0 disables
    throttle_seconds: float = 600.0
    critical_repeat_seconds: float = 60.0
    max_per_minute: int = 20
    timeout_seconds: float = 5.0
    max_retries: int = 3
    queue_size: int = 50
    username: str = "the project"
    out_dir: Optional[str] = None                   # default: <engine workdir>/notify
    max_table_messages: int = 4
    quiet_digest_max: int = 50

    def __post_init__(self) -> None:
        if self.min_severity not in SEVERITIES:
            raise NotifyConfigError(f"min_severity must be one of {SEVERITIES}")
        bad = [t for t in self.types if t not in TYPES]
        if bad:
            raise NotifyConfigError(f"unknown message type(s) {bad}; known: {TYPES}")
        if self.format not in FORMATS:
            raise NotifyConfigError(f"format must be one of {FORMATS}")
        if not 1 <= self.max_per_minute <= MAX_PER_MINUTE_CAP:
            raise NotifyConfigError(f"max_per_minute must be 1..{MAX_PER_MINUTE_CAP} (Discord's limit is about 30 per minute)")
        if not 1.0 <= self.timeout_seconds <= 15.0:
            raise NotifyConfigError("timeout_seconds must be 1..15")
        if not 0 <= self.max_retries <= 6:
            raise NotifyConfigError("max_retries must be 0..6")
        if not 1 <= self.queue_size <= 500:
            raise NotifyConfigError("queue_size must be 1..500")
        if self.heartbeat_hours < 0 or self.throttle_seconds < 0:
            raise NotifyConfigError("heartbeat_hours and throttle_seconds must be >= 0")
        if self.quiet_hours_et is not None:
            if len(self.quiet_hours_et) != 2:
                raise NotifyConfigError("quiet_hours_et must be [start, end] as HH:MM")
            for s in self.quiet_hours_et:
                _hhmm(s)
        if not 1 <= self.max_table_messages <= 10:
            raise NotifyConfigError("max_table_messages must be 1..10")

    def wants(self, mtype: str) -> bool:
        return self.enabled and mtype in self.types


def _hhmm(s: str) -> int:
    try:
        h, m = str(s).split(":")
        h, m = int(h), int(m)
    except ValueError:
        raise NotifyConfigError(f"bad time {s!r}, expected HH:MM") from None
    if not (0 <= h < 24 and 0 <= m < 60):
        raise NotifyConfigError(f"bad time {s!r}, expected HH:MM")
    return h * 60 + m


def quiet_window(cfg: NotifyConfig) -> Optional[tuple]:
    q = cfg.quiet_hours_et
    return None if q is None else (_hhmm(q[0]), _hhmm(q[1]))


def notify_config_from_dict(d: Optional[dict]) -> NotifyConfig:
    d = dict(d or {})
    known = set(NotifyConfig.__dataclass_fields__)
    extra = sorted(set(d) - known)
    if extra:
        raise NotifyConfigError(f"unknown [notify] key(s): {extra}")
    if "types" in d:
        d["types"] = tuple(d["types"])
    if d.get("quiet_hours_et") is not None:
        d["quiet_hours_et"] = tuple(d["quiet_hours_et"])
    for k in ("enabled", "dry_run"):
        if k in d and not isinstance(d[k], bool):
            raise NotifyConfigError(f"{k} must be true or false")
    return NotifyConfig(**d)


def load_notify_config(path: str | Path) -> NotifyConfig:
    """The ``[notify]`` table of a TOML file (absent table = the inert defaults)."""

    return notify_config_from_dict(tomllib.loads(Path(path).read_text(encoding="utf-8")).get("notify"))
