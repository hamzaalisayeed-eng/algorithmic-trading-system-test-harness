"""T18: swing start-up checks. Each check has a failing case; run_startup never raises. Fake world only."""
from __future__ import annotations

import datetime as dt
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tradingharness.live.control import write_halt_marker, write_kill
from tradingharness.orders import BUY, OrderRequest, OrderType
from tradingharness import run_swing as RS
from tradingharness import startup as S
from tradingharness.clock import NS_PER_S, day_close_ns
from tradingharness.ledger import IntentLedger
from tradingharness.stops import StopManager, StopPolicy
from tradingharness.trading_calendar import SwingCalendar
from tests.swing_helpers import Rec, flat_bars, mk1

CAL = SwingCalendar()
CFG = RS.demo_config("x")


def world(tmp_path, n=6):
    bars = flat_bars(n)
    b = mk1(bars)
    b.advance_to(day_close_ns(bars[-1].day), deliver=False)
    b.clock.advance_to(day_close_ns(bars[-1].day) + 3600 * NS_PER_S)
    led = IntentLedger(tmp_path / "l.json")
    stops = StopManager(b, led, StopPolicy(max_unprotected_seconds=1e9), b.clock, Rec())
    ctx = S.StartupContext(cfg=CFG, broker=b, ledger=led, stops=stops, calendar=CAL, now_ns=b.clock.now_ns, state_dir=tmp_path,
                           last_bar_day=lambda: b.processed_bars("MES")[-1].day, fee_loader=lambda n: RS._DemoFees(), free_mb_fn=lambda p: 1e5)
    return b, ctx


def test_clean_world_passes(tmp_path):
    b, ctx = world(tmp_path)
    rep = S.run_startup(ctx)
    assert rep.ok, rep.lines()
    assert {r.name for r in rep.results} >= {"kill_files", "label_policy", "live_gate_file", "fee_profile", "config_digest", "disk", "label_vs_account", "clock",
                                             "contract", "margin", "reconcile", "stops_present", "data_freshness"}


def test_kill_file_and_halt_marker_fail(tmp_path):
    assert S.check_kill_files(tmp_path, "n").ok
    write_kill(tmp_path, "n", flatten=False, reason="x", ts_ns=1)
    assert S.check_kill_files(tmp_path, "n").refuses
    (tmp_path / "bots" / "n" / "KILL").unlink()
    write_halt_marker(tmp_path, "n", 11, "r", 1)
    assert "halt marker" in S.check_kill_files(tmp_path, "n").detail


def test_label_policy_and_live_gate(tmp_path):
    bad = SimpleNamespace(account_label="live", allow_live=False, live_confirm_account_id="", account_id="A", mode="live", live_gate_file="")
    assert S.check_label_policy(bad).refuses
    assert S.check_label_policy(SimpleNamespace(account_label="weird", allow_live=False, live_confirm_account_id="", account_id="A", mode="shadow")).refuses
    live = SimpleNamespace(account_label="live", live_gate_file=str(tmp_path / "GATE"))
    assert S.check_live_gate(live).refuses                              # the gate file is only ever READ here
    assert not (tmp_path / "GATE").exists()
    (tmp_path / "GATE").write_text("user", encoding="utf-8")
    assert S.check_live_gate(live).ok
    assert S.check_live_gate(SimpleNamespace(account_label="paper", live_gate_file="")).ok


def test_fee_profile_placeholders_block_live_only():
    from tradingharness.fees import load_fee_profile
    paper = SimpleNamespace(is_live=False, mode="shadow", account_label="paper", fee_profile="example_fee_profile")
    live = SimpleNamespace(is_live=True, mode="live", account_label="live", fee_profile="example_fee_profile")
    assert S.check_fee_profile(paper, load_fee_profile).ok
    r = S.check_fee_profile(live, load_fee_profile)
    assert r.refuses and "UNVERIFIED" in r.detail
    assert S.check_fee_profile(SimpleNamespace(is_live=False, mode="shadow", account_label="paper", fee_profile="nope_missing"), load_fee_profile).refuses


def test_config_digest_pin():
    d = S.config_digest(CFG)
    assert S.check_config_digest(CFG, None).severity == "warn" and S.check_config_digest(CFG, d).ok
    loose = replace(CFG, risk=replace(CFG.risk, risk_per_trade_pct=CFG.risk.risk_per_trade_pct + 1.0))
    assert S.check_config_digest(loose, d).refuses and S.config_digest(loose) != d


def test_disk(tmp_path):
    assert S.check_disk(tmp_path, 200, lambda p: 5000.0).ok
    assert S.check_disk(tmp_path, 200, lambda p: 10.0).refuses


def test_label_vs_account_and_disconnected(tmp_path):
    b, _ = world(tmp_path)
    assert S.check_label_vs_account(CFG, b).ok
    assert S.check_label_vs_account(replace(CFG, account_label="paper"), SimpleNamespace(health=lambda: SimpleNamespace(connected=True, account_label="live"))).refuses
    b.disconnect()
    assert S.check_label_vs_account(CFG, b).refuses


def test_clock_skew():
    n = 10**18
    assert S.check_clock(n, n + 2 * NS_PER_S, 5).ok
    assert S.check_clock(n, n + 60 * NS_PER_S, 5).refuses
    assert S.check_clock(n, None, 5).refuses and S.check_clock(n, None, 5, allow_unmeasured=True).severity == "warn"


def test_contract_not_resolvable_or_expiring(tmp_path):
    b, _ = world(tmp_path)
    now = b.clock.now_ns()
    r, specs = S.check_contract(b, ["MES"], now)
    assert r.ok and "MES" in specs
    boom = SimpleNamespace(resolve_contract=lambda root, ns: (_ for _ in ()).throw(RuntimeError("no such contract")))
    assert S.check_contract(boom, ["MES"], now)[0].refuses
    soon = SimpleNamespace(resolve_contract=lambda root, ns: SimpleNamespace(symbol="MESH4", expiry=dt.date(2024, 1, 20)))
    assert S.check_contract(soon, ["MES"], int(dt.datetime(2024, 1, 20, 12, tzinfo=dt.timezone.utc).timestamp()) * NS_PER_S, min_days_to_expiry=2)[0].refuses


def test_margin_unreadable_or_low(tmp_path):
    b, _ = world(tmp_path)
    assert S.check_margin(b)[0].ok
    assert S.check_margin(b, min_excess_pct=101.0)[0].refuses
    b.set_margin(1200.0, 1100.0)
    b.disconnect()
    assert S.check_margin(b)[0].refuses


def test_reconcile_unexplained_position_refuses(tmp_path):
    bars = flat_bars(8)
    b = mk1(bars)
    b.advance_to(day_close_ns(bars[2].day), deliver=False)
    led = IntentLedger(tmp_path / "l.json")
    assert S.check_reconcile(led, b)[0].ok                               # flat and nothing intended: clean
    b.submit(OrderRequest("MES", BUY, 1, OrderType.MARKET, client_id="manual-1"))
    b.advance_to(day_close_ns(bars[4].day), deliver=False)               # a position the ledger knows nothing about (opened outside the bot)
    r, rep = S.check_reconcile(led, b)
    assert r.refuses and "extra_position" in r.detail and rep.halt
    b.disconnect()
    assert S.check_reconcile(led, b)[0].refuses                          # unreadable broker is a refusal too


def test_stops_present_failing_case(tmp_path):
    bars = flat_bars(8)
    b = mk1(bars)
    b.advance_to(day_close_ns(bars[2].day), deliver=False)
    b.submit(OrderRequest("MES", BUY, 1, OrderType.MARKET, client_id="e1"))
    b.advance_to(day_close_ns(bars[4].day), deliver=False)
    assert b.server_positions().get("MES") is not None
    led = IntentLedger(tmp_path / "l.json")
    stops = StopManager(b, led, StopPolicy(max_unprotected_seconds=1e9), b.clock, Rec())
    assert S.check_stops_present(stops).refuses                          # a position without its stop
    b.place_protective_stop("MES", 1, 4900.0)
    assert S.check_stops_present(stops).ok


def test_stale_data_blocks_the_run(tmp_path):
    b, ctx = world(tmp_path)
    last = b.processed_bars("MES")[-1].day
    assert S.check_data_freshness(last, b.clock.now_ns(), CAL).ok
    assert S.check_data_freshness(last - dt.timedelta(days=7), b.clock.now_ns(), CAL).refuses
    assert S.check_data_freshness(None, b.clock.now_ns(), CAL).refuses
    ctx.last_bar_day = lambda: last - dt.timedelta(days=7)
    rep = S.run_startup(ctx)
    assert not rep.ok and [r.name for r in rep.failures] == ["data_freshness"]


def test_run_startup_never_raises_and_skips_broker_after_local_failure(tmp_path):
    b, ctx = world(tmp_path)
    write_kill(tmp_path, ctx.cfg.name, flatten=False, reason="x", ts_ns=1)
    rep = S.run_startup(ctx)
    assert not rep.ok and any(r.name == "broker_checks" for r in rep.failures)
    assert not any(r.name == "clock" for r in rep.results)               # no broker call was made
    b2, ctx2 = world(tmp_path)
    ctx2.broker = SimpleNamespace(health=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    (tmp_path / "bots" / ctx.cfg.name / "KILL").unlink()
    rep2 = S.run_startup(ctx2)                                           # must not raise
    assert not rep2.ok and any("crashed" in r.detail for r in rep2.failures)


def test_secrets_are_redacted_in_details():
    from tradingharness.secrets import register_secret, clear_registry
    register_secret("SUPERSECRET123")
    try:
        assert "SUPERSECRET123" not in S._fail("x", "token SUPERSECRET123 failed").line()
    finally:
        clear_registry()
