"""Swing launcher: exit-code policy and safety rules, on a FAKE spawn and a manual clock (no process is ever started)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tradingharness.live import EXIT_CONFIG, EXIT_KILLED, EXIT_OK, EXIT_PLANNED_RESTART, EXIT_RULE_HALT, EXIT_SAFETY, EXIT_STARTUP
from tradingharness.live.config import ConfigError
from tradingharness.live.control import write_halt_marker
from tradingharness import launcher as L

SRC = Path(L.__file__)


def bot_toml(tmp, name, acct, state, label="paper", extra=""):
    p = tmp / f"{name}.toml"
    p.write_text(f'''[bot]
name = "{name}"
account_id = "{acct}"
account_label = "{label}"
mode = "shadow"
state_dir = "{state.as_posix()}"
symbols = ["MES"]
fee_profile = "example_fee_profile"
{extra}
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
    return p


def bots_toml(tmp, state, bots, extra=""):
    p = tmp / "swing_bots.toml"
    rows = "".join(f'[[bot]]\nconfig = "{b.as_posix()}"\n' for b in bots)
    p.write_text(f'[launcher]\nstate_dir = "{state.as_posix()}"\n{extra}\n{rows}', encoding="utf-8")
    return p


class FakeProc:
    def __init__(self, rcs):
        self.rcs = list(rcs)
        self.terminated = False

    def poll(self):
        return self.rcs[0] if self.rcs else None

    def terminate(self):
        self.terminated = True


class Rig:
    def __init__(self, tmp, rc_script, n_bots=1, **ex):
        self.state = tmp / "state"
        cfgs = [bot_toml(tmp, f"b{i}", f"DU{i}000001", self.state) for i in range(n_bots)]
        self.cfg = L.load_swing_bots_config(bots_toml(tmp, self.state, cfgs, ex.get("extra", "")))
        self.t = [0.0]
        self.cmds, self.script = [], list(rc_script)
        self.la = L.SwingLauncher(self.cfg, spawn=self.spawn, now=lambda: self.t[0], sleep=lambda s: self.t.__setitem__(0, self.t[0] + s))

    def spawn(self, cmd):
        self.cmds.append(cmd)
        return FakeProc([self.script.pop(0)] if self.script else [])


def test_construction_and_validation_start_nothing(tmp_path):
    r = Rig(tmp_path, [])
    assert r.cmds == [] and r.la.summary()[0][1] == "stopped" and r.la.summary()[0][2] == 0
    assert L.main(["--bots", str(tmp_path / "swing_bots.toml")]) == 0           # no --start: validate only


def test_command_is_the_swing_runner_not_run_bot(tmp_path):
    r = Rig(tmp_path, [EXIT_OK])
    r.la.start_all()
    assert r.cmds[0][1:4] == ["-m", "tradingharness.run_swing", "--config"] and r.cmds[0][-1].endswith("b0.toml")
    assert "run_bot" not in " ".join(r.cmds[0])


def test_exit_policy_clean_planned_human_crash(tmp_path):
    assert L.classify_exit is __import__("tradingharness.live.launcher", fromlist=["classify_exit"]).classify_exit      # the contract is REUSED, not copied
    r = Rig(tmp_path, [EXIT_PLANNED_RESTART, EXIT_OK])
    r.la.start_all()
    r.la.poll_once()                                                            # planned: restarted at once
    assert len(r.cmds) == 2
    r.la.poll_once()
    assert r.la.summary()[0][1] == "stopped"
    for rc in (EXIT_KILLED, EXIT_RULE_HALT, EXIT_STARTUP, EXIT_SAFETY, EXIT_CONFIG):
        (tmp_path / f"h{rc}").mkdir()
        rr = Rig(tmp_path / f"h{rc}", [rc])
        rr.la.start_all()
        rr.la.poll_once()
        assert rr.la.summary()[0][1] == "needs_human" and len(rr.cmds) == 1      # never restarted


def test_crash_restarts_with_backoff_and_gives_up(tmp_path):
    r = Rig(tmp_path, [1] * 20, extra="max_restarts = 2\nbackoff_base_s = 5\nbackoff_cap_s = 60")
    r.la.start_all()
    r.la.poll_once()
    bp = next(iter(r.la.bots.values()))
    assert bp.state == "backoff" and bp.next_start == pytest.approx(5.0)
    r.la.poll_once()                                                            # not yet
    assert len(r.cmds) == 1
    r.t[0] = 5.0
    r.la.poll_once()
    assert len(r.cmds) == 2
    r.la.poll_once()
    assert bp.next_start == pytest.approx(5.0 + 10.0)                          # doubled
    r.t[0] = 15.0
    r.la.poll_once()
    r.la.poll_once()
    assert bp.state == "failed"                                                 # cap exceeded


def test_halt_marker_blocks_a_start(tmp_path):
    r = Rig(tmp_path, [EXIT_OK])
    write_halt_marker(r.state, "b0", EXIT_KILLED, "test", 1)
    r.la.start_all()
    assert r.cmds == [] and r.la.summary()[0][1] == "needs_human"


def test_one_process_per_account_and_unique_names(tmp_path):
    st = tmp_path / "state"
    a, b = bot_toml(tmp_path, "a", "DU1", st), bot_toml(tmp_path, "b", "DU1", st)
    with pytest.raises(ConfigError, match="same account"):
        L.SwingLauncher(L.load_swing_bots_config(bots_toml(tmp_path, st, [a, b])))
    c = bot_toml(tmp_path, "c", "DU2", tmp_path / "other")
    with pytest.raises(ConfigError, match="state_dir"):
        L.SwingLauncher(L.load_swing_bots_config(bots_toml(tmp_path, st, [c])))


def test_live_config_without_the_user_gate_file_is_refused_and_no_file_is_created(tmp_path):
    st = tmp_path / "state"
    gate = tmp_path / "GATE_G4"
    live = bot_toml(tmp_path, "lv", "U7654321", st, label="live",
                    extra=f'allow_live = true\nlive_confirm_account_id = "U7654321"\nlive_gate_file = "{gate.as_posix()}"')
    with pytest.raises(ConfigError, match="gate file"):
        L.SwingLauncher(L.load_swing_bots_config(bots_toml(tmp_path, st, [live])))
    assert not gate.exists()
    gate.write_text("user created", encoding="utf-8")                           # the USER creates it; then it loads, and the launcher never removes it
    la = L.SwingLauncher(L.load_swing_bots_config(bots_toml(tmp_path, st, [live])))
    assert list(la.bots) == ["lv"] and la.summary()[0][2] == 0
    assert gate.exists() and gate.read_text(encoding="utf-8") == "user created"


def test_unknown_keys_refused(tmp_path):
    p = tmp_path / "x.toml"
    p.write_text('[launcher]\nbogus = 1\n[[bot]]\nconfig = "a.toml"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        L.load_swing_bots_config(p)


def test_source_has_no_autostart_gate_creation_prop_firm_or_broker_imports():
    src = SRC.read_text(encoding="utf-8")
    for bad in ("schtasks", "winreg", "Startup", "crontab", "systemd", "RunOnce", "live_gate_file.write", ".touch(", "write_text", "write_bytes", "unlink"):
        assert bad not in src, bad
    import re
    assert not re.search(r"(?<![A-Za-z_.])open\(", src)
    mods = set()
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, ast.ImportFrom):
            mods.add(("." * n.level) + (n.module or ""))
        elif isinstance(n, ast.Import):
            mods.update(a.name for a in n.names)
    assert not [m for m in mods if any(x in m for x in ("prop_firm", "prop2", "ib_async", "ibapi", "ib_insync", "run_bot"))], mods
