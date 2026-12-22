"""File-based control plane in the state directory: kill switch (per bot and global), halt marker, per-bot status.

Layout under ``<state_dir>``: ``KILL_ALL`` (global kill), ``bots/<name>/KILL`` (per-bot kill), ``bots/<name>/HALTED.json`` (a human-needed halt:
written for the exit codes 10 to 14, blocks a restart until cleared), ``bots/<name>/status.json`` (written by the bot, read by ``bot_status``).
Every file is small JSON written atomically. The wall clock is only used for the stamps the CLI writes (UTC ns).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from tradingharness.live.config import bot_dir

__all__ = ["write_stop", "clear_stop", "stop_requested", "AccountLock", "LockHeld", "KillRequest", "KillSwitch", "write_kill", "clear_kill", "write_halt_marker", "read_halt_marker", "clear_halt_marker", "write_json_atomic",
           "read_json", "StatusFile", "list_bots", "KILL_ALL", "KILL", "HALTED", "STATUS"]

KILL_ALL = "KILL_ALL"
KILL = "KILL"
HALTED = "HALTED.json"
STATUS = "status.json"


def write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, sort_keys=True, default=str), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path) -> Optional[dict]:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


@dataclass(frozen=True)
class KillRequest:
    scope: str                  # "bot" | "all"
    flatten: bool
    reason: str
    ts_ns: int
    path: str


def _kill_path(state_dir, name: Optional[str]) -> Path:
    return Path(state_dir) / KILL_ALL if name is None else bot_dir(state_dir, name) / KILL


def write_kill(state_dir, name: Optional[str], *, flatten: bool = True, reason: str = "", ts_ns: Optional[int] = None) -> Path:
    p = _kill_path(state_dir, name)
    write_json_atomic(p, {"flatten": bool(flatten), "reason": reason, "ts_ns": time.time_ns() if ts_ns is None else int(ts_ns),
                          "scope": "all" if name is None else "bot"})
    return p


def clear_kill(state_dir, name: Optional[str]) -> bool:
    p = _kill_path(state_dir, name)
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


class KillSwitch:
    """Polled by the runner every bar and tick. A file that exists but cannot be parsed still counts as a kill (flatten = True: unknown intent is the
    safe reading of a panic file)."""

    def __init__(self, state_dir, name: str) -> None:
        self.state_dir, self.name = Path(state_dir), name

    def check(self) -> Optional[KillRequest]:
        found = []
        for scope, p in (("all", self.state_dir / KILL_ALL), ("bot", bot_dir(self.state_dir, self.name) / KILL)):
            if p.exists():
                d = read_json(p)
                if d is None:
                    found.append(KillRequest(scope, True, "unreadable kill file", 0, str(p)))
                else:
                    found.append(KillRequest(scope, bool(d.get("flatten", False)), str(d.get("reason", "")), int(d.get("ts_ns", 0)), str(p)))
        if not found:
            return None
        return KillRequest(found[0].scope if len(found) == 1 else "all", any(k.flatten for k in found), "; ".join(k.reason for k in found if k.reason),
                           max(k.ts_ns for k in found), ",".join(k.path for k in found))


def write_halt_marker(state_dir, name: str, code: int, reason: str, ts_ns: int) -> Path:
    p = bot_dir(state_dir, name) / HALTED
    write_json_atomic(p, {"exit_code": int(code), "reason": reason, "ts_ns": int(ts_ns), "name": name})
    return p


def read_halt_marker(state_dir, name: str) -> Optional[dict]:
    return read_json(bot_dir(state_dir, name) / HALTED)


def clear_halt_marker(state_dir, name: str) -> bool:
    try:
        (bot_dir(state_dir, name) / HALTED).unlink()
        return True
    except FileNotFoundError:
        return False


class StatusFile:
    def __init__(self, state_dir, name: str) -> None:
        self.path = bot_dir(state_dir, name) / STATUS

    def write(self, obj: dict) -> None:
        write_json_atomic(self.path, obj)


STOP = "STOP"


def write_stop(state_dir, name: str, ts_ns: Optional[int] = None) -> Path:
    """Graceful stop request (the launcher uses it): the bot cancels its working entry orders, leaves protective brackets and exits 0."""

    p = bot_dir(state_dir, name) / STOP
    write_json_atomic(p, {"ts_ns": time.time_ns() if ts_ns is None else int(ts_ns)})
    return p


def clear_stop(state_dir, name: str) -> bool:
    try:
        (bot_dir(state_dir, name) / STOP).unlink()
        return True
    except FileNotFoundError:
        return False


def stop_requested(state_dir, name: str) -> bool:
    return (bot_dir(state_dir, name) / STOP).exists()


class LockHeld(RuntimeError):
    pass


class AccountLock:
    """One process per ACCOUNT (two processes on one account would double every order). An exclusive-create file keyed by the account id; refreshed by
    ``touch`` with every status write; a lock whose mtime is older than ``stale_s`` belongs to a dead process and is taken over."""

    def __init__(self, state_dir, account_id: int, stale_s: float = 120.0) -> None:
        self.path = Path(state_dir) / "locks" / f"account_{account_id}.lock"
        self.stale_s = stale_s
        self._held = False

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                self._held = True
                return
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    continue
                if age > self.stale_s:
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                raise LockHeld(f"another process holds {self.path} (touched {age:.0f} s ago): one process per account")
        raise LockHeld(f"could not take {self.path}")

    def touch(self) -> None:
        if self._held:
            try:
                os.utime(self.path, None)
            except OSError:
                pass

    def release(self) -> None:
        if self._held:
            try:
                self.path.unlink()
            except OSError:
                pass
            self._held = False


def list_bots(state_dir) -> list:
    root = Path(state_dir) / "bots"
    return sorted(p.name for p in root.iterdir() if p.is_dir()) if root.exists() else []
