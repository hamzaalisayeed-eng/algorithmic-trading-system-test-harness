"""GatewayWatchdog (T21): NOTIFY ONLY.

It reads the broker's ``health()`` (never raises for the IBKR adapter; any exception from the probe counts as "down") and, optionally, the bot's
heartbeat file, and sends a message through a ``SwingNotifier`` when the gateway has been unreachable for longer than ``down_after_s``.
That is ALL it does:

* it never reconnects, relaunches, logs in or types a 2FA code (a human does the weekly login, see ``research_results/swing_runbook.md``);
* it never touches an order, a position, a kill file or any state of the bot;
* it holds no subprocess / OS-automation imports (a test scans this file).

A quiet restart (the daily auto-restart takes a few minutes, IBKR timing UNVERIFIED) stays below ``down_after_s`` and produces no message. Every
instant comes from the injected clock.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from tradingharness.notifier import SwingNotifier, msg_gateway, heartbeat_age_s, msg_heartbeat_missing
from tradingharness.types import BrokerHealth

__all__ = ["WatchdogConfig", "WatchdogStatus", "GatewayWatchdog"]

NS = 1_000_000_000


@dataclass(frozen=True)
class WatchdogConfig:
    down_after_s: float = 600.0           # unreachable this long before the first message (the daily restart must not page anyone)
    renotify_after_s: float = 3600.0      # repeat the "still down" message at most this often
    heartbeat_path: Optional[str] = None  # the bot's heartbeat file (see tradingharness.notifier.write_heartbeat); None = not watched
    heartbeat_max_age_s: float = 129_600.0   # a daily bot: 36 hours without a heartbeat is wrong

    def __post_init__(self):
        if self.down_after_s < 0 or self.renotify_after_s <= 0 or self.heartbeat_max_age_s <= 0:
            raise ValueError("down_after_s >= 0, renotify_after_s > 0, heartbeat_max_age_s > 0")


@dataclass(frozen=True)
class WatchdogStatus:
    state: str                     # UP | SUSPECT (down, below the threshold) | DOWN (down, notified)
    down_for_s: float
    heartbeat_ok: Optional[bool]   # None = not watched
    sent: tuple = ()               # message kinds sent by this poll


class GatewayWatchdog:
    def __init__(self, probe: Callable[[], BrokerHealth], notifier: SwingNotifier, now_ns: Callable[[], int], cfg: WatchdogConfig = WatchdogConfig()) -> None:
        self.probe, self.notifier, self.now_ns, self.cfg = probe, notifier, now_ns, cfg
        self._down_since: Optional[int] = None
        self._notified_down = False
        self._last_down_msg: Optional[int] = None
        self._hb_alerted = False

    def poll(self) -> WatchdogStatus:
        now = int(self.now_ns())
        sent: list = []
        try:
            h = self.probe()
            up, detail = bool(h.connected), str(h.detail or "")
        except Exception as e:                                   # the probe failing is itself "down"
            up, detail = False, f"probe error: {type(e).__name__}"
        state, down_for = "UP", 0.0
        if up:
            if self._notified_down:
                self.notifier.send(msg_gateway(True, "reachable again"), now)
                sent.append("gateway_up")
            self._down_since, self._notified_down, self._last_down_msg = None, False, None
        else:
            if self._down_since is None:
                self._down_since = now
            down_for = (now - self._down_since) / NS
            state = "SUSPECT"
            if down_for >= self.cfg.down_after_s:
                state = "DOWN"
                due = (not self._notified_down) or (now - (self._last_down_msg or now)) / NS >= self.cfg.renotify_after_s
                if due:
                    self.notifier.send(msg_gateway(False, f"unreachable for {down_for / 60:.0f} min{(' (' + detail + ')') if detail else ''}; "
                                                         "see the runbook: a human must log in (2FA) if the weekly login is due"), now)
                    sent.append("gateway_down")
                    self._notified_down, self._last_down_msg = True, now
        hb_ok: Optional[bool] = None
        if self.cfg.heartbeat_path is not None:
            try:
                age = heartbeat_age_s(self.cfg.heartbeat_path, now)
            except Exception:
                age = None
            hb_ok = age is not None and age <= self.cfg.heartbeat_max_age_s
            if not hb_ok and not self._hb_alerted:
                self.notifier.send(msg_heartbeat_missing(float("inf") if age is None else age, self.cfg.heartbeat_max_age_s), now)
                sent.append("heartbeat_missing")
                self._hb_alerted = True
            elif hb_ok:
                self._hb_alerted = False
        return WatchdogStatus(state, down_for, hb_ok, tuple(sent))
