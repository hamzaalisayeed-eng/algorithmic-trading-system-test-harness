"""Swing T3: the SwingBroker conformance suite against the existing brokers (core parts), the stub (everything), and mutated adapters."""

import ast
import pathlib

import pytest

from tradingharness.fake_live_broker import FakeLiveBroker
from tradingharness.orders import TIF, OrderRequest, OrderType
from tradingharness.simbroker import OrderSimBroker
from tradingharness.broker import SwingBroker
from tests.helpers import bar
from tests.conformance import CHECKS, run_suite
from tests.stub_broker import StubSwingBroker


class Harness:
    def __init__(self, broker, caps):
        self.broker, self.caps, self.i = broker, set(caps), -1

    def step(self, o, h, l, c=None):
        self.i += 1
        b = bar(self.i, o, h, l, c)
        self.broker.on_bar(b, True, 1)

    def disconnect(self):
        self.broker.disconnect()

    def reconnect(self):
        self.broker.reconnect()

    def restart(self):
        self.broker.restart()


def sim():
    return Harness(OrderSimBroker(cost_profile=None, account_one_position=False), ())


def fakelive():
    return Harness(FakeLiveBroker(cost_profile=None, account_one_position=False), {"disconnect"})


FULL = {"disconnect", "swing", "restart", "oca"}


def stub():
    return Harness(StubSwingBroker(), FULL)


# documented skips: the intraday brokers have no swing surface, restart or OCA helper
SKIPS = {
    "sim": {"disconnect_raises_then_reconnect_resyncs", "health_and_contract", "server_view_matches_engine_view",
            "margin_is_sane_and_whatif_has_no_side_effect", "protective_stop_rules", "protective_stop_survives_restart", "oca_fill_cancels_sibling"},
    "fakelive": {"health_and_contract", "server_view_matches_engine_view", "margin_is_sane_and_whatif_has_no_side_effect",
                 "protective_stop_rules", "protective_stop_survives_restart", "oca_fill_cancels_sibling"},
    "stub": set(),
}


@pytest.mark.parametrize("name,make", [("sim", sim), ("fakelive", fakelive), ("stub", stub)])
def test_suite_passes_with_documented_skips(name, make):
    res = run_suite(make)
    assert {r.name for r in res} == set(CHECKS)
    assert [(r.name, r.detail) for r in res if r.status == "fail"] == []
    assert {r.name for r in res if r.status == "skip"} == SKIPS[name]


def test_stub_is_a_swingbroker():
    assert isinstance(StubSwingBroker(), SwingBroker)
    assert not isinstance(OrderSimBroker(cost_profile=None), SwingBroker)     # the intraday sim lacks the swing surface


# ------------------------------------------------------------------------------------------------------------ mutation tests
class NonIdempotent(StubSwingBroker):
    """Violation: a repeated client id REPLACES the order instead of returning the existing one."""

    def submit(self, req):
        old = self.inner.get_order(req.client_id)
        if old is not None:
            self.inner.cancel(req.client_id)
            self.inner._orders.pop(req.client_id)
        return super().submit(req)


class ForgetsGtcOnRestart(StubSwingBroker):
    def restart(self):
        super().restart()
        self.inner.cancel_all()




class OversizedStop(StubSwingBroker):
    """Violation: no size check (a stop larger than the position could open an opposite position)."""

    def place_protective_stop(self, symbol, qty, stop, tif=None):
        p = self.inner.positions().get(symbol)
        return self.submit(OrderRequest(symbol, -p.side if p else -1, qty, OrderType.STOP, stop_price=stop, reduce_only=True,
                                        tif=TIF.GTC, client_id=f"x-{symbol}-{qty}"))


class DuplicatesEvents(StubSwingBroker):
    def events(self):
        evs = super().events()
        return evs + evs


class SilentOnDisconnect(StubSwingBroker):
    def positions(self):
        return self.inner.positions()


@pytest.mark.parametrize("cls,failing", [
    (NonIdempotent, "submit_is_idempotent"),
    (ForgetsGtcOnRestart, "protective_stop_survives_restart"),
    (OversizedStop, "protective_stop_rules"),
    (DuplicatesEvents, "fills_are_unique_and_match_position"),
    (SilentOnDisconnect, "disconnect_raises_then_reconnect_resyncs"),
])
def test_suite_fails_a_violating_adapter(cls, failing):
    res = {r.name: r for r in run_suite(lambda: Harness(cls(), FULL))}
    assert res[failing].status == "fail", res[failing]
    # and the same suite is green for the unmutated stub on that check (the failure is caused by the mutation)
    assert {r.name: r for r in run_suite(stub)}[failing].status == "pass"


def test_no_broker_library_imported_in_swing_package():
    banned = {"ib_async", "ibapi", "ib_insync", "requests", "websockets", "signalrcore"}
    root = pathlib.Path(__file__).resolve().parents[1] / "tradingharness"
    for f in root.rglob("*.py"):
        if f.parts[-2:] == ("brokers", "ibkr.py"):
            continue
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else ([n.module or ""] if isinstance(n, ast.ImportFrom) else [])
            assert not [m for m in mods if m.split(".")[0] in banned], f
