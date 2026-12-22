"""Notifier base: the throttle / quiet-hours / heartbeat machinery shared by the live notifier.

Neutral, trimmed version of the original observer: the ledger-tailing and account-snapshot parts of the original are not part of this package
(the live notifier pushes events instead of tailing files). Every entry point swallows every exception (logged, redacted)."""

from __future__ import annotations

import dataclasses
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

from tradingharness.timeutil import et_parts, iso_utc
from tradingharness.notify import messages as M
from tradingharness.notify.render import SEV_RANK, Message
from tradingharness.notify.sender import SafeLog, Sender
from tradingharness.notify.settings import NotifyConfig, quiet_window

__all__ = ["Notifier"]

NS_H = 3_600_000_000_000
NS_S = 1_000_000_000
THROTTLE_KEEP = 2000


class Notifier:
    def __init__(self, cfg: NotifyConfig, workdir, sender: Optional[Sender] = None, *, initial_equity: Optional[float] = None,
                 halts: Optional[Callable[[], Sequence]] = None, last_bar_ns: Optional[Callable[[], Optional[int]]] = None,
                 wall_ns: Callable[[], int] = time.time_ns, **_unused) -> None:
        self.cfg = cfg
        self.dir = Path(workdir)
        self.out = Path(cfg.out_dir) if cfg.out_dir else self.dir / "notify"
        self.sender = sender
        self.initial_equity = initial_equity
        self._halts, self._last_bar = halts, last_bar_ns
        self._wall = wall_ns
        self._ready = False
        self._held: list = []
        self._held_total = 0
        self.log = sender.log if sender is not None else SafeLog(None)
        self.errors = 0

    def close(self) -> None:
        try:
            if self._ready:
                self._save()
            if self.sender is not None:
                self.sender.close()
        except Exception:
            pass

    def _guard(self, where: str, fn, *a) -> None:
        try:
            fn(*a)
        except Exception as e:                            # nothing leaves the notifier
            self.errors += 1
            self.log.line(f"notifier error in {where}: {type(e).__name__}")

    def _call(self, fn):
        if fn is None:
            return None
        try:
            return fn()
        except Exception as e:
            self.log.line(f"provider failed: {type(e).__name__}")
            return None

    def _heartbeat(self, now_ns: int) -> None:
        h = self.cfg.heartbeat_hours
        if h <= 0 or not self.cfg.wants("heartbeat"):
            return
        d = self.state.d
        last = d.get("heartbeat_ns")
        if last is None:
            d["heartbeat_ns"] = now_ns                    # first poll: the clock starts, the first beat comes after one interval
            return
        if now_ns - last < h * NS_H:
            return
        d["heartbeat_ns"] = now_ns
        lb = self._call(self._last_bar)
        m = M.heartbeat(iso_utc(now_ns), last_bar_text=iso_utc(lb) if lb else "n/a", equity=d.get("last_equity"),
                        halts=self._call(self._halts) or (), stats=self.sender.stats if self.sender is not None else {})
        self._submit(m)

    # ------------------------------------------------------------------ filtering, quiet hours, throttling
    def _in_quiet(self, now_ns: int) -> bool:
        q = quiet_window(self.cfg)
        if q is None:
            return False
        minute = et_parts(now_ns)[0]
        a, b = q
        return (a <= minute < b) if a <= b else (minute >= a or minute < b)

    def _emit(self, m: Message, now_ns: int) -> None:
        cfg = self.cfg
        if not cfg.wants(m.mtype):
            return
        if m.mtype == "events" and SEV_RANK[m.severity] < SEV_RANK[cfg.min_severity]:
            return
        if m.mtype == "events" and m.severity != "critical" and self._in_quiet(now_ns):
            self._held_total += 1
            if len(self._held) < cfg.quiet_digest_max:
                self._held.append(m)
            return
        if m.key:
            tab = self.state.d["throttle"]
            win = (cfg.critical_repeat_seconds if m.severity == "critical" else cfg.throttle_seconds) * NS_S
            ent = tab.get(m.key)
            if ent is not None and 0 <= now_ns - ent[0] < win:
                ent[1] += 1
                return
            if ent is not None and ent[1] > 0:
                m = dataclasses.replace(m, lines=m.lines + (f"(+{ent[1]} similar suppressed)",))
            tab[m.key] = [now_ns, 0]
            if len(tab) > THROTTLE_KEEP:
                for k in sorted(tab, key=lambda k: tab[k][0])[: THROTTLE_KEEP // 2]:
                    del tab[k]
        self._submit(m)

    def _release_quiet(self, now_ns: int) -> None:
        if self._held_total and not self._in_quiet(now_ns):
            items, total = self._held, self._held_total
            self._held, self._held_total = [], 0
            self._submit(M.digest_message(items, total))

    def _submit(self, m: Message) -> None:
        if self.sender is not None:
            self.sender.submit(m)
