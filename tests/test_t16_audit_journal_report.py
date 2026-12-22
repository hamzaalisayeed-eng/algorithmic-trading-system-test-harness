"""Swing T16: audit log, trade journal, equity ledger / daily report, swing notifier messages, secrets redaction."""

import datetime as dt
import json
import os
import re

import pytest

from tradingharness.live.notify import NullNotifier
from tradingharness.notify.settings import NotifyConfig
from tradingharness.orders import BUY, SELL, EventKind, BrokerEvent, Fill, Role
from tradingharness import secrets as S
from tradingharness.audit import SwingAuditLog
from tradingharness.journal import TradeJournal, exit_reason_of_fill
from tradingharness.notifier import SwingNotifier, build_swing_notifier, heartbeat_age_s, msg_daily_summary, msg_gap_event, msg_gateway, msg_margin_warning, msg_stop_missing, write_heartbeat
from tradingharness.recorder import SwingRecorder
from tradingharness.reporting import cents, usd2
from tests.t16_run import SYM, engine_files, run_fake, snap_bytes

MULT = 5.0


def fill(side, qty, px, ts, reason="market", sym="MES"):
    return Fill("c", ts, px, qty, side, sym, Role.ENTRY, reason)


def jrnl(tmp_path, fee=0.0):
    return TradeJournal(tmp_path / "j", lambda s: MULT, fee)


# ------------------------------------------------------------------------------------------------------------ journal
def test_journal_row_contents_slippage_r_multiple_and_costs(tmp_path):
    j = jrnl(tmp_path, fee=1.0)
    j.intend("MES", strategy="s1", side=BUY, qty=2, intended_entry=100.0, stop=98.0, signal_day="2024-01-02", snapshot={"ibs": 0.1, "close": 100.0},
             now_ns=5, predicted_entry=100.25)
    j.on_fill(fill(BUY, 2, 100.5, 10))
    j.set_stop("MES", 99.0, "tighten", 12)
    j.expect_exit("MES", "signal")
    j.on_fill(fill(SELL, 2, 103.0, 20))
    (t,) = j.closed
    assert t["strategy"] == "s1" and t["snapshot"] == {"close": 100.0, "ibs": 0.1} and t["signal_day"] == "2024-01-02"
    assert t["actual_entry"] == 100.5 and t["entry_slippage_pts"] == 0.5 and t["entry_slippage_usd"] == 0.5 * 2 * MULT
    assert t["gross_usd"] == 2 * MULT * 2.5 and t["costs_usd"] == 4.0 and t["net_usd"] == 25.0 - 4.0
    assert t["exit_reason"] == "signal"
    assert [h[2] for h in t["stop_history"]] == ["initial", "tighten"]
    assert t["risk_usd"] == abs(100.5 - 98.0) * 2 * MULT and t["r_multiple"] == round(21.0 / (2.5 * 2 * MULT), 10)
    assert t["model_gap_entry_pts"] == 0.25                      # actual 100.5 vs predicted 100.25, adverse for a long
    assert not j.open and j.open_positions() == {}


def test_journal_short_exit_reasons_scale_in_and_flip(tmp_path):
    j = jrnl(tmp_path)
    j.on_fill(fill(SELL, 1, 100.0, 1))
    j.on_fill(fill(SELL, 1, 102.0, 2))                           # scale in: avg 101
    assert j.open["MES"]["avg_entry"] == 101.0 and j.open_positions() == {"MES": -2}
    j.on_fill(fill(BUY, 3, 100.0, 3, reason="stop"))             # closes 2 (gross +2*5*1) and flips to +1
    assert len(j.closed) == 1 and j.closed[0]["exit_reason"] == "stop" and j.closed[0]["gross_usd"] == 10.0
    assert j.open_positions() == {"MES": 1} and j.open["MES"]["avg_entry"] == 100.0
    j.on_fill(fill(SELL, 1, 90.0, 4, reason="gap_stop"))
    assert j.closed[1]["exit_reason"] == "gap_stop" and j.closed[1]["gross_usd"] == -50.0 and j.closed[1]["strategy"] == "unknown"


def test_exit_reason_mapping(tmp_path):
    assert exit_reason_of_fill("stop", "signal") == "stop" and exit_reason_of_fill("gap_stop", None) == "gap_stop"
    assert exit_reason_of_fill("market", "roll") == "roll" and exit_reason_of_fill("flatten", None) == "manual"
    assert exit_reason_of_fill("market", "bogus") == "manual"
    with pytest.raises(ValueError):
        jrnl(tmp_path).expect_exit("MES", "bogus")


def test_journal_survives_restart_and_never_rewrites_closed_rows(tmp_path):
    j = jrnl(tmp_path)
    j.intend("MES", strategy="s", side=BUY, qty=1, intended_entry=100.0, stop=95.0, signal_day="d", snapshot={}, now_ns=1)
    j.on_fill(fill(BUY, 1, 100.0, 2))
    j2 = jrnl(tmp_path)                                          # a restart with the position open
    assert j2.open_positions() == {"MES": 1} and j2.open["MES"]["initial_stop"] == 95.0
    j2.on_fill(fill(SELL, 1, 101.0, 3))
    j3 = jrnl(tmp_path)
    assert len(j3.closed) == 1 and j3.closed[0]["net_usd"] == 5.0 and j3.open == {}
    assert len((tmp_path / "j" / "trades.jsonl").read_text().splitlines()) == 1


def test_open_pnl_and_realized_views(tmp_path):
    j = jrnl(tmp_path, fee=0.5)
    j.on_fill(fill(BUY, 2, 100.0, 1))
    assert j.open_pnl({"MES": 101.0}) == 2 * MULT * 1.0 and j.fees_upto(1) == 1.0 and j.realized_net_upto(1) == -1.0
    assert j.realized_net_upto(0) == 0.0


# ------------------------------------------------------------------------------------------------------------ the 250-day fake run
@pytest.fixture(scope="module")
def run250(tmp_path_factory):
    wd = tmp_path_factory.mktemp("run250")
    rec, broker, n = run_fake(wd, n_days=250, seed=11, fee=0.0)
    return wd, rec, broker, n


def test_equity_reproduced_to_the_cent_every_day(run250):
    wd, rec, broker, n = run250
    assert len(rec.ledger.rows) == 250
    assert rec.ledger.max_abs_diff_cents() == 0
    assert all(r.diff_cents == 0 for r in rec.ledger.rows)
    assert len(rec.journal.closed) >= 20 and n >= 20
    reasons = {t["exit_reason"] for t in rec.journal.closed}
    assert {"stop", "signal"} <= reasons
    # the same, parsed from the REPORT files (what the user reads)
    reports = sorted((wd / "reports").glob("swing_daily_*.md"))
    assert len(reports) == 250
    for p, row in zip(reports, rec.ledger.rows):
        txt = p.read_text(encoding="utf-8")
        j = re.search(r"equity \(rebuilt from the trade journal\): (\S+) USD", txt).group(1)
        b = re.search(r"equity \(broker\): (\S+) USD", txt).group(1)
        assert j == b == usd2(row.broker_equity), p.name
        assert "difference to the cent: 0 cents" in txt


def test_last_equity_equals_start_plus_all_closed_trades_net(run250):
    _wd, rec, broker, _ = run250
    net = sum(t["net_usd"] for t in rec.journal.closed)
    open_pnl = rec.ledger.rows[-1].open_pnl
    assert cents(50_000.0 + net + open_pnl) == cents(broker.account_state().equity)


def test_fee_run_reproduces_with_journal_costs_added_back(tmp_path):
    rec, broker, _ = run_fake(tmp_path, n_days=120, seed=3, fee=1.25)
    assert rec.ledger.max_abs_diff_cents() == 0
    assert rec.ledger.rows[-1].fees_cum > 0
    assert cents(rec.ledger.rows[-1].journal_equity) == cents(broker.account_state().equity - rec.ledger.rows[-1].fees_cum)
    assert all(t["costs_usd"] > 0 for t in rec.journal.closed)


def test_run_is_deterministic_and_reports_show_stop_distance_and_gap(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    ra, ba, _ = run_fake(a, n_days=90, seed=5)
    rb, bb, _ = run_fake(b, n_days=90, seed=5)
    assert engine_files(a) == engine_files(b) and snap_bytes(ba) == snap_bytes(bb)
    txt = "\n".join(p.read_text(encoding="utf-8") for p in sorted((a / "reports").glob("*.md")))
    assert "| dist pts |" in txt and "## Trades closed today" in txt


def test_audit_rows_exist_for_fills_marks_and_journal(run250):
    wd, rec, _b, _ = run250
    kinds = {r["kind"] for r in rec.audit.rows}
    assert {"fill", "equity_mark", "report", "journal_open", "journal_close"} <= kinds
    assert sum(1 for r in rec.audit.rows if r["kind"] == "equity_mark") == 250
    assert all(isinstance(r["t"], int) for r in rec.audit.rows)             # time only from the injected clock


# ------------------------------------------------------------------------------------------------------------ notifier: on / off / failing
class FailingInner:
    def __init__(self):
        self.calls = 0

    def event(self, *a, **k):
        self.calls += 1
        raise RuntimeError("notifier exploded")

    def swing_daily(self, *a, **k):
        self.calls += 1
        raise OSError("disk full")

    def close(self):
        raise RuntimeError("close failed")


def test_engine_output_byte_identical_with_notifier_off_on_and_failing(tmp_path):
    n = 120
    off_dir, on_dir, bad_dir = tmp_path / "off", tmp_path / "on", tmp_path / "bad"
    r_off, b_off, _ = run_fake(off_dir, SwingNotifier(NullNotifier()), n_days=n, seed=21)
    cfg = NotifyConfig(enabled=True, dry_run=True, min_severity="info", throttle_seconds=0.0, critical_repeat_seconds=0.0, max_per_minute=25)
    on = build_swing_notifier(cfg, tmp_path / "notify_wd", bot_name="t16", wall_ns=lambda: 1_700_000_000_000_000_000)
    r_on, b_on, _ = run_fake(on_dir, on, n_days=n, seed=21)
    bad = SwingNotifier(FailingInner())
    r_bad, b_bad, _ = run_fake(bad_dir, bad, n_days=n, seed=21)
    f_off, f_on, f_bad = engine_files(off_dir), engine_files(on_dir), engine_files(bad_dir)
    assert f_off.keys() == f_on.keys() == f_bad.keys() and len(f_off) > 120
    assert f_off == f_on == f_bad, [k for k in f_off if not (f_off[k] == f_on[k] == f_bad[k])]
    assert snap_bytes(b_off) == snap_bytes(b_on) == snap_bytes(b_bad)
    assert bad.errors > 100 and bad.inner.calls > 100                       # it really failed, every time, and nothing leaked
    assert "daily_summary" in on.sent and on.errors == 0                    # the live (dry-run) notifier really received messages
    assert (tmp_path / "notify_wd").exists()


def test_notifier_never_raises_even_for_unserialisable_input():
    class Weird:
        def event(self, *a, **k):
            raise ValueError("x")
    n = SwingNotifier(Weird())
    n.send(msg_stop_missing("MES", 1, "restore"), 1)
    n.send(msg_daily_summary("2024-01-02", equity=1.0, day_pnl=0.0, n_trades=0), 1)
    assert n.errors == 2 and n.sent == []


# ------------------------------------------------------------------------------------------------------------ messages
def test_message_builders_severity_and_content():
    m = msg_daily_summary("2024-03-01", equity=5012.5, day_pnl=-12.25, n_trades=1,
                          positions=[{"symbol": "MES", "qty": 2, "dist_pts": 30.0, "dist_pct": 0.6}, {"symbol": "MNQ", "qty": -1, "dist_pts": None, "dist_pct": None}],
                          margin={"init": 2400.0, "maint": 2200.0, "excess": 2800.0, "leverage": 1.5})
    assert m.severity == "info" and any("NONE" in x for x in m.lines) and any("0.60%" in x for x in m.lines) and any("leverage 1.50x" in x for x in m.lines)
    assert msg_stop_missing("MES", 1, "restore").severity == "critical"
    assert msg_gap_event("MES", 0.5, False).severity == "warning" and msg_gap_event("MES", 0.5, True, 4900.0).severity == "critical"
    assert msg_gap_event("MES", -3.0, False).severity == "critical"
    assert msg_margin_warning(300.0, 5000.0, 20.0).severity == "critical" and msg_margin_warning(800.0, 5000.0, 20.0).severity == "warning"
    assert msg_gateway(True).severity == "info" and msg_gateway(False, "no events 10 min").severity == "critical"


def test_heartbeat_file_and_missing_heartbeat_alert(tmp_path):
    hb = tmp_path / "hb.json"
    n = SwingNotifier()
    assert n.check_heartbeat(hb, 10**9, 60) is False and n.sent == ["heartbeat_missing"]          # no file at all
    write_heartbeat(hb, 100 * 10**9, state="eod_done", day="2024-01-02")
    assert heartbeat_age_s(hb, 130 * 10**9) == 30.0
    n2 = SwingNotifier()
    assert n2.check_heartbeat(hb, 130 * 10**9, 60) is True and n2.sent == []
    assert n2.check_heartbeat(hb, 400 * 10**9, 60) is False and n2.sent == ["heartbeat_missing"]


def test_recorder_announcements_write_audit_rows_then_notify(tmp_path):
    clock = {"t": 1_000}
    sent = []
    class Spy:
        def event(self, sev, title, lines, **k):
            sent.append((sev, title))
    rec = SwingRecorder(tmp_path, bot_name="b", start_balance=5000.0, multiplier_of=lambda s: 5.0, now_ns=lambda: clock["t"], notifier=SwingNotifier(Spy()))
    rec.stop_missing("MES", 1, "restore")
    rec.reconcile_mismatch(["extra MNQ +1"])
    rec.guard_latch("NO_NEW_ENTRIES", "daily loss")
    rec.gateway(False, "no events")
    rec.roll_due("MES", "2025-03-21", 5)
    rec.rolled("MES", "MESH5", "MESM5")
    assert [r["kind"] for r in rec.audit.rows] == ["stop_missing", "reconcile_mismatch", "guard_latch", "gateway_down", "roll_plan", "rolled"]
    assert [s[0] for s in sent] == ["critical", "critical", "critical", "critical", "warning", "info"] and rec.latch == "NO_NEW_ENTRIES"


def test_duplicate_fill_events_are_applied_once(tmp_path):
    rec = SwingRecorder(tmp_path, bot_name="b", start_balance=5000.0, multiplier_of=lambda s: 5.0, now_ns=lambda: 1)
    ev = BrokerEvent(EventKind.FILL, 5, "c", 100.0, 1, BUY, "MES", seq=7, fill=Fill("c", 5, 100.0, 1, BUY, "MES"))
    rec.on_event(ev)
    rec.on_event(ev)
    assert rec.journal.open_positions() == {"MES": 1}


# ------------------------------------------------------------------------------------------------------------ secrets
HOOK = "https://example.invalid/webhook/PLACEHOLDER"


def test_redaction_in_audit_journal_report_and_notifier(tmp_path):
    S.clear_registry()
    S.register_secret("DX7654321")
    S.register_secret("supersecretvalue")
    try:
        sent = []
        class Spy:
            def event(self, sev, title, lines, **k):
                sent.append((title, lines))
        rec = SwingRecorder(tmp_path, bot_name="b", start_balance=5000.0, multiplier_of=lambda s: 5.0, now_ns=lambda: 7,
                            notifier=SwingNotifier(Spy()), notes=("account DX7654321 via " + HOOK,))
        rec.audit.write("startup", account="DX7654321", url=HOOK, nested={"a": ["token=abcd1234", "Bearer abcdefghijklmnop"]}, ibkr="DU1234567")
        rec.journal.intend("MES", strategy="s", side=BUY, qty=1, intended_entry=100.0, stop=99.0, signal_day="d",
                           snapshot={"note": "supersecretvalue", "hook": HOOK}, now_ns=1)
        rec.on_event(BrokerEvent(EventKind.FILL, 5, "c", 100.0, 1, BUY, "MES", seq=1, fill=Fill("c", 5, 100.0, 1, BUY, "MES")))
        rec.on_event(BrokerEvent(EventKind.FILL, 6, "c2", 101.0, 1, SELL, "MES", seq=2, fill=Fill("c2", 6, 101.0, 1, SELL, "MES")))
        rec.stop_missing("MES DX7654321 " + HOOK, 1, "restore")
        import datetime as _d
        rec.end_of_day(_d.date(2024, 1, 2), 10, {"MES": 100.0}, 5000.0)
        rec.close()
        blob = b"".join(engine_files(tmp_path).values()).decode("utf-8")
        for secret in ("DX7654321", "DU1234567", "supersecretvalue", "AbCdEf-gh_IJKLmnopQRSTuvwx", "abcd1234", "abcdefghijklmnop"):
            assert secret not in blob, secret
        assert "***" in blob
        assert sent and all("DX7654321" not in t and "AbCdEf" not in t and all("DX7654321" not in x for x in ls) for t, ls in sent)
    finally:
        S.clear_registry()


def test_secrets_helpers():
    assert S.redact_text("password=hunter2") == "password=***"
    assert S.mask_id("DU1234567") == "***67" and S.mask_id("a") == "***"
    assert S.redact_obj({"k": ("DU1234567", 5)}) == {"k": ["***", 5]}


def test_audit_fsyncs_swing_kinds_and_not_heartbeat(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd))
    a = SwingAuditLog(tmp_path / "a.jsonl", lambda: 1)
    a.write("heartbeat")
    n0 = len(calls)
    a.write("stop_missing", symbol="MES")
    a.write("reconcile_mismatch", problems=[])
    a.write("fill", x=1)                                         # a kind the base log already syncs
    assert len(calls) - n0 == 3 and n0 == 0
    a.close()
