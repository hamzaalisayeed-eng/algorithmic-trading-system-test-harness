"""T17: swing runner. Fake world only (synthetic bars, FakeSwingBroker); no network, no broker library."""
from __future__ import annotations

import json
import datetime as dt

import pytest

from tradingharness.live import EXIT_CONFIG, EXIT_FLATTEN_FAILED, EXIT_KILLED, EXIT_OK, EXIT_PLANNED_RESTART, EXIT_RULE_HALT, EXIT_STARTUP
from tradingharness.live.control import read_halt_marker, write_kill, write_stop
from tradingharness.live.launcher import classify_exit
from tradingharness import run_swing as RS
from tradingharness.config import SwingConfigError, parse_swing_config


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    return RS.run_demo(tmp_path_factory.mktemp("demo"), days=20, seed=5)


def test_fake_demo_runs_20_days_end_to_end(demo):
    assert demo.ok, demo
    assert demo.exit_codes == [EXIT_PLANNED_RESTART, EXIT_PLANNED_RESTART, EXIT_OK] and demo.restarts == 2
    assert len(demo.rows) == 20 and demo.fills >= 4 and demo.naked_marks == 0
    assert all(r["diff_cents"] == 0 for r in demo.rows)                 # the journal reproduces the broker's equity to the cent every day
    assert any(r["n_open"] for r in demo.rows)


def test_demo_is_deterministic_and_main_prints_ok(tmp_path, demo, capsys):
    r2 = RS.run_demo(tmp_path / "again", days=20, seed=5)
    assert r2.rows == demo.rows and r2.snapshot == demo.snapshot
    assert RS.main(["--fake-demo", "--days", "10", "--workdir", str(tmp_path / "cli")]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_runner_files_exist_after_demo(demo):
    from pathlib import Path
    w = Path(demo.workdir) / "work"
    for f in ("audit.jsonl", "heartbeat.json", "ledger.json", "guard.json", "runner_state.json", "config_digest.json", "equity.jsonl"):
        assert (w / f).exists(), f
    assert len(list((w / "reports").glob("swing_daily_*.md"))) == 20


def test_graceful_stop_mid_window_leaves_a_consistent_state(tmp_path, demo):
    """SIGTERM semantics: stop requested right before an order-window tick -> exit 0, a new process over the same files finishes with the SAME broker state."""
    for k in (2, 3, 6, 7, 12):                                           # decision tick, window start, window end of several days
        r = RS.run_demo(tmp_path / f"i{k}", days=20, seed=5, interrupt_at_tick=k)
        assert r.ok and r.interrupts == 1, (k, r.exit_codes)
        assert r.snapshot == demo.snapshot and r.rows == demo.rows, k


def test_exit_codes_match_the_unchanged_launcher_classification(tmp_path):
    assert classify_exit(EXIT_OK) == "clean" and classify_exit(EXIT_PLANNED_RESTART) == "planned"
    for c in (EXIT_CONFIG, EXIT_KILLED, EXIT_RULE_HALT, EXIT_STARTUP, EXIT_FLATTEN_FAILED):
        assert classify_exit(c) == "human"
    assert classify_exit(1) == "crash"


def test_kill_file_flattens_verified_exits_10_and_writes_the_halt_marker(tmp_path):
    seen = {}

    def hook(runner, k):
        if k == 12 and "done" not in seen:
            seen["done"] = True
            seen["pos_before"] = dict(runner.raw_broker.server_positions())
            write_kill(runner.state_dir, runner.cfg.name, flatten=True, reason="test kill", ts_ns=runner.clock.now_ns())

    for seed in (5, 6, 7, 8):
        seen.clear()
        r = RS.run_demo(tmp_path / f"k{seed}", days=20, seed=seed, faults=False, between_ticks=hook)
        if seen.get("pos_before"):
            break
    assert seen["pos_before"], "no seed had an open position at the kill tick"
    assert r.exit_codes[-1] == EXIT_KILLED and classify_exit(r.exit_codes[-1]) == "human"
    m = read_halt_marker(tmp_path / f"k{seed}" / "state", "swing_demo")
    assert m is not None and m["exit_code"] == EXIT_KILLED
    assert json.loads(r.snapshot)["positions"] in ({}, [], None) or not json.loads(r.snapshot).get("positions")


def test_stop_file_gives_a_clean_exit_zero(tmp_path):
    def hook(runner, k):
        if k == 5:
            write_stop(runner.state_dir, runner.cfg.name, ts_ns=1)

    r = RS.run_demo(tmp_path, days=20, seed=5, faults=False, between_ticks=hook)
    assert r.exit_codes[0] == EXIT_OK and r.interrupts >= 1


def test_guard_hard_latch_exits_11(tmp_path):
    def hook(runner, k):
        if k == 8:
            runner.guard.on_equity(runner.clock.now_ns(), 1.0)          # equity collapse beyond the drawdown limit -> FLATTEN_AND_HALT

    r = RS.run_demo(tmp_path, days=20, seed=5, faults=False, between_ticks=hook)
    assert r.exit_codes[-1] == EXIT_RULE_HALT
    assert read_halt_marker(tmp_path / "state", "swing_demo")["exit_code"] == EXIT_RULE_HALT


def test_shadow_mode_sends_no_order(tmp_path):
    r = RS.run_demo(tmp_path, days=20, seed=5, faults=False, mode="shadow")
    assert r.fills == 0 and r.exit_codes[-1] == EXIT_OK
    blocked = [json.loads(l) for l in (tmp_path / "work" / "audit.jsonl").read_text().splitlines() if '"shadow_blocked"' in l]
    assert blocked                                                       # it decided to trade; the writes were swallowed


def test_live_label_refused_without_the_user_gate_file(tmp_path):
    d = {"bot": {"name": "lv", "account_id": "U1234567", "account_label": "live", "allow_live": True, "live_confirm_account_id": "U1234567",
                 "live_gate_file": str(tmp_path / "GATE_OK"), "mode": "live", "symbols": ["MES"], "fee_profile": "example_fee_profile"},
         "risk": {"risk_per_trade_pct": 0.5, "max_total_open_risk_pct": 2.0, "max_leverage": 2.0, "margin_buffer_pct": 50.0, "min_liquidation_distance_pct": 10.0,
                  "max_positions": 1},
         "portfolio": {"max_daily_loss_pct": 2.0, "max_weekly_loss_pct": 4.0, "max_drawdown_pct": 10.0, "max_consecutive_losses": 4, "cooldown_days": 2,
                       "gap_halt_pct": 3.0},
         "schedule": {"decision_time": "17:30", "order_window_start": "09:30", "order_window_end": "09:45", "tz": "America/New_York",
                      "order_style": "market_in_window"}}
    with pytest.raises(SwingConfigError, match="gate file"):
        parse_swing_config(d)
    assert not (tmp_path / "GATE_OK").exists()                           # nothing created it
    import tomllib  # noqa: F401
    toml = tmp_path / "live.toml"
    toml.write_text('[bot]\nname="lv"\naccount_id="U1"\naccount_label="live"\nsymbols=["MES"]\nfee_profile="example_fee_profile"\n', encoding="utf-8")
    assert RS.main(["--config", str(toml)]) == EXIT_CONFIG
    assert RS.main([]) == EXIT_CONFIG


def test_live_label_with_placeholder_fee_profile_is_refused_at_startup(tmp_path):
    """Even WITH a gate file the unverified IBKR placeholder profile blocks a live start (T5 + T18): exit 12 and a halt marker, nothing traded."""
    from dataclasses import replace
    gate = tmp_path / "GATE_OK"
    gate.write_text("created by the test, not by the runner", encoding="utf-8")
    edit = lambda c: replace(c, account_label="live", allow_live=True, live_confirm_account_id=c.account_id, live_gate_file=str(gate))        # noqa: E731
    r = RS.run_demo(tmp_path, days=5, seed=5, cfg_edit=edit, real_fees=True)
    assert r.exit_codes == [EXIT_STARTUP] and r.fills == 0
    audit = (tmp_path / "work" / "audit.jsonl").read_text()
    assert "[FAIL] fee_profile" in audit and read_halt_marker(tmp_path / "state", "swing_demo")["exit_code"] == EXIT_STARTUP


def test_a_second_process_on_the_same_account_is_refused(tmp_path):
    from tradingharness import run_swing as M
    holder = {}

    def hook(runner, k):
        if k == 1 and "r2" not in holder:
            holder["r2"] = True
            other = M.SwingRunner(runner.cfg, runner.raw_broker, runner.clock, runner.symbols, workdir=tmp_path / "w2", state_dir=runner.state_dir,
                                  calendar=runner.calendar, fee_loader=lambda n: M._DemoFees(), start_balance=1.0, free_mb_fn=lambda p: 1e5)
            holder["rc"] = other.start()

    RS.run_demo(tmp_path, days=4, seed=5, faults=False, between_ticks=hook)
    assert holder["rc"] == EXIT_STARTUP
