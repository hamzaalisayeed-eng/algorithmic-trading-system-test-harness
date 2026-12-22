"""Swing T19: the IBKR adapter on the FAKE transport (conformance, order/event mapping, tagging, GTC and OCA, resync, what-if margin, historical bars,
error table, secrets, library-free import). No socket, no library, no broker contact: a module fixture makes any socket creation fail the test."""

import ast
import datetime as dt
import json
import pathlib
import socket
import sys

import pytest

from tradingharness.orders import BUY, SELL, TIF, BrokerDisconnected, Bracket, EventKind, OrderError, OrderRequest, OrderStatus, OrderType
from tradingharness import secrets as S
from tradingharness.audit import SwingAuditLog
from tradingharness.broker import SwingBroker
from tradingharness.brokers import ibkr as ibkr_mod
from tradingharness.brokers.fake_ib_transport import FakeIbTransport
from tradingharness.brokers.ib_types import IbContract, IbContractDetails, IbOrder
from tradingharness.brokers.ibkr import ERROR_TABLE, UNVERIFIED, ErrClass, IbkrBroker, IbkrConfig, IbkrError, IbkrLibraryMissing, classify_error, make_real_transport
from tradingharness.clock import ManualClock, day_close_ns
from tradingharness.synth import synthetic_daily_bars
from tradingharness.types import DailyBar
from tests.conformance import CHECKS, run_suite

ACCT = "DU0000001"
ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a test tried to open a socket")
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    S.clear_registry()
    yield
    S.clear_registry()


def cfg(**kw):
    d = dict(host="127.0.0.1", port=4002, client_id=1, account_id=ACCT, account_label="paper")
    d.update(kw)
    return IbkrConfig(**d)


class Rig:
    """Adapter + fake transport on a shared manual clock; ``push`` feeds one daily bar of one root."""

    def __init__(self, bars=None, root="MNQ", start="2023-11-14", account=ACCT, audit=None, connect=True):
        self.clock = ManualClock(day_close_ns(dt.date.fromisoformat(start)) - 86400 * 10**9)
        self.tr = FakeIbTransport(bars or {}, account_id=account, clock=self.clock)
        self.broker = IbkrBroker(cfg(account_id=account) if account.startswith("DU") else cfg(), self.tr, self.clock, audit=audit)
        self.root, self.d = root, dt.date.fromisoformat(start)
        if connect:
            self.broker.connect()

    def push(self, o, h, l, c=None):
        c = o if c is None else c
        while self.d.weekday() >= 5:
            self.d += dt.timedelta(days=1)
        self.tr.push_bar(self.root, DailyBar(self.d, o, h, l, c, c, 1, "FAKE"))
        self.d += dt.timedelta(days=1)

    step = push


class Harness(Rig):
    caps = {"disconnect", "swing", "restart", "oca"}

    def disconnect(self):
        self.tr.drop_socket()

    def reconnect(self):
        self.broker.connect()

    def restart(self):
        self.tr.restart_gateway()
        self.tr.finish_restart()
        self.broker.connect()


def mkt(side, cid, qty=1, sym="MNQ", **kw):
    return OrderRequest(sym, side, qty, OrderType.MARKET, client_id=cid, **kw)


def lim(side, px, cid, qty=1, sym="MNQ", **kw):
    return OrderRequest(sym, side, qty, OrderType.LIMIT, limit_price=px, client_id=cid, **kw)


def long_position(r, qty=1, px=100.0):
    r.push(px, px + 1, px - 1, px)
    r.broker.submit(mkt(BUY, "m", qty))
    r.push(px, px + 1, px - 1, px)
    r.broker.events()


# ------------------------------------------------------------------------------------------------------------ conformance
def test_conformance_suite_green_all_checks_none_skipped():
    res = run_suite(Harness)
    assert {r.name for r in res} == set(CHECKS)
    assert [(r.name, r.detail) for r in res if r.status != "pass"] == []


def test_is_a_swingbroker():
    assert isinstance(Rig().broker, SwingBroker)


class NonIdempotentIbkr(IbkrBroker):
    def submit(self, req):
        self._orders.pop(req.client_id, None)                     # forgets what it already sent: a repeat becomes a second order
        return super().submit(req)


def test_conformance_catches_a_mutated_ibkr_adapter():
    class H(Harness):
        def __init__(self):
            super().__init__(connect=False)
            self.broker = NonIdempotentIbkr(cfg(), self.tr, self.clock)
            self.broker.connect()
    res = {r.name: r for r in run_suite(H)}
    assert res["submit_is_idempotent"].status == "fail"


# ------------------------------------------------------------------------------------------------------------ no library, no socket
def test_module_imports_without_the_library_and_factory_gives_a_clear_error(monkeypatch):
    assert "ib_async" not in sys.modules and "ibapi" not in sys.modules and "ib_insync" not in sys.modules
    monkeypatch.setitem(sys.modules, "ib_async", None)           # force the 'absent' path even if a user installed it; nothing is constructed
    with pytest.raises(IbkrLibraryMissing, match="not installed"):
        make_real_transport(cfg())


def test_only_ibkr_py_imports_a_broker_library_in_the_whole_package():
    banned = {"ib_async", "ibapi", "ib_insync"}
    offenders = []
    for f in (ROOT / "tradingharness").rglob("*.py"):
        if f.parts[-2:] == ("brokers", "ibkr.py"):
            continue
        try:
            tree = ast.parse(f.read_text(encoding="utf-8-sig"))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else ([n.module or ""] if isinstance(n, ast.ImportFrom) else [])
            if any(m.split(".")[0] in banned for m in mods):
                offenders.append(str(f))
    assert offenders == []
    src = (ROOT / "tradingharness" / "brokers" / "ibkr.py").read_text(encoding="utf-8")
    top = [n for n in ast.parse(src).body if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert not any((getattr(n, "module", None) or "").split(".")[0] in banned or any(a.name.split(".")[0] in banned for a in n.names) for n in top), \
        "the broker library may only be imported lazily inside make_real_transport"


# ------------------------------------------------------------------------------------------------------------ config and secrets
def test_config_label_policy():
    with pytest.raises(IbkrError, match="paper prefix"):
        cfg(account_id="U1234567")
    with pytest.raises(IbkrError, match="allow_live"):
        cfg(account_id="U1234567", account_label="live", expected_live_account_id="U1234567")
    with pytest.raises(IbkrError, match="expected_live_account_id"):
        cfg(account_id="U1234567", account_label="live", allow_live=True, expected_live_account_id="U7654321")
    with pytest.raises(IbkrError, match="paper prefix"):
        cfg(account_label="live", allow_live=True, expected_live_account_id=ACCT)
    ok = cfg(account_id="U1234567", account_label="live", allow_live=True, expected_live_account_id="U1234567")
    assert ok.account_label == "live"
    with pytest.raises(IbkrError):
        cfg(port=0)
    with pytest.raises(IbkrError):
        cfg(bot_tag="a|b")


def test_secrets_never_in_repr_errors_or_audit(tmp_path):
    c = cfg()
    assert ACCT not in repr(c) and ACCT not in str(c) and "***" in repr(c)
    audit = SwingAuditLog(tmp_path / "a.jsonl", lambda: 1)
    r = Rig(audit=audit)
    long_position(r)
    r.tr.connectivity_lost()
    r.tr.handlers.on_error(5, 99999, f"weird thing for account {ACCT} password=hunter22")      # unknown code carrying secrets
    with pytest.raises(IbkrError) as e0:
        raise IbkrError(f"account {ACCT} refused")
    assert ACCT not in str(e0.value)
    r2 = Rig(account="DU9999999", connect=False)
    r2.tr.accounts = ["DU1111111"]
    with pytest.raises(IbkrError) as ei:
        r2.broker.connect()
    assert "DU9999999" not in str(ei.value) and "DU1111111" not in str(ei.value) and not r2.tr.isConnected()
    audit.close()
    txt = (tmp_path / "a.jsonl").read_text(encoding="utf-8")
    assert ACCT not in txt and "hunter22" not in txt and "ibkr_error" in txt


def test_connect_refuses_an_account_that_is_not_managed():
    r = Rig(connect=False)
    r.tr.accounts = ["DU5555555"]
    with pytest.raises(IbkrError, match="not among"):
        r.broker.connect()
    assert not r.tr.isConnected()


# ------------------------------------------------------------------------------------------------------------ contract qualification
def test_front_month_qualified_and_cached():
    r = Rig()
    spec = r.broker.resolve_contract("MNQ", r.clock.now_ns())
    assert spec.root == "MNQ" and spec.symbol.startswith("MNQ") and spec.multiplier > 0 and spec.tick_size == 0.25 and spec.contract_id.isdigit()
    assert spec.expiry >= dt.date(2023, 11, 13)
    n = sum(1 for c in r.tr.calls if c[0] == "reqContractDetails")
    assert r.broker.resolve_contract("MNQ", r.clock.now_ns()) is spec and sum(1 for c in r.tr.calls if c[0] == "reqContractDetails") == n


def test_month_only_or_missing_expiry_is_refused_and_unknown_root_errors():
    r = Rig()
    real = r.tr.reqContractDetails

    def month_only(c):
        return [IbContractDetails(IbContract(7, c.symbol, "FUT", "CME", "USD", c.symbol + "Z3", "202312", "2"), 0.25)]
    r.tr.reqContractDetails = month_only
    with pytest.raises(IbkrError, match="no qualified"):
        r.broker.resolve_contract("MNQ", r.clock.now_ns())
    r.tr.reqContractDetails = real
    with pytest.raises(IbkrError, match="no qualified"):
        r.broker.resolve_contract("NOPE", r.clock.now_ns())
    assert any(c == 200 for c, _k, _q in r.broker.error_log)


# ------------------------------------------------------------------------------------------------------------ mapping, tagging
def test_orders_are_tagged_and_foreign_orders_are_reported_not_touched():
    r = Rig()
    r.push(100.0, 101.0, 99.0, 100.0)
    o = r.broker.submit(lim(BUY, 95.0, "mine", tif=TIF.GTC))
    assert o.broker_id.isdigit()
    tr = r.tr.trades[int(o.broker_id)]
    assert tr.order.orderRef == "lvb|mine" and tr.order.account == ACCT and tr.order.tif == "GTC"
    spec = r.broker.resolve_contract("MNQ", r.clock.now_ns())
    r.tr.placeOrder(r.broker._contract_of(spec), IbOrder(0, "BUY", 1.0, "LMT", lmtPrice=90.0, orderRef="manual-from-gui", account=ACCT))
    srv = r.broker.server_open_orders()
    assert {x.client_id for x in srv if not x.extra.get("foreign")} == {"mine"} and len([x for x in srv if x.extra.get("foreign")]) == 1
    assert [x.client_id for x in r.broker.open_orders()] == ["mine"] and len(r.broker.foreign_orders()) == 1
    assert r.broker.cancel_all() == 1                              # only ours
    assert [t.orderStatus.status for t in r.tr.trades.values() if t.order.orderRef == "manual-from-gui"] == ["Submitted"]
    assert any(a[0] == "foreign_order" for a in r.broker.anomalies)


def test_restart_adopts_tagged_orders_and_keeps_submit_idempotent():
    r = Rig()
    r.push(100.0, 101.0, 99.0, 100.0)
    r.broker.submit(lim(BUY, 95.0, "keep", tif=TIF.GTC))
    r.broker.submit(mkt(BUY, "gone"))
    r.push(100.0, 101.0, 99.0, 100.0)                              # 'gone' fills; 'keep' rests
    n_place = sum(1 for c in r.tr.calls if c[0] == "placeOrder")
    b2 = IbkrBroker(cfg(), r.tr, r.clock)                           # a new process: empty memory
    b2.connect()
    assert {o.client_id for o in b2.open_orders()} == {"keep"} and b2.get_order("gone").status is OrderStatus.FILLED
    assert b2.submit(lim(BUY, 50.0, "keep")).limit_price == 95.0
    assert b2.submit(mkt(BUY, "gone")).status is OrderStatus.FILLED
    assert sum(1 for c in r.tr.calls if c[0] == "placeOrder") == n_place, "no second order may be sent for a known client id"
    assert any(a[0] == "adopted_order" for a in b2.anomalies)
    assert [e.kind for e in b2.events() if e.kind is EventKind.FILL] and b2.positions()["MNQ"].qty == 1


def test_reject_paths_and_local_checks():
    r = Rig()
    long_position(r)
    o = r.broker.submit(lim(BUY, 99.1, "off"))                      # not on the 0.25 tick grid: refused locally, nothing sent
    assert o.status is OrderStatus.REJECTED and o.reject_reason == "price_not_on_tick"
    assert not any(c[0] == "placeOrder" and c[1].endswith("lvb|off") for c in r.tr.calls)
    o = r.broker.submit(mkt(SELL, "big", 3, reduce_only=True))
    assert o.status is OrderStatus.REJECTED and o.reject_reason == "reduce_only_exceeds_position"
    r.tr.reject_next_order(201, "Order rejected - reason: margin")
    o = r.broker.submit(lim(BUY, 90.0, "rej"))
    assert o.status is OrderStatus.REJECTED and "ib_201" in o.reject_reason
    sl = r.broker.submit(OrderRequest("MNQ", SELL, 1, OrderType.STOP_LIMIT, stop_price=95.0, limit_price=94.5, client_id="sl"))
    assert sl.status is OrderStatus.REJECTED                       # the venue sim does not simulate stop-limit
    with pytest.raises(OrderError):
        r.broker.submit(OrderRequest("MNQ", BUY, 1, OrderType.LIMIT, limit_price=90.0, client_id="x" * 80))
    with pytest.raises(OrderError, match="tick"):
        r.broker.place_protective_stop("MNQ", 1, 90.1)
    with pytest.raises(OrderError):
        r.broker.submit(mkt(BUY, "cid", contract_id="123"))
    assert [e.kind for e in r.broker.events()].count(EventKind.REJECT) >= 3


def test_modify_and_cancel_semantics():
    r = Rig()
    r.push(100.0, 101.0, 99.0, 100.0)
    r.broker.submit(lim(BUY, 95.0, "a", qty=2))
    assert r.broker.modify("a", limit_price=96.0, qty=3) is True
    assert r.tr.trades[int(r.broker.get_order("a").broker_id)].order.lmtPrice == 96.0 and r.broker.get_order("a").qty == 3
    assert r.broker.modify("a", stop_price=90.0) is False and r.broker.modify("a", limit_price=96.1) is False and r.broker.modify("zz", qty=1) is False
    assert r.broker.cancel("a") is True and r.broker.cancel("a") is False
    assert r.broker.get_order("a").status is OrderStatus.CANCELLED and r.broker.modify("a", qty=1) is False


def test_stop_fills_are_labelled_stop_vs_gap_stop_and_gtc_stop_is_held():
    r = Rig()
    long_position(r)
    st = r.broker.place_protective_stop("MNQ", 1, 98.0)
    assert r.tr.trades[int(st.broker_id)].orderStatus.status == "PreSubmitted" and st.status is OrderStatus.WORKING
    r.push(96.0, 97.0, 94.0, 95.0)                                  # opens BELOW the stop: filled at the open, not at the stop
    fills = [e.fill for e in r.broker.events() if e.kind is EventKind.FILL]
    assert [f.reason for f in fills] == ["gap_stop"] and fills[0].price == 96.0 and not r.broker.positions()
    r2 = Rig()
    long_position(r2)
    r2.broker.place_protective_stop("MNQ", 1, 98.0)
    r2.push(100.0, 100.5, 97.5, 98.5)                               # opens above the stop, trades through it: filled AT the stop
    f2 = [e.fill for e in r2.broker.events() if e.kind is EventKind.FILL]
    assert [(f.reason, f.price) for f in f2] == [("stop", 98.0)]


def test_native_bracket_and_oca_group_on_the_wire():
    r = Rig()
    r.push(100.0, 101.0, 99.0, 100.0)
    o = r.broker.submit(OrderRequest("MNQ", BUY, 1, OrderType.MARKET, client_id="b", bracket=Bracket(stop_price=95.0, target_price=110.0)))
    sent = {t.order.orderRef: t.order for t in r.tr.trades.values()}
    assert set(sent) == {"lvb|b", "lvb|b:stop", "lvb|b:target"}
    assert sent["lvb|b"].transmit is False and sent["lvb|b:stop"].parentId == sent["lvb|b"].orderId and sent["lvb|b:target"].transmit is True
    assert sent["lvb|b:stop"].ocaGroup == sent["lvb|b:target"].ocaGroup == "oco:b" and sent["lvb|b:stop"].ocaType == 1 and sent["lvb|b:stop"].tif == "GTC"
    order = [t.order.orderRef for t in sorted(r.tr.trades.values(), key=lambda t: t.order.orderId)]
    assert order == ["lvb|b", "lvb|b:stop", "lvb|b:target"] and o.status is OrderStatus.WORKING and r.broker.get_order("b:stop").status is OrderStatus.WORKING
    r.push(100.0, 101.0, 99.0, 100.0)                               # entry fills; legs become live
    assert r.broker.get_order("b:stop").status is OrderStatus.WORKING and r.broker.get_order("b:target").status is OrderStatus.WORKING
    r.push(100.0, 100.5, 99.0, 100.0)
    r.push(100.0, 111.0, 99.5, 110.5)                               # target trades
    assert r.broker.get_order("b:target").status is OrderStatus.FILLED and r.broker.get_order("b:stop").status is OrderStatus.CANCELLED
    assert [e.fill.reason for e in r.broker.events() if e.kind is EventKind.FILL] == ["market", "target"] and not r.broker.positions()
    with pytest.raises(OrderError, match="absolute"):
        r.broker.submit(OrderRequest("MNQ", BUY, 1, OrderType.MARKET, client_id="t", bracket=Bracket(stop_ticks=10)))


def test_link_oca_resends_with_group_and_sibling_cancel_event():
    r = Rig()
    long_position(r)
    r.broker.submit(OrderRequest("MNQ", SELL, 1, OrderType.STOP, stop_price=90.0, reduce_only=True, client_id="s", tif=TIF.GTC))
    r.broker.submit(lim(SELL, 105.0, "t", reduce_only=True, tif=TIF.GTC))
    r.broker.link_oca(["s", "t"], "g1")
    assert {t.order.ocaGroup for t in r.tr.trades.values() if t.order.orderRef in ("lvb|s", "lvb|t")} == {"g1"}
    with pytest.raises(OrderError):
        r.broker.link_oca(["s"], "g2")


# ------------------------------------------------------------------------------------------------------------ GTC survives, DAY does not
def test_gateway_restart_keeps_gtc_expires_day_and_blocks_trading_while_down():
    r = Rig()
    long_position(r)
    stop = r.broker.place_protective_stop("MNQ", 1, 90.0)
    r.broker.events()
    r.broker.submit(lim(BUY, 80.0, "day"))
    r.tr.restart_gateway()
    with pytest.raises(BrokerDisconnected):
        r.broker.positions()
    placed = sum(1 for c in r.tr.calls if c[0] == "placeOrder")
    with pytest.raises(BrokerDisconnected):
        r.broker.submit(mkt(BUY, "while_down"))
    with pytest.raises(BrokerDisconnected):
        r.broker.connect()                                          # gateway still restarting: the connect itself fails, no order, no crash
    r.tr.wait_for_2fa()
    with pytest.raises(BrokerDisconnected):
        r.broker.connect()
    assert sum(1 for c in r.tr.calls if c[0] == "placeOrder") == placed and r.broker.health().connected is False
    r.tr.finish_restart()
    r.broker.connect()
    evs = r.broker.events()
    assert [e.kind for e in evs].count(EventKind.RECONNECT) == 1 and any(e.kind is EventKind.EXPIRED and e.client_id == "day" for e in evs)
    assert r.broker.get_order("day").status is OrderStatus.EXPIRED and r.broker.get_order(stop.client_id).status is OrderStatus.WORKING
    assert {o.client_id for o in r.broker.server_open_orders()} == {stop.client_id} and r.broker.positions()["MNQ"].qty == 1


# ------------------------------------------------------------------------------------------------------------ resync after disconnect / connectivity loss
def test_fills_during_a_socket_drop_arrive_once_after_reconnect_even_with_duplicate_callbacks():
    r = Rig()
    r.push(100.0, 101.0, 99.0, 100.0)
    r.broker.submit(mkt(BUY, "m", 2))
    r.broker.events()
    r.tr.drop_socket()
    r.push(100.0, 101.0, 99.0, 100.0)                               # the fill happens while we are away
    with pytest.raises(BrokerDisconnected):
        r.broker.positions()
    r.broker.connect()
    fills = [e for e in r.broker.events() if e.kind in (EventKind.FILL, EventKind.PARTIAL_FILL)]
    assert len(fills) == 1 and fills[0].fill.qty == 2 and r.broker.get_order("m").status is OrderStatus.FILLED
    r.broker.connect()                                             # idempotent: connected already, no new events
    assert not [e for e in r.broker.events() if e.kind is EventKind.FILL]
    r.tr.duplicate_next_callbacks(3)
    r.broker.submit(mkt(SELL, "x", 1))
    r.push(100.0, 101.0, 99.0, 100.0)
    evs = [e for e in r.broker.events() if e.kind is EventKind.FILL]
    assert len(evs) == 1 and r.broker.positions()["MNQ"].qty == 1


def test_connectivity_lost_1100_blocks_calls_and_1102_triggers_resync():
    r = Rig()
    r.push(100.0, 101.0, 99.0, 100.0)
    r.broker.submit(mkt(BUY, "m"))
    r.broker.events()
    r.tr.connectivity_lost()
    assert r.broker.health().connected is False and [e.reason for e in r.broker.events() if e.kind is EventKind.DISCONNECT] == ["ib_1100"]
    with pytest.raises(BrokerDisconnected):
        r.broker.open_orders()
    r.push(100.0, 101.0, 99.0, 100.0)                               # fills while connectivity is lost (no callbacks)
    r.tr.connectivity_restored(data_lost=False)
    n = r.broker.n_resyncs
    assert r.broker.positions()["MNQ"].qty == 1 and r.broker.n_resyncs == n + 1             # the first call after 1102 resyncs
    assert [e.kind for e in r.broker.events()].count(EventKind.FILL) == 1
    r.tr.connectivity_lost()
    r.tr.connectivity_restored(data_lost=True)
    assert r.broker.get_order("m").status is OrderStatus.FILLED and r.broker.n_resyncs == n + 1
    r.broker.positions()
    assert r.broker.n_resyncs == n + 2


def test_an_order_that_vanished_at_the_broker_is_detected_at_resync():
    r = Rig()
    r.push(100.0, 101.0, 99.0, 100.0)
    o = r.broker.submit(lim(BUY, 90.0, "stop-like", tif=TIF.GTC))
    r.broker.events()
    r.tr.drop_order(int(o.broker_id))
    assert o.status is OrderStatus.WORKING                           # we cannot know until we look
    r.tr.drop_socket()
    r.broker.connect()
    assert o.status is OrderStatus.CANCELLED and o.reject_reason == "vanished_at_resync" and ("vanished_order", {"client_id": "stop-like", "order_id": int(o.broker_id)}) in r.broker.anomalies
    assert any(e.kind is EventKind.CANCEL and e.reason == "vanished_at_resync" for e in r.broker.events())


# ------------------------------------------------------------------------------------------------------------ margin, history, errors
def test_what_if_margin_and_snapshot():
    r = Rig()
    long_position(r)
    ms = r.broker.margin_snapshot()
    assert ms.init_margin == 1200.0 and ms.maint_margin == 1100.0 and ms.excess_liquidity == pytest.approx(ms.net_liquidation - 1100.0)
    imp = r.broker.what_if_margin(mkt(BUY, "w", 2))
    assert imp.init_margin_change == 2400.0 and imp.maint_margin_change == 2200.0 and not imp.would_reject
    assert r.broker.get_order("w") is None and len(r.broker.open_orders()) == 0
    r.tr.set_margin(10**6, 10**6 - 1)
    assert r.broker.what_if_margin(mkt(BUY, "w2", 1)).would_reject is True
    r.tr.whatif_unavailable()
    with pytest.raises(IbkrError, match="unavailable"):
        r.broker.what_if_margin(mkt(BUY, "w3", 1))
    st = r.broker.account_state()
    assert st.equity == pytest.approx(ms.net_liquidation) and st.balance == pytest.approx(st.equity - st.open_pnl)


def test_historical_daily_returns_completed_bars_only_and_raises_on_errors():
    bars = synthetic_daily_bars(5, 12, start=dt.date(2023, 11, 14), contract="X")
    r = Rig({"MNQ": bars})
    r.tr.venue.advance_to(day_close_ns(bars[7].day))
    r.clock.advance_to(day_close_ns(bars[7].day) + 3600 * 10**9)
    spec = r.broker.resolve_contract("MNQ", r.clock.now_ns())
    got = r.broker.historical_daily(spec, 5)
    assert [b.day for b in got] == [b.day for b in bars[3:8]] and all(b.contract == spec.symbol for b in got)
    # the clock before the last bar's close hour: that bar is partial and is dropped
    r2 = Rig({"MNQ": bars})
    r2.tr.venue.advance_to(day_close_ns(bars[6].day))
    r2.clock.advance_to(day_close_ns(bars[7].day) - 6 * 3600 * 10**9)         # 15:00 UTC of day 7: that day's bar is still being built
    real = r2.tr.reqHistoricalData
    from tradingharness.brokers.ib_types import IbBar
    r2.tr.reqHistoricalData = lambda *a: real(*a) + [IbBar(bars[7].day.strftime("%Y%m%d"), 1.0, 2.0, 0.5, 1.5, 1.0, 1)]
    assert [b.day for b in r2.broker.historical_daily(r2.broker.resolve_contract("MNQ", r2.clock.now_ns()), 3)] == [b.day for b in bars[4:7]]
    r.tr.fail_next_historical(162)
    with pytest.raises(IbkrError, match="162"):
        r.broker.historical_daily(spec, 3)
    assert r.broker.historical_daily(spec, 0) == []


def test_error_table_classification_and_unknown_codes_are_never_silent():
    assert all(isinstance(v, ErrClass) for v in ERROR_TABLE.values())
    assert [classify_error(c) for c in (1100, 1101, 1102)] == [ErrClass.CONN_LOST, ErrClass.CONN_RESTORED_DATA_LOST, ErrClass.CONN_RESTORED_OK]
    assert classify_error(2104) is ErrClass.INFO and classify_error(201) is ErrClass.ORDER_REJECT and classify_error(424242) is ErrClass.UNKNOWN
    r = Rig()
    r.tr.handlers.on_error(-1, 424242, "mystery")
    r.tr.handlers.on_error(-1, 2104, "market data farm connection is OK")
    assert ("unknown_error_code", {"code": 424242, "req_id": -1}) in r.broker.anomalies and len(r.broker.anomalies) == 1
    assert (2104, "info", -1) in r.broker.error_log


# ------------------------------------------------------------------------------------------------------------ unverified markers, determinism
def test_unverified_facts_stay_marked_and_no_figures_are_invented():
    need = {"paper_account_prefix", "oca_futures", "gtc_stop_futures", "rate_limits", "margins_fees", "error_codes", "gateway_lifecycle", "excess_liquidity"}
    assert need <= set(UNVERIFIED) and all(len(v) > 20 for v in UNVERIFIED.values())
    assert ibkr_mod.RATE_LIMIT_MSGS_PER_S is None                   # not enforced, not invented
    src = (ROOT / "tradingharness" / "brokers" / "ibkr.py").read_text(encoding="utf-8")
    assert src.count("UNVERIFIED") >= 12
    import re
    assert not re.search(r"(?i)(margin|commission|fee)\w*\s*[:=]\s*\d{3,}", src), "no margin/fee figure may be hard-coded"


def _scripted_run():
    r = Rig()
    r.push(100.0, 101.0, 99.0, 100.0)
    r.broker.submit(mkt(BUY, "e", 2))
    r.push(100.0, 101.0, 99.0, 100.5)
    r.broker.place_protective_stop("MNQ", 2, 98.0)
    r.tr.drop_socket()
    r.push(100.0, 100.5, 97.0, 97.5)
    r.push(97.0, 98.0, 96.0, 97.0)
    r.broker.connect()
    return [(e.kind.value, e.client_id, e.price, e.qty, e.reason, e.seq) for e in r.broker.events()], r.tr.venue.snapshot()


def test_scripted_scenario_is_deterministic():
    a, b = _scripted_run(), _scripted_run()
    assert json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)
    assert any(k == "fill" for k, *_ in a[0])


# ------------------------------------------------------------------------------------------------------------ 250-day run with gateway faults
def _drive(faults: bool, n_days=250, seed=17):
    import random
    bars = synthetic_daily_bars(seed, n_days, start=dt.date(2023, 11, 14), daily_vol=0.012, contract="X")
    r = Rig({"MES": bars}, root="MES")
    rng, frng = random.Random(seed + 1), random.Random(seed + 2)
    br, tr = r.broker, r.tr
    held, naked, opposite, events = 0, 0, 0, []
    for i, b in enumerate(bars):
        fault = frng.choice(["drop", "lost", "restart", None, None, None]) if faults and i > 3 else None
        if fault == "drop":
            tr.drop_socket()
        elif fault == "lost":
            tr.connectivity_lost()
        tr.advance_to(day_close_ns(b.day))
        r.clock.advance_to(max(r.clock.now_ns(), day_close_ns(b.day)))
        if fault == "restart":
            tr.restart_gateway()
        if fault in ("drop", "restart"):
            if fault == "restart":
                tr.finish_restart()
            br.connect()
        elif fault == "lost":
            tr.connectivity_restored(data_lost=True)
        events += br.events()
        pos = br.positions().get("MES")
        close = b.close
        if pos is None:
            held = 0
            if not br.open_orders() and rng.random() < 0.25:
                br.submit(mkt(rng.choice([BUY, SELL]), f"e{i}", rng.choice([1, 2]), sym="MES"))
        else:
            held += 1
            stops = [o for o in br.server_open_orders() if o.type is OrderType.STOP]
            if held >= 6:
                br.cancel_all("MES")
                br.submit(mkt(-pos.side, f"x{i}", abs(pos.qty), sym="MES", reduce_only=True))
                held = 0
            elif not stops:
                br.place_protective_stop("MES", abs(pos.qty), round(close * (1 - pos.side * 0.015) * 4) / 4)
        pos = br.positions().get("MES")
        if pos is not None:
            stops = [o for o in br.server_open_orders() if o.type is OrderType.STOP and o.is_working]
            if not stops and not any(o.client_id.startswith("x") for o in br.open_orders()):
                naked += 1
            if any(o.side == pos.side for o in stops):
                opposite += 1
    return br, tr, events, naked, opposite


def test_250_day_run_with_socket_drops_connectivity_loss_and_gateway_restarts_matches_the_no_fault_run():
    br0, tr0, ev0, naked0, opp0 = _drive(False)
    br1, tr1, ev1, naked1, opp1 = _drive(True)
    fills0 = [(f.ts_ns, f.price, f.qty, f.side) for f in tr0.venue.inner.fills]
    fills1 = [(f.ts_ns, f.price, f.qty, f.side) for f in tr1.venue.inner.fills]
    assert len(fills0) >= 20 and fills0 == fills1
    assert tr0.venue.inner.balance == tr1.venue.inner.balance and br0.positions().keys() == br1.positions().keys()
    assert naked0 == 0 and naked1 == 0 and opp0 == 0 and opp1 == 0
    f0 = [(e.fill.ts_ns, e.fill.price, e.fill.qty) for e in ev0 if e.kind in (EventKind.FILL, EventKind.PARTIAL_FILL)]
    f1 = [(e.fill.ts_ns, e.fill.price, e.fill.qty) for e in ev1 if e.kind in (EventKind.FILL, EventKind.PARTIAL_FILL)]
    assert f0 == f1 and len(f1) == len(set((e.fill.order_id, e.fill.ts_ns, e.fill.price, e.fill.qty, e.seq) for e in ev1 if e.fill is not None))
    assert br1.n_resyncs > 20 and br0.n_resyncs == 1
    assert br1.anomalies == [] or all(a[0] != "unknown_error_code" for a in br1.anomalies)
