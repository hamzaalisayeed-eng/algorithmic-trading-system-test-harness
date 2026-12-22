"""T1: strict swing config and account-label policy (synthetic toml, no broker, no data)."""
from __future__ import annotations

import ast
import copy
import tomllib
from pathlib import Path

import pytest

from tradingharness.config import SwingConfigError, load_swing_config, parse_swing_config

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "config" / "swing" / "example_paper.toml"


def _d():
    return copy.deepcopy(tomllib.loads(EXAMPLE.read_text(encoding="utf-8")))


def test_example_round_trip():
    c = load_swing_config(EXAMPLE)
    assert c.account_label == "paper" and not c.is_live and c.mode == "shadow"
    assert c.risk.max_positions == 1 and c.schedule.order_window[0].hour == 9
    assert parse_swing_config(c.raw) == c


@pytest.mark.parametrize("sec", ["bot", "risk", "portfolio", "schedule", "top"])
def test_unknown_key_is_error(sec):
    d = _d()
    (d if sec == "top" else d[sec])["bogus"] = 1
    with pytest.raises(SwingConfigError, match="unknown key"):
        parse_swing_config(d)


@pytest.mark.parametrize("sec,key", [("risk", "max_leverage"), ("portfolio", "gap_halt_pct"), ("schedule", "tz"), ("bot", "fee_profile")])
def test_missing_safety_key_is_error(sec, key):
    d = _d()
    del d[sec][key]
    with pytest.raises(SwingConfigError, match="missing"):
        parse_swing_config(d)


def test_misspelt_key_does_not_fall_back():
    d = _d()
    d["risk"]["risk_per_trade_pc"] = d["risk"].pop("risk_per_trade_pct")
    with pytest.raises(SwingConfigError):
        parse_swing_config(d)


def test_bad_values():
    for sec, k, v in [("risk", "risk_per_trade_pct", 0), ("risk", "max_positions", 0), ("risk", "risk_per_trade_pct", 9.0),
                      ("portfolio", "max_daily_loss_pct", 5.0), ("schedule", "order_style", "yolo"), ("schedule", "tz", "Mars/Base"),
                      ("bot", "account_label", "funded"), ("bot", "mode", "go")]:
        d = _d()
        d[sec][k] = v
        with pytest.raises(SwingConfigError):
            parse_swing_config(d)


def _live(tmp_path, **over):
    d = _d()
    gate = tmp_path / "live_gate_ok"
    d["bot"].update(account_label="live", allow_live=True, live_confirm_account_id=d["bot"]["account_id"], live_gate_file=str(gate))
    d["bot"].update(over)
    return d, gate


def test_live_refused_without_each_guard(tmp_path):
    d, gate = _live(tmp_path)
    with pytest.raises(SwingConfigError, match="gate file"):
        parse_swing_config(d)                       # gate file does not exist
    gate.write_text("user", encoding="utf-8")
    assert parse_swing_config(d).is_live            # all three guards present
    d2, _ = _live(tmp_path, allow_live=False)
    with pytest.raises(SwingConfigError, match="allow_live"):
        parse_swing_config(d2)
    d3, _ = _live(tmp_path, live_confirm_account_id="OTHER")
    with pytest.raises(SwingConfigError, match="does not match"):
        parse_swing_config(d3)


def test_live_gate_relative_path_resolved_against_config_dir(tmp_path):
    d, _ = _live(tmp_path, live_gate_file="gate_here")
    (tmp_path / "gate_here").write_text("x", encoding="utf-8")
    assert parse_swing_config(d, tmp_path).is_live


def test_no_broker_library_imported_in_swing_package():
    banned = {"ib_async", "ibapi", "ib_insync"}
    for f in (ROOT / "tradingharness").rglob("*.py"):
        if f.parts[-2:] == ("brokers", "ibkr.py"):
            continue
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
            assert not any(m.split(".")[0] in banned for m in mods), f
