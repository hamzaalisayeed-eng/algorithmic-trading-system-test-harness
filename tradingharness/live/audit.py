"""Durable audit log and persisted bot state.

``AuditLog``: one JSON line per order and decision (requests the strategy made, the engine's accept / reject reason, broker events, fills, halts, kills,
flattens, start-up check results). Time comes ONLY from the injected clock, so a replay on a fake clock reproduces the file exactly. Order-relevant
lines are flushed and fsynced. Secrets are redacted by the swing secrets module before a line is written.

``BotState``: what the bot expects the gateway to hold (positions, open order ids), its monitor state and last bar, replaced atomically after every
bar / order event; the start-up reconciliation compares the gateway with THIS (pre-registration section 3, check 6).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Optional

from tradingharness.secrets import redact_text as redact
from tradingharness.live.control import read_json, write_json_atomic

__all__ = ["AuditLog", "BotState", "SYNC_KINDS"]

SYNC_KINDS = frozenset({"order_request", "decision", "broker_event", "fill", "halt", "kill", "flatten", "flatten_verify", "escalation", "startup",
                        "adopt", "exit", "block", "release"})
MAX_ROWS = 200_000


class AuditLog:
    def __init__(self, path, now_ns: Callable[[], int], *, keep_rows: bool = True) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.now_ns = now_ns
        self.rows: list = [] if keep_rows else None            # type: ignore[assignment]
        self._fh = self.path.open("a", encoding="utf-8")

    def write(self, kind: str, **fields) -> dict:
        row = {"t": int(self.now_ns()), "kind": kind, **fields}
        line = redact(json.dumps(row, sort_keys=True, default=str))
        self._fh.write(line + "\n")
        self._fh.flush()
        if kind in SYNC_KINDS:
            try:
                os.fsync(self._fh.fileno())
            except OSError:
                pass
        if self.rows is not None and len(self.rows) < MAX_ROWS:
            self.rows.append(json.loads(line))
        return row

    def close(self) -> None:
        try:
            self._fh.close()
        except OSError:
            pass


class BotState:
    VERSION = 1

    def __init__(self, path) -> None:
        self.path = Path(path)

    def load(self) -> Optional[dict]:
        d = read_json(self.path)
        if d is None:
            return None
        if d.get("version") != self.VERSION:
            raise ValueError(f"{self.path}: unsupported state version {d.get('version')!r}")
        return d

    def save(self, *, positions: dict, open_orders: list, last_bar_ns: int, td: int, monitor: Optional[dict], extra: Optional[dict] = None) -> None:
        write_json_atomic(self.path, {"version": self.VERSION, "positions": {k: int(v) for k, v in positions.items() if v}, "open_orders": sorted(open_orders),
                                      "last_bar_ns": int(last_bar_ns), "td": int(td), "monitor": monitor, **(extra or {})})

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
