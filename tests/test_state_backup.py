"""state_backup: atomic backup, checksum verification, restore dry run and real restore, on SYNTHETIC state made by the real ledger / guard / journal classes."""
import datetime as dt
import json
import os
import shutil

import pytest

from tradingharness.live.control import write_kill
from tradingharness.orders import Fill
from tradingharness import state_backup as SBK
from tradingharness.clock import ManualClock, day_close_ns
from tradingharness.config import PortfolioLimits
from tradingharness.guard import LatchState, PortfolioGuard
from tradingharness.journal import TradeJournal
from tradingharness.ledger import Intent, IntentLedger

LIM = PortfolioLimits(max_daily_loss_pct=2.0, max_weekly_loss_pct=4.0, max_drawdown_pct=10.0, max_consecutive_losses=3, cooldown_days=2, gap_halt_pct=4.0)
NOW = day_close_ns(dt.date(2024, 1, 3))
NAME = "swingbot"


def make_state(root, with_kill=False, latch=False):
    """A realistic little state tree under ``root``: ledger, guard, journal (one closed trade), equity rows, audit."""
    root.mkdir(parents=True, exist_ok=True)
    led = IntentLedger(root / "ledger.json")
    led.set("MES", Intent("MES", 2, 4990.0, dt.date(2024, 1, 2), "plumbing", "MESH4"))
    clock = ManualClock(NOW)
    g = PortfolioGuard(LIM, root / "guard.json", clock, state_dir=root / "control", name=NAME)
    if latch:
        g.on_equity(NOW, 5000.0)
        g.on_equity(NOW + 1, 4000.0)                                     # a 20% fall: a hard latch
    j = TradeJournal(root / "journal", lambda s: 5.0, 1.25)
    j.on_fill(Fill("o1", 1, 5000.0, 1, 1, "MES", reason="signal"))
    j.on_fill(Fill("o2", 2, 5010.0, 1, -1, "MES", reason="signal"))
    (root / "equity.jsonl").write_text(json.dumps({"day": "2024-01-03", "journal_equity": 5047.5}) + "\n", encoding="utf-8")
    (root / "audit.jsonl").write_text(json.dumps({"kind": "x"}) + "\n", encoding="utf-8")
    if with_kill:
        write_kill(root / "control", NAME, flatten=True, reason="test", ts_ns=NOW)
    return root


def files_of(root, **kw):
    return SBK.standard_files(root, ledger=root / "ledger.json", guard=root / "guard.json", journal_dir=root / "journal", equity=root / "equity.jsonl",
                              audit=root / "audit.jsonl", bot_control_dir=root / "control" / "bots" / NAME, **kw)


@pytest.fixture()
def state(tmp_path):
    return make_state(tmp_path / "state")


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()} if root.exists() else {}


def test_backup_writes_manifest_with_checksums_and_verifies(state, tmp_path):
    out = SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW)
    m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    roles = {e["role"] for e in m["files"]}
    assert roles == {"ledger", "guard", "journal_state", "journal_trades", "equity"} and m["label"] == "b1" and m["created_ns"] == NOW
    assert all(len(e["sha256"]) == 64 and e["size"] > 0 for e in m["files"])
    assert SBK.verify_backup(out) == [] and SBK.list_backups(tmp_path / "bk") == ["b1"]
    assert not (tmp_path / "bk" / "b1.partial").exists()


def test_audit_and_kill_files_are_included_when_asked(tmp_path):
    root = make_state(tmp_path / "s", with_kill=True)
    roles = {f.role for f in files_of(root, include_audit=True)}
    assert {"audit", "kill"} <= roles
    assert "audit" not in {f.role for f in files_of(root)}


def test_a_crash_while_copying_leaves_no_half_backup_and_the_label_stays_usable(state, tmp_path, monkeypatch):
    calls = {"n": 0}
    real = SBK._fsync_write

    def flaky(p, b):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk full")
        real(p, b)
    monkeypatch.setattr(SBK, "_fsync_write", flaky)
    with pytest.raises(SBK.BackupError, match="failed after"):
        SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW, retries=1)
    assert SBK.list_backups(tmp_path / "bk") == [] and not (tmp_path / "bk" / "b1").exists() and not (tmp_path / "bk" / "b1.partial").exists()
    monkeypatch.setattr(SBK, "_fsync_write", real)
    assert SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW).name == "b1"


def test_a_crash_at_the_final_rename_leaves_no_backup(state, tmp_path, monkeypatch):
    def boom(a, b):
        raise OSError("power cut")
    monkeypatch.setattr(SBK.os, "replace", boom)
    with pytest.raises(SBK.BackupError):
        SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW, retries=1)
    assert SBK.list_backups(tmp_path / "bk") == []


def test_an_existing_label_is_never_overwritten(state, tmp_path):
    SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW)
    before = tree(tmp_path / "bk")
    with pytest.raises(SBK.BackupError, match="already exists"):
        SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW + 1)
    assert tree(tmp_path / "bk") == before
    for bad in ("", "a/b", "x.partial"):
        with pytest.raises(SBK.BackupError):
            SBK.backup(state, files_of(state), tmp_path / "bk", bad, NOW)


def test_a_half_written_journal_line_fails_the_backup(state, tmp_path):
    with (state / "journal" / "trades.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"trade_id": "T0000')                                   # a writer died mid-append
    with pytest.raises(SBK.BackupError, match="not valid JSON"):
        SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW, retries=2)
    assert SBK.list_backups(tmp_path / "bk") == []


def test_a_file_changing_during_the_backup_is_retried_then_refused(state, tmp_path, monkeypatch):
    real = SBK._sha
    n = {"i": 0}

    def touch_then_sha(b):
        n["i"] += 1
        if n["i"] == 2:                                                    # a writer touches a source while the first pass is hashing
            p = state / "equity.jsonl"
            p.write_text(p.read_text(encoding="utf-8") + json.dumps({"day": "2024-01-04", "journal_equity": 1.0}) + "\n", encoding="utf-8")
        return real(b)
    monkeypatch.setattr(SBK, "_sha", touch_then_sha)
    out = SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW, retries=3)          # the retry sees a quiet tree and succeeds
    assert SBK.verify_backup(out) == [] and n["i"] > 2
    always = {"on": True}

    def always_touch(b):
        if always["on"]:
            p = state / "equity.jsonl"
            p.write_text(p.read_text(encoding="utf-8") + "{}\n", encoding="utf-8")
            os.utime(p, ns=(1, 1 + n["i"]))
            n["i"] += 1
        return real(b)
    monkeypatch.setattr(SBK, "_sha", always_touch)
    with pytest.raises(SBK.BackupError, match="changed"):
        SBK.backup(state, files_of(state), tmp_path / "bk", "b2", NOW, retries=2)


def test_a_file_outside_the_root_is_refused(state, tmp_path):
    other = tmp_path / "elsewhere.json"
    other.write_text("{}", encoding="utf-8")
    with pytest.raises(SBK.BackupError, match="not under the state root"):
        SBK.backup(state, [SBK.StateFile("other", other)], tmp_path / "bk", "b1", NOW)
    with pytest.raises(SBK.BackupError, match="nothing"):
        SBK.backup(state, [], tmp_path / "bk", "b1", NOW)


def test_corruption_and_manifest_tampering_are_detected(state, tmp_path):
    out = SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW)
    f = out / "files" / "ledger.json"
    f.write_bytes(f.read_bytes() + b" ")
    assert any("checksum mismatch ledger.json" in p for p in SBK.verify_backup(out))
    with pytest.raises(SBK.RestoreError, match="damaged"):
        SBK.restore(out, tmp_path / "new")
    out2 = SBK.backup(state, files_of(state), tmp_path / "bk", "b2", NOW)
    m = json.loads((out2 / "manifest.json").read_text(encoding="utf-8"))
    m["files"][0]["sha256"] = "0" * 64
    (out2 / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    assert any("manifest checksum" in p for p in SBK.verify_backup(out2))
    (out2 / "files" / "guard.json").unlink()
    assert any("missing file guard.json" in p for p in SBK.verify_backup(out2))
    assert SBK.verify_backup(tmp_path / "nothing")[0].startswith("manifest unreadable")


def test_restore_dry_run_on_a_fresh_pc_writes_nothing(state, tmp_path):
    out = SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW)
    new = tmp_path / "new_pc" / "state"
    rep = SBK.restore(out, new)                                              # dry run is the default
    assert rep["dry_run"] and not rep["restored"] and {p["action"] for p in rep["plan"]} == {"NEW"}
    assert {p["role"] for p in rep["plan"]} == {"ledger", "guard", "journal_state", "journal_trades", "equity"}
    assert not new.exists()                                                   # not even the directory was created


def test_restore_dry_run_on_an_existing_tree_changes_no_byte(state, tmp_path):
    out = SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW)
    j = TradeJournal(state / "journal", lambda s: 5.0, 1.25)
    j.on_fill(Fill("o3", 3, 5020.0, 1, 1, "MES", reason="signal"))             # the live tree moves on after the backup
    before = tree(state)
    rep = SBK.restore(out, state)
    actions = {p["rel"]: p["action"] for p in rep["plan"]}
    assert actions["journal/journal_state.json"] == "DIFFERS" and actions["ledger.json"] == "IDENTICAL"
    assert any("would be replaced" in w for w in rep["warnings"])
    assert tree(state) == before


def test_real_restore_needs_confirmation_then_rebuilds_a_working_state(state, tmp_path):
    out = SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW)
    new = tmp_path / "new_pc" / "state"
    with pytest.raises(SBK.RestoreError, match="confirm_stopped"):
        SBK.restore(out, new, dry_run=False)
    assert not new.exists()
    rep = SBK.restore(out, new, dry_run=False, confirm_stopped=True)
    assert rep["restored"]
    for rel in ("ledger.json", "guard.json", "journal/trades.jsonl", "journal/journal_state.json", "equity.jsonl"):
        assert (new / rel).read_bytes() == (state / rel).read_bytes()
    # the restored files load through the real classes
    assert IntentLedger(new / "ledger.json").get() == IntentLedger(state / "ledger.json").get()
    j = TradeJournal(new / "journal", lambda s: 5.0, 1.25)
    assert [t["trade_id"] for t in j.closed] == ["T00001"] and j.closed[0]["net_usd"] == pytest.approx(50.0 - 2.5)
    g = PortfolioGuard(LIM, new / "guard.json", ManualClock(NOW), state_dir=new / "control", name=NAME)
    assert g.latched is LatchState.NONE                                      # intact, not tampered (the integrity hash survived the copy)
    assert not any(p.name.endswith((".tmp", ".restore.tmp")) for p in new.rglob("*"))


def test_real_restore_keeps_copies_of_what_it_replaces_and_never_deletes(state, tmp_path):
    out = SBK.backup(state, files_of(state), tmp_path / "bk", "b1", NOW)
    j = TradeJournal(state / "journal", lambda s: 5.0, 1.25)
    j.on_fill(Fill("o3", 3, 5020.0, 1, 1, "MES", reason="signal"))
    newer = (state / "journal" / "journal_state.json").read_bytes()
    extra = state / "something_else.txt"
    extra.write_text("keep me", encoding="utf-8")
    SBK.restore(out, state, dry_run=False, confirm_stopped=True)
    assert (state / ".pre_restore_b1" / "journal" / "journal_state.json").read_bytes() == newer
    assert extra.read_text(encoding="utf-8") == "keep me"
    assert (state / "journal" / "journal_state.json").read_bytes() != newer


def test_restoring_an_older_guard_over_a_hard_latch_is_refused_and_a_kill_file_survives(tmp_path):
    old = make_state(tmp_path / "old")                                       # latch NONE
    out = SBK.backup(old, files_of(old), tmp_path / "bk", "b1", NOW)
    cur = make_state(tmp_path / "cur", with_kill=True, latch=True)           # today: hard latch + KILL file
    assert PortfolioGuard(LIM, cur / "guard.json", ManualClock(NOW + 5), state_dir=cur / "control", name=NAME).latched is LatchState.FLATTEN_AND_HALT
    kill = cur / "control" / "bots" / NAME / "KILL"
    kill_bytes = kill.read_bytes()
    rep = SBK.restore(out, cur)
    assert any(w.startswith("LATCH WOULD BE LOOSENED") for w in rep["warnings"])
    guard_before = (cur / "guard.json").read_bytes()
    with pytest.raises(SBK.RestoreError, match="LATCH WOULD BE LOOSENED"):
        SBK.restore(out, cur, dry_run=False, confirm_stopped=True)
    assert (cur / "guard.json").read_bytes() == guard_before
    SBK.restore(out, cur, dry_run=False, confirm_stopped=True, allow_loosen_latch=True)      # an explicit human decision
    assert (cur / "guard.json").read_bytes() != guard_before and kill.read_bytes() == kill_bytes


def test_cli_backup_verify_and_restore_dry_run(state, tmp_path, capsys):
    bk = tmp_path / "bk"
    assert SBK.main(["backup", str(state), str(bk), "--ledger", "ledger.json", "--guard", "guard.json", "--journal-dir", "journal", "--equity", "equity.jsonl",
                     "--label", "cli1"]) == 0
    assert SBK.main(["verify", str(bk / "cli1")]) == 0
    capsys.readouterr()
    assert SBK.main(["restore", str(bk / "cli1"), str(tmp_path / "pc2")]) == 0
    out = capsys.readouterr().out
    assert "NEW" in out and "DRY RUN: nothing written" in out and not (tmp_path / "pc2").exists()
    assert SBK.main(["restore", str(bk / "cli1"), str(tmp_path / "pc2"), "--apply"]) == 2          # no confirmation flag
    assert SBK.default_label(NOW).startswith("state-2024")
    shutil.rmtree(bk / "cli1" / "files")
    assert SBK.main(["verify", str(bk / "cli1")]) == 1
