"""Launcher configuration (strict: unknown keys are errors, because a misspelt safety key must not silently fall back to a default).

Neutral subset of the original configuration module: only the pieces the swing launcher and runner need (``ConfigError``, ``bot_dir``,
``LauncherConfig`` and ``load_bots_config``). The per-bot loader of the original (a different, prop-firm era schema) is not part of this package."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

__all__ = ["ConfigError", "LauncherConfig", "load_bots_config", "load_bot_config", "bot_dir"]


class ConfigError(ValueError):
    pass


def bot_dir(state_dir, name: str) -> Path:
    return Path(state_dir) / "bots" / name


def _check_keys(section: str, d: dict, known: set) -> None:
    extra = sorted(set(d) - known)
    if extra:
        raise ConfigError(f"unknown key(s) in [{section}]: {extra}")


def _path(base: Path, p) -> Path:
    q = Path(p)
    return q if q.is_absolute() else (base / q)


def load_bot_config(path):
    """Not available in this package: the swing launcher overrides every use of it with its own loader."""
    raise ConfigError("load_bot_config is not part of this package; use the swing config loader")


@dataclass(frozen=True)
class LauncherConfig:
    path: Path
    state_dir: Path
    bots: tuple                  # bot.toml paths
    max_restarts: int = 5
    restart_window_s: float = 600.0
    backoff_base_s: float = 1.0
    backoff_cap_s: float = 60.0
    poll_s: float = 1.0
    stop_grace_s: float = 30.0
    command: Optional[tuple] = None          # override of the bot command; "{config}" is replaced (tests use stubs)


def load_bots_config(path) -> LauncherConfig:
    p = Path(path)
    try:
        d = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{p}: {e}") from None
    _check_keys("top level", d, {"launcher", "bot"})
    la = dict(d.get("launcher", {}))
    _check_keys("launcher", la, {"state_dir", "max_restarts", "restart_window_s", "backoff_base_s", "backoff_cap_s", "poll_s", "stop_grace_s", "command"})
    rows = d.get("bot", [])
    if not rows:
        raise ConfigError("bots.toml needs at least one [[bot]] config = \"path\"")
    bots = []
    for r in rows:
        _check_keys("bot", r, {"config"})
        bots.append(_path(p.parent, r["config"]))
    cmd = tuple(la["command"]) if "command" in la else None
    return LauncherConfig(p, _path(p.parent, la.get("state_dir", "state")), tuple(bots), int(la.get("max_restarts", 5)),
                          float(la.get("restart_window_s", 600)), float(la.get("backoff_base_s", 1)), float(la.get("backoff_cap_s", 60)),
                          float(la.get("poll_s", 1)), float(la.get("stop_grace_s", 30)), cmd)
