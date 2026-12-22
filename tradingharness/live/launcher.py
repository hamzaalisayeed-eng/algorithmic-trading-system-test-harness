"""The launcher: starts, monitors and stops the bot processes (``python -m tradingharness.live.launcher --bots bots.toml``). Pre-registration section 1.

It holds NO trading state. Restart policy by exit code (``tradingharness.live``): crash (1, signals, anything unlisted) is restarted with capped exponential backoff and
a cap of ``max_restarts`` inside ``restart_window_s`` (then FAILED); ``20`` (planned daily restart) is restarted at once; ``0`` is a clean stop; ``10`` kill switch,
``11`` rule halt, ``12`` start-up refused, ``13`` unverified flatten, ``14`` safety stop and ``2`` config error are NEVER restarted: the bot waits for a human. A bot
whose halt marker exists is not even started. Time and process control are injectable (tests use a fake spawn and a manual clock).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from tradingharness.live import EXIT_CONFIG, EXIT_NAMES, EXIT_OK, EXIT_PLANNED_RESTART, HUMAN_EXITS
from tradingharness.live.config import ConfigError, LauncherConfig, load_bot_config, load_bots_config
from tradingharness.live.control import read_halt_marker, write_stop

__all__ = ["Launcher", "BotProc", "classify_exit", "default_command", "main"]

RUNNING, BACKOFF, STOPPED, NEEDS_HUMAN, FAILED = "running", "backoff", "stopped", "needs_human", "failed"


def classify_exit(rc: Optional[int]) -> str:
    """-> ``clean`` | ``planned`` | ``human`` | ``crash``."""

    if rc == EXIT_OK:
        return "clean"
    if rc == EXIT_PLANNED_RESTART:
        return "planned"
    if rc in HUMAN_EXITS:
        return "human"
    return "crash"


def default_command(config_path) -> list:
    return [sys.executable, "-m", "tradingharness.live.run_bot", "--config", str(config_path)]


@dataclass
class BotProc:
    name: str
    config: Path
    account_id: int
    state: str = STOPPED
    proc: object = None
    starts: int = 0
    crashes: list = field(default_factory=list)       # monotonic stamps of recent crashes
    next_start: float = 0.0
    last_rc: Optional[int] = None
    note: str = ""


class Launcher:
    def __init__(self, cfg: LauncherConfig, *, spawn: Optional[Callable] = None, now: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, on_event: Optional[Callable[[str, str, str], None]] = None) -> None:
        self.cfg = cfg
        self.spawn = spawn or (lambda cmd: subprocess.Popen(cmd))
        self.now, self.sleep = now, sleep
        self.on_event = on_event or (lambda name, sev, text: None)
        self.bots: dict = {}
        self.log: list = []
        seen: dict = {}
        for p in cfg.bots:
            bc = load_bot_config(p)
            if bc.name in self.bots:
                raise ConfigError(f"two bot configs use the name {bc.name!r}")
            if bc.account_id in seen:
                raise ConfigError(f"bots {seen[bc.account_id]!r} and {bc.name!r} use the same account {bc.account_id}: one process per account")
            seen[bc.account_id] = bc.name
            if bc.state_dir.resolve() != cfg.state_dir.resolve():
                raise ConfigError(f"bot {bc.name!r} has state_dir {bc.state_dir} but the launcher uses {cfg.state_dir}: every bot must share ONE state directory "
                                  "(the cross-account guard and the request budget live there)")
            self.bots[bc.name] = BotProc(bc.name, Path(p), bc.account_id)

    def _event(self, name: str, sev: str, text: str) -> None:
        self.log.append((name, sev, text))
        try:
            self.on_event(name, sev, text)
        except Exception:
            pass

    def command(self, bp: BotProc) -> list:
        if self.cfg.command:
            return [str(c).replace("{config}", str(bp.config)).replace("{name}", bp.name) for c in self.cfg.command]
        return default_command(bp.config)

    # ------------------------------------------------------------------ control
    def start_all(self) -> None:
        for bp in self.bots.values():
            self._start(bp)

    def _start(self, bp: BotProc) -> None:
        m = read_halt_marker(self.cfg.state_dir, bp.name)
        if m is not None:
            bp.state, bp.note = NEEDS_HUMAN, f"halt marker present (exit {m.get('exit_code')}: {m.get('reason')})"
            self._event(bp.name, "critical", f"not started: {bp.note}; run `python -m tradingharness.scripts.kill_bots --bot {bp.name} --clear-halt` after checking the account")
            return
        bp.proc = self.spawn(self.command(bp))
        bp.state, bp.starts, bp.note = RUNNING, bp.starts + 1, ""
        self._event(bp.name, "info", f"started (start #{bp.starts})")

    def poll_once(self) -> None:
        t = self.now()
        for bp in self.bots.values():
            if bp.state == RUNNING and bp.proc is not None:
                rc = bp.proc.poll()
                if rc is None:
                    continue
                bp.last_rc, bp.proc = rc, None
                kind = classify_exit(rc)
                label = EXIT_NAMES.get(rc, f"exit {rc}")
                if kind == "clean":
                    bp.state, bp.note = STOPPED, "clean stop"
                    self._event(bp.name, "info", "stopped cleanly")
                elif kind == "planned":
                    self._event(bp.name, "info", "planned daily restart")
                    self._start(bp)
                elif kind == "human":
                    bp.state, bp.note = NEEDS_HUMAN, f"exit {rc}: {label}"
                    self._event(bp.name, "critical", f"NEEDS A HUMAN, not restarted: exit {rc} ({label})")
                else:
                    bp.crashes = [x for x in bp.crashes if t - x < self.cfg.restart_window_s] + [t]
                    if len(bp.crashes) > self.cfg.max_restarts:
                        bp.state, bp.note = FAILED, f"{len(bp.crashes)} crashes in {self.cfg.restart_window_s:g} s; giving up"
                        self._event(bp.name, "critical", f"FAILED: {bp.note} (last exit {rc})")
                    else:
                        back = min(self.cfg.backoff_cap_s, self.cfg.backoff_base_s * 2 ** (len(bp.crashes) - 1))
                        bp.state, bp.next_start, bp.note = BACKOFF, t + back, f"crash (exit {rc}); restart in {back:g} s"
                        self._event(bp.name, "warning", bp.note)
            elif bp.state == BACKOFF and t >= bp.next_start:
                self._start(bp)

    def run(self, max_polls: Optional[int] = None) -> None:
        self.start_all()
        n = 0
        try:
            while True:
                self.poll_once()
                n += 1
                if max_polls is not None and n >= max_polls:
                    return
                if all(b.state in (STOPPED, NEEDS_HUMAN, FAILED) for b in self.bots.values()):
                    return
                self.sleep(self.cfg.poll_s)
        except KeyboardInterrupt:
            self.stop_all()

    def stop_all(self) -> None:
        """Graceful: a STOP file per bot (entry orders cancelled, brackets left, exit 0), then terminate what did not exit within the grace time."""

        for bp in self.bots.values():
            if bp.state == RUNNING and bp.proc is not None:
                write_stop(self.cfg.state_dir, bp.name)
        t0 = self.now()
        while self.now() - t0 < self.cfg.stop_grace_s and any(b.proc is not None and b.proc.poll() is None for b in self.bots.values()):
            self.sleep(0.5)
        for bp in self.bots.values():
            if bp.proc is not None and bp.proc.poll() is None:
                try:
                    bp.proc.terminate()
                except Exception:
                    pass
                self._event(bp.name, "warning", "did not stop within the grace time: terminated (server-side brackets stay in place)")
            bp.state = STOPPED

    def summary(self) -> list:
        return [(b.name, b.state, b.starts, b.last_rc, b.note) for b in self.bots.values()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bots", required=True, help="bots.toml")
    a = ap.parse_args(argv)
    try:
        cfg = load_bots_config(a.bots)
        la = Launcher(cfg, on_event=lambda n, s, t: print(f"[{s}] {n}: {t}", flush=True))
    except ConfigError as e:
        print(f"configuration error: {e}", file=sys.stderr)
        return EXIT_CONFIG
    la.run()
    bad = [b for b in la.bots.values() if b.state in (NEEDS_HUMAN, FAILED)]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
