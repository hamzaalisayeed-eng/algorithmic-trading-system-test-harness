"""T21: GatewayWatchdog scenarios on the fake IB transport. The watchdog only notifies; no order is placed and nothing is relaunched."""
import ast
import datetime as dt
import pathlib

import pytest

from tradingharness.brokers.fake_ib_transport import FakeIbTransport
from tradingharness.brokers.ibkr import IbkrBroker, IbkrConfig
from tradingharness.clock import ManualClock, day_close_ns
from tradingharness.notifier import SwingNotifier, write_heartbeat
from tradingharness.watchdog import GatewayWatchdog, WatchdogConfig

ROOT = pathlib.Path(__file__).resolve().parents[1]


class Rec:
    def __init__(self, fail=False):
        self.events, self.fail = [], fail

    def event(self, severity, title, lines, *, key="", now_ns=0):
        if self.fail:
            raise RuntimeError("discord down")
        self.events.append((severity, title, key))


class Rig:
    def __init__(self, fail=False, **cfgkw):
        self.clock = ManualClock(day_close_ns(dt.date(2024, 1, 2)))
        self.tr = FakeIbTransport({}, account_id="DU0000001", clock=self.clock)
        self.broker = IbkrBroker(IbkrConfig(host="127.0.0.1", port=4002, client_id=1, account_id="DU0000001", account_label="paper"), self.tr, self.clock)
        self.broker.connect()
        self.rec = Rec(fail)
        self.notifier = SwingNotifier(self.rec)
        self.dog = GatewayWatchdog(self.broker.health, self.notifier, self.clock.now_ns, WatchdogConfig(**cfgkw))

    def placed(self):
        return sum(1 for c in self.tr.calls if c[0] == "placeOrder")

    def kinds(self):
        return [e[2] for e in self.rec.events]


def test_up_gateway_is_silent():
    r = Rig()
    for _ in range(5):
        r.clock.advance(60)
        assert r.dog.poll().state == "UP"
    assert r.rec.events == []


def test_daily_restart_shorter_than_threshold_sends_nothing():
    r = Rig(down_after_s=600)
    r.tr.restart_gateway()
    assert r.dog.poll().state == "SUSPECT"
    r.clock.advance(240)
    assert r.dog.poll().state == "SUSPECT"
    r.tr.finish_restart()
    r.broker.connect()
    assert r.dog.poll().state == "UP" and r.rec.events == []


def test_stuck_on_2fa_notifies_once_then_renotifies_then_reports_recovery_and_places_no_order():
    r = Rig(down_after_s=600, renotify_after_s=3600)
    placed0 = r.placed()
    attempts = r.tr.connect_attempts
    r.tr.restart_gateway()
    r.tr.wait_for_2fa()
    r.dog.poll()
    r.clock.advance(601)
    st = r.dog.poll()
    assert st.state == "DOWN" and st.sent == ("gateway_down",)
    r.clock.advance(1800)
    assert r.dog.poll().sent == ()                                   # not repeated inside the renotify window
    r.clock.advance(1800)
    assert r.dog.poll().sent == ("gateway_down",)                    # repeated after 3600 s
    r.tr.finish_restart()
    r.broker.connect()                                               # the HUMAN logged in; the watchdog did not
    st = r.dog.poll()
    assert st.state == "UP" and st.sent == ("gateway_up",)
    assert r.kinds() == ["gateway", "gateway", "gateway"]
    assert r.placed() == placed0                                     # the watchdog never sent anything to the broker
    assert r.tr.connect_attempts == attempts + 1                     # exactly the one connect made by the test (the human), none by the watchdog


def test_watchdog_never_reconnects_by_itself():
    r = Rig(down_after_s=0)
    r.tr.drop_socket()
    attempts = r.tr.connect_attempts
    for _ in range(10):
        r.clock.advance(120)
        r.dog.poll()
    assert r.tr.connect_attempts == attempts and r.broker.health().connected is False


def test_connectivity_lost_1100_counts_as_down():
    r = Rig(down_after_s=300)
    r.tr.connectivity_lost()
    r.dog.poll()
    r.clock.advance(301)
    assert r.dog.poll().sent == ("gateway_down",)


def test_probe_exception_is_down_not_a_crash():
    clock = ManualClock(0)
    rec = Rec()

    def boom():
        raise OSError("boom")
    dog = GatewayWatchdog(boom, SwingNotifier(rec), clock.now_ns, WatchdogConfig(down_after_s=10))
    dog.poll()
    clock.advance(11)
    assert dog.poll().sent == ("gateway_down",)


def test_failing_notifier_does_not_break_the_watchdog():
    r = Rig(fail=True, down_after_s=0)
    r.tr.drop_socket()
    st = r.dog.poll()
    assert st.state == "DOWN" and r.notifier.errors >= 1


def test_heartbeat_missing_and_back(tmp_path):
    hb = tmp_path / "heartbeat.json"
    r = Rig(heartbeat_path=str(hb), heartbeat_max_age_s=100)
    assert r.dog.poll().sent == ("heartbeat_missing",)               # no file at all
    assert r.dog.poll().sent == ()                                   # once
    write_heartbeat(hb, r.clock.now_ns(), state="idle")
    assert r.dog.poll().heartbeat_ok is True
    r.clock.advance(200)
    assert r.dog.poll().sent == ("heartbeat_missing",)


def test_config_validation():
    with pytest.raises(ValueError):
        WatchdogConfig(down_after_s=-1)


def test_no_relaunch_login_or_automation_code_exists():
    src = (ROOT / "tradingharness" / "watchdog.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add((n.module or "").split(".")[0] if n.level == 0 else "<relative>")
    assert not mods & {"subprocess", "os", "ctypes", "pyautogui", "pynput", "keyboard", "win32api", "socket", "webbrowser", "ib_async", "ibapi", "ib_insync"}
    names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.ClassDef))} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not {x for x in names if x != "connected" and any(w in x.lower() for w in ("relaunch", "restart", "login", "two_fa", "2fa_code", "reconnect", "submit", "flatten", "cancel"))}
