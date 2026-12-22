"""Swing launcher: one ``run_swing`` process per swing account, supervised with the SAME exit-code / halt-marker contract as ``tradingharness.live.launcher``.

Why a separate module: the unchanged ``tradingharness.live.launcher.Launcher`` loads every bot file with the prop-firm-era ``load_bot_config`` (a different schema) and
defaults to the ``run_bot`` command, so it cannot start a swing bot. This class SUBCLASSES it and replaces only the construction and the command; the restart
policy (``classify_exit``: clean 0, planned 20 restarted at once, human codes 2/10-14 never restarted, anything else = crash with capped exponential backoff and
a restart cap), the halt-marker check before every start, the STOP-file graceful stop and the summary are the inherited, tested code.

Safety rules of this module (tested):
  * it NEVER starts anything on import or construction, and ``main`` needs the explicit ``--start`` flag; there is no boot/startup/scheduler registration here;
  * it never creates, touches or deletes the live gate file or any gate file (a ``live`` bot config only loads when the USER created it);
  * one process per account: two bot configs with the same ``account_id`` or name are refused; all bots share one state directory;
  * it imports no prop-firm module and no broker library.

    python -m tradingharness.launcher --bots swing_bots.toml --start

``swing_bots.toml``: ``[launcher]`` (state_dir, max_restarts, restart_window_s, backoff_base_s, backoff_cap_s, poll_s, stop_grace_s, command) and one
``[[bot]] config = "path/to/swing_bot.toml"`` per account (the same strict keys as ``tradingharness.live.config.load_bots_config``).
"""
from __future__ import annotations

import argparse
import sys
import time
import tomllib
import zlib
from pathlib import Path
from typing import Callable, Optional

from tradingharness.live import EXIT_CONFIG
from tradingharness.live.config import ConfigError, LauncherConfig
from tradingharness.live.launcher import FAILED, NEEDS_HUMAN, BotProc, Launcher, classify_exit
from tradingharness.config import SwingConfigError, load_swing_config

__all__ = ["SwingLauncher", "load_swing_bots_config", "swing_command", "classify_exit", "main"]

_LAUNCHER_KEYS = {"state_dir", "max_restarts", "restart_window_s", "backoff_base_s", "backoff_cap_s", "poll_s", "stop_grace_s", "command"}


def swing_command(config_path) -> list:
    return [sys.executable, "-m", "tradingharness.run_swing", "--config", str(config_path)]


def _resolve(base: Path, p) -> Path:
    q = Path(p)
    return q if q.is_absolute() else base / q


def load_swing_bots_config(path) -> LauncherConfig:
    p = Path(path)
    try:
        d = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{p}: {e}") from None
    extra = sorted(set(d) - {"launcher", "bot"})
    if extra:
        raise ConfigError(f"unknown key(s) at top level: {extra}")
    la = dict(d.get("launcher", {}))
    extra = sorted(set(la) - _LAUNCHER_KEYS)
    if extra:
        raise ConfigError(f"unknown key(s) in [launcher]: {extra}")
    rows = d.get("bot", [])
    if not rows:
        raise ConfigError('swing bots file needs at least one [[bot]] config = "path"')
    bots = []
    for r in rows:
        if set(r) != {"config"}:
            raise ConfigError(f"[[bot]] takes exactly one key, 'config': {sorted(r)}")
        bots.append(_resolve(p.parent, r["config"]))
    cmd = tuple(la["command"]) if "command" in la else None
    return LauncherConfig(p, _resolve(p.parent, la.get("state_dir", "state")), tuple(bots), int(la.get("max_restarts", 5)), float(la.get("restart_window_s", 600)),
                          float(la.get("backoff_base_s", 1)), float(la.get("backoff_cap_s", 60)), float(la.get("poll_s", 1)), float(la.get("stop_grace_s", 30)), cmd)


class SwingLauncher(Launcher):
    """``Launcher`` over swing bot configs. Construction only READS and validates; nothing is spawned until ``start_all`` / ``run``."""

    def __init__(self, cfg: LauncherConfig, *, spawn: Optional[Callable] = None, now: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, on_event: Optional[Callable[[str, str, str], None]] = None) -> None:
        self.cfg = cfg
        import subprocess
        self.spawn = spawn or (lambda cmd: subprocess.Popen(cmd))
        self.now, self.sleep = now, sleep
        self.on_event = on_event or (lambda name, sev, text: None)
        self.bots: dict = {}
        self.log: list = []
        seen: dict = {}
        for p in cfg.bots:
            try:
                bc = load_swing_config(p)                  # refuses a live label without allow_live, confirm id and the user-created gate file
            except SwingConfigError as e:
                raise ConfigError(f"{p}: {e}") from None
            if bc.name in self.bots:
                raise ConfigError(f"two bot configs use the name {bc.name!r}")
            if bc.account_id in seen:
                raise ConfigError(f"bots {seen[bc.account_id]!r} and {bc.name!r} use the same account: one process per account")
            seen[bc.account_id] = bc.name
            if Path(bc.state_dir).resolve() != cfg.state_dir.resolve():          # run_swing resolves state_dir against its own cwd: use absolute paths
                raise ConfigError(f"bot {bc.name!r} has state_dir {bc.state_dir!r} but the launcher uses {cfg.state_dir}: every bot must share ONE state directory")
            self.bots[bc.name] = BotProc(bc.name, Path(p), zlib.crc32(bc.account_id.encode()) % 10**9)

    def command(self, bp: BotProc) -> list:
        if self.cfg.command:
            return [str(c).replace("{config}", str(bp.config)).replace("{name}", bp.name) for c in self.cfg.command]
        return swing_command(bp.config)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bots", required=True, help="swing_bots.toml")
    ap.add_argument("--start", action="store_true", help="REQUIRED to spawn anything; without it the files are only validated")
    a = ap.parse_args(argv)
    try:
        cfg = load_swing_bots_config(a.bots)
        la = SwingLauncher(cfg, on_event=lambda n, s, t: print(f"[{s}] {n}: {t}", flush=True))
    except ConfigError as e:
        print(f"configuration error: {e}", file=sys.stderr)
        return EXIT_CONFIG
    if not a.start:
        print(f"validated {len(la.bots)} swing bot(s): {sorted(la.bots)}; nothing started (pass --start to run them)")
        return 0
    la.run()
    return 1 if [b for b in la.bots.values() if b.state in (NEEDS_HUMAN, FAILED)] else 0


if __name__ == "__main__":
    sys.exit(main())
