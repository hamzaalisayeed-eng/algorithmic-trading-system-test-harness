"""Swing audit log: the existing fsynced JSON-lines ``AuditLog`` (tradingharness.live.audit) with (a) the swing row kinds added to the fsync set and
(b) every string field redacted by ``tradingharness.secrets`` BEFORE it is serialised. Time comes only from the injected clock."""

from __future__ import annotations

import os

from tradingharness.live.audit import SYNC_KINDS, AuditLog
from tradingharness.secrets import redact_obj

__all__ = ["SwingAuditLog", "SWING_KINDS", "SWING_SYNC_KINDS"]

SWING_KINDS = frozenset({"eod_start", "eod_end", "signal", "intent", "stop_placed", "stop_moved", "stop_missing", "stop_restored", "roll_plan", "rolled",
                         "gap_event", "reconcile", "reconcile_mismatch", "guard_latch", "guard_release", "margin_warning", "gateway_down",
                         "gateway_up", "journal_open", "journal_close", "equity_mark", "report", "notify_error", "heartbeat"})
# rows that must survive a crash: everything that changes or explains an order or a position (heartbeat, report and notify_error need not)
SWING_SYNC_KINDS = frozenset({"signal", "intent", "stop_placed", "stop_moved", "stop_missing", "stop_restored", "roll_plan", "rolled", "gap_event",
                              "reconcile", "reconcile_mismatch", "guard_latch", "guard_release", "gateway_down", "gateway_up", "journal_open",
                              "journal_close", "equity_mark"})


class SwingAuditLog(AuditLog):
    def write(self, kind: str, **fields) -> dict:
        row = super().write(kind, **redact_obj(fields))
        if kind in SWING_SYNC_KINDS and kind not in SYNC_KINDS:
            try:
                os.fsync(self._fh.fileno())
            except OSError:
                pass
        return row
