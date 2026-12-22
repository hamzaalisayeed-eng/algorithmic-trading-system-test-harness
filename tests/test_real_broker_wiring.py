"""Gated real-broker composition. NO test opens a socket (socket creation is blocked) and none calls a real library: only the refusal paths and a FAKE-transport path."""
from __future__ import annotations

import socket
from dataclasses import replace

import pytest

from tradingharness.live import EXIT_CONFIG
from tradingharness import run_swing as RS
from tradingharness import secrets as S
from tradingharness.brokers.fake_ib_transport import FakeIbTransport
from tradingharness.brokers.ibkr import IbkrBroker, IbkrLibraryMissing

PAPER = "DU0000001"
LIVE = "U7654321"


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a test tried to open a socket")
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    S.clear_registry()
    yield
    S.clear_registry()


def paper_cfg(tmp_path):
    c = RS.demo_config(tmp_path)
    return replace(c, account_id=PAPER)


def live_cfg(tmp_path, gate):
    return replace(RS.demo_config(tmp_path), account_id=LIVE, account_label="live", allow_live=True, live_confirm_account_id=LIVE, live_gate_file=str(gate))


def test_paper_label_without_the_g3_gate_file_is_refused_before_anything_is_imported(tmp_path, monkeypatch):
    cfg = paper_cfg(tmp_path)
    called = []
    with pytest.raises(RS.RealBrokerRefused, match="gate file"):
        RS.build_real_broker(cfg, host="h", port=1, client_id=1, transport_factory=lambda c: called.append(c))
    assert called == [] and not RS.gate_path_for(cfg).exists()                      # nothing built, nothing created


def test_live_label_without_the_g4_gate_file_is_refused_at_config_and_at_composition(tmp_path):
    gate = tmp_path / "GATE_G4"
    from tradingharness.config import SwingConfigError
    with pytest.raises(SwingConfigError):
        live_cfg(tmp_path, gate)
    assert not gate.exists()
    gate.write_text("user", encoding="utf-8")
    cfg = live_cfg(tmp_path, gate)
    gate.unlink()                                                                    # the file vanished after load: composition re-checks
    with pytest.raises(RS.RealBrokerRefused):
        RS.build_real_broker(cfg, host="h", port=1, client_id=1, transport_factory=lambda c: pytest.fail("built"))


def test_with_the_gate_file_and_a_fake_transport_the_adapter_is_built_but_not_connected(tmp_path):
    cfg = paper_cfg(tmp_path)
    gate = RS.gate_path_for(cfg)
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("created by the test standing in for the user", encoding="utf-8")
    seen = {}

    def factory(ib_cfg):
        seen["cfg"] = ib_cfg
        seen["transport"] = FakeIbTransport({}, account_id=PAPER)
        return seen["transport"]

    b = RS.build_real_broker(cfg, host="127.0.0.1", port=4002, client_id=7, transport_factory=factory)
    assert isinstance(b, IbkrBroker) and seen["cfg"].account_label == "paper" and seen["cfg"].account_id == PAPER and seen["cfg"].client_id == 7
    assert seen["cfg"].host == "127.0.0.1"
    assert seen["transport"].connect_attempts == 0 and not seen["transport"].socket_up        # building never connects


def test_live_gate_present_still_needs_matching_ids_and_a_non_paper_account(tmp_path):
    gate = tmp_path / "GATE_G4"
    gate.write_text("user", encoding="utf-8")
    cfg = live_cfg(tmp_path, gate)
    b = RS.build_real_broker(cfg, host="h", port=4001, client_id=1, transport_factory=lambda c: FakeIbTransport({}, account_id=LIVE))
    assert isinstance(b, IbkrBroker)


def test_missing_library_raises_the_clear_error_with_the_real_factory(tmp_path, monkeypatch):
    import builtins
    real = builtins.__import__

    def deny(name, *a, **k):
        if name.split(".")[0] in ("ib_async", "ibapi", "ib_insync"):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", deny)
    cfg = paper_cfg(tmp_path)
    g = RS.gate_path_for(cfg)
    g.parent.mkdir(parents=True, exist_ok=True)
    g.write_text("x", encoding="utf-8")
    with pytest.raises(IbkrLibraryMissing, match="optional extra"):
        RS.build_real_broker(cfg, host="h", port=1, client_id=1)                       # default factory = make_real_transport (lazy import)


def test_main_config_paths_never_touch_the_network(tmp_path, capsys):
    toml = tmp_path / "paper.toml"
    toml.write_text(f'''[bot]
name = "pp"
account_id = "{PAPER}"
account_label = "paper"
mode = "shadow"
state_dir = "{(tmp_path / "state").as_posix()}"
symbols = ["MES"]
fee_profile = "example_fee_profile"
[risk]
risk_per_trade_pct = 0.5
max_total_open_risk_pct = 2.0
max_leverage = 2.0
margin_buffer_pct = 50.0
min_liquidation_distance_pct = 10.0
max_positions = 1
[portfolio]
max_daily_loss_pct = 2.0
max_weekly_loss_pct = 4.0
max_drawdown_pct = 10.0
max_consecutive_losses = 4
cooldown_days = 2
gap_halt_pct = 3.0
[schedule]
decision_time = "17:30"
order_window_start = "09:30"
order_window_end = "09:45"
tz = "America/New_York"
order_style = "market_in_window"
''', encoding="utf-8")
    assert RS.main(["--config", str(toml)]) == EXIT_CONFIG                              # no gate file
    assert "gate file" in capsys.readouterr().err
    gate = tmp_path / "state" / RS.PAPER_GATE_NAME
    gate.parent.mkdir(parents=True)
    gate.write_text("user", encoding="utf-8")
    assert RS.main(["--config", str(toml)]) == EXIT_CONFIG                              # gate but no connection parameters
    assert "--ib-host" in capsys.readouterr().err
    rc = RS.main(["--config", str(toml), "--ib-host", "h", "--ib-port", "4002", "--ib-client-id", "1"])
    err = capsys.readouterr().err
    assert rc == EXIT_CONFIG and ("IbkrLibraryMissing" in err or "no strategy is configured" in err)
