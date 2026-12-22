"""Reusable SwingBroker CONFORMANCE suite (plan 3.1). Every adapter (the stub, the T8 ``FakeSwingBroker``, the later IBKR-on-fake) is run
through ``run_suite(make_harness)``. The suite RETURNS results instead of asserting so that a mutation test can check that a violating
adapter is caught; ``tests/swing/test_conformance.py`` turns failures into pytest failures.

A harness exposes: ``broker``; ``caps`` (subset of {"swing", "disconnect", "restart", "oca"}; "core" checks always run);
``step(o, h, l, c)`` (one market bar through market AND broker); and, per capability, ``disconnect()``/``reconnect()`` and ``restart()``.
A check whose capability is missing is SKIPPED, and the skip is part of the result (documented, not silent)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from tradingharness.orders import BUY, SELL, TIF, BrokerDisconnected, EventKind, OrderError, OrderRequest, OrderStatus, OrderType
from tradingharness.types import BrokerHealth, ContractSpec, MarginImpact, MarginSnapshot
from tests.helpers import bar

SYM = "MNQ"


@dataclass(frozen=True)
class Result:
    name: str
    status: str            # "pass" | "fail" | "skip"
    detail: str = ""


def mkt(side, cid, qty=1):
    return OrderRequest(SYM, side, qty, OrderType.MARKET, client_id=cid)


def lim(side, px, cid, qty=1, **kw):
    return OrderRequest(SYM, side, qty, OrderType.LIMIT, limit_price=px, client_id=cid, **kw)


def go_long(h, cid="m"):
    h.broker.submit(mkt(BUY, cid))
    h.step(100.0, 100.5, 99.75, 100.25)
    h.broker.events()


# ------------------------------------------------------------------------------------------------------------ core
def submit_is_idempotent(h):
    o1 = h.broker.submit(lim(BUY, 99.0, "a"))
    o2 = h.broker.submit(lim(BUY, 50.0, "a"))
    assert o2.client_id == "a" and o2.limit_price == 99.0, "a repeated client id must return the existing order unchanged"
    assert [o.client_id for o in h.broker.open_orders()] == ["a"], "a repeated client id must create no second order"
    assert o1.status in (OrderStatus.NEW, OrderStatus.WORKING)


def blank_client_id_refused(h):
    try:
        h.broker.submit(OrderRequest(SYM, BUY, 1, OrderType.LIMIT, limit_price=99.0))
    except OrderError:
        return
    raise AssertionError("a blank client id must be refused with OrderError")


def cancel_unknown_or_finished_is_false(h):
    assert h.broker.cancel("nope") is False
    h.broker.submit(lim(BUY, 99.0, "a"))
    assert h.broker.cancel("a") is True
    assert h.broker.cancel("a") is False, "cancelling an already cancelled order must return False"


def fills_are_unique_and_match_position(h):
    go_long(h)
    h.broker.submit(mkt(BUY, "m2", 2))
    h.step(100.0, 100.5, 99.75, 100.25)
    evs = h.broker.events()
    seqs = [e.seq for e in evs]
    assert len(seqs) == len(set(seqs)), "event sequence numbers must not repeat (no duplicates unless injected)"
    assert seqs == sorted(seqs)
    assert h.broker.positions()[SYM].qty == 3
    assert sum(e.fill.qty for e in evs if e.kind is EventKind.FILL) == 2


def reduce_only_without_position_rejected(h):
    o = h.broker.submit(OrderRequest(SYM, SELL, 1, OrderType.MARKET, reduce_only=True, client_id="r"))
    assert o.status is OrderStatus.REJECTED


def flatten_is_verified(h):
    go_long(h)
    h.broker.submit(OrderRequest(SYM, SELL, 1, OrderType.STOP, stop_price=90.0, reduce_only=True, client_id="s"))
    assert h.broker.flatten() >= 1
    h.step(100.0, 100.5, 99.75, 100.0)
    assert not h.broker.positions(), "flatten must end flat"
    assert not h.broker.open_orders(), "flatten must leave no resting order behind"


# ------------------------------------------------------------------------------------------------------------ disconnect
def disconnect_raises_then_reconnect_resyncs(h):
    go_long(h)
    before = {s: p.qty for s, p in h.broker.positions().items()}
    h.disconnect()
    try:
        h.broker.positions()
    except BrokerDisconnected:
        pass
    else:
        raise AssertionError("calls while disconnected must raise BrokerDisconnected")
    h.reconnect()
    evs = h.broker.events()
    assert any(e.kind is EventKind.RECONNECT for e in evs), "reconnect must emit RECONNECT"
    assert {s: p.qty for s, p in h.broker.positions().items()} == before


# ------------------------------------------------------------------------------------------------------------ swing surface
def health_and_contract(h):
    hl = h.broker.health()
    assert isinstance(hl, BrokerHealth) and hl.connected and hl.account_label in ("paper", "live")
    spec = h.broker.resolve_contract(SYM, 1_700_000_000_000_000_000)
    assert isinstance(spec, ContractSpec) and spec.multiplier > 0 and spec.tick_size > 0 and spec.contract_id
    bars = h.broker.historical_daily(spec, 5)
    assert 0 < len(bars) <= 5 and [b.day for b in bars] == sorted({b.day for b in bars}), "daily bars: ascending, no duplicates"


def server_view_matches_engine_view(h):
    go_long(h)
    h.broker.submit(lim(SELL, 150.0, "t", **{"reduce_only": True}))
    sp = h.broker.server_positions()
    assert {s: p.qty for s, p in sp.items()} == {s: p.qty for s, p in h.broker.positions().items()}
    assert {o.client_id for o in h.broker.server_open_orders()} == {o.client_id for o in h.broker.open_orders()}


def margin_is_sane_and_whatif_has_no_side_effect(h):
    go_long(h)
    ms = h.broker.margin_snapshot()
    assert isinstance(ms, MarginSnapshot) and ms.net_liquidation > 0 and ms.init_margin >= ms.maint_margin > 0
    n_before = len(h.broker.open_orders())
    imp = h.broker.what_if_margin(lim(BUY, 99.0, "w", 2))
    assert isinstance(imp, MarginImpact) and imp.init_margin_change >= 0
    assert len(h.broker.open_orders()) == n_before and h.broker.get_order("w") is None, "a what-if must not place an order"


def protective_stop_rules(h):
    try:
        h.broker.place_protective_stop(SYM, 1, 90.0)
    except OrderError:
        pass
    else:
        raise AssertionError("a protective stop without a position must be refused")
    go_long(h)
    try:
        h.broker.place_protective_stop(SYM, 2, 90.0)
    except OrderError:
        pass
    else:
        raise AssertionError("a protective stop larger than the position must be refused")
    o = h.broker.place_protective_stop(SYM, 1, 90.0)
    assert o.side == SELL and o.qty == 1 and o.type is OrderType.STOP and o.req.reduce_only and o.tif is TIF.GTC
    assert o.client_id in {w.client_id for w in h.broker.server_open_orders()}


def protective_stop_survives_restart(h):
    go_long(h)
    o = h.broker.place_protective_stop(SYM, 1, 90.0)
    pos_before = {s: p.qty for s, p in h.broker.server_positions().items()}
    h.restart()
    h.broker.events()
    assert {s: p.qty for s, p in h.broker.server_positions().items()} == pos_before
    ids = {w.client_id for w in h.broker.server_open_orders()}
    assert o.client_id in ids, "a GTC stop must survive a broker-side restart"


def oca_fill_cancels_sibling(h):
    go_long(h)
    h.broker.submit(OrderRequest(SYM, SELL, 1, OrderType.STOP, stop_price=90.0, reduce_only=True, client_id="o1", tif=TIF.GTC))
    h.broker.submit(lim(SELL, 105.0, "o2", reduce_only=True, tif=TIF.GTC))
    h.broker.link_oca(["o1", "o2"], "grp")
    h.step(100.0, 100.5, 99.75, 100.25)       # becomes working
    h.step(100.0, 106.0, 100.0, 105.5)        # target trades through
    assert h.broker.get_order("o2").status is OrderStatus.FILLED
    assert h.broker.get_order("o1").status is OrderStatus.CANCELLED, "an OCA sibling must be cancelled when the other fills"
    assert not h.broker.open_orders()


CHECKS: dict[str, tuple[str, Callable]] = {
    "submit_is_idempotent": ("core", submit_is_idempotent),
    "blank_client_id_refused": ("core", blank_client_id_refused),
    "cancel_unknown_or_finished_is_false": ("core", cancel_unknown_or_finished_is_false),
    "fills_are_unique_and_match_position": ("core", fills_are_unique_and_match_position),
    "reduce_only_without_position_rejected": ("core", reduce_only_without_position_rejected),
    "flatten_is_verified": ("core", flatten_is_verified),
    "disconnect_raises_then_reconnect_resyncs": ("disconnect", disconnect_raises_then_reconnect_resyncs),
    "health_and_contract": ("swing", health_and_contract),
    "server_view_matches_engine_view": ("swing", server_view_matches_engine_view),
    "margin_is_sane_and_whatif_has_no_side_effect": ("swing", margin_is_sane_and_whatif_has_no_side_effect),
    "protective_stop_rules": ("swing", protective_stop_rules),
    "protective_stop_survives_restart": ("restart", protective_stop_survives_restart),
    "oca_fill_cancels_sibling": ("oca", oca_fill_cancels_sibling),
}
# "restart" and "oca" checks use the swing surface too: a harness advertising them must also advertise "swing".


def warm_up(h) -> None:
    h.step(100.0, 100.5, 99.5, 100.0)
    h.broker.events()


def run_suite(make_harness: Callable, only: tuple = ()) -> list:
    """Run every check (or the named ones) on a FRESH harness each. Returns a list of ``Result``."""

    out = []
    for name, (cap, fn) in CHECKS.items():
        if only and name not in only:
            continue
        probe = make_harness()
        if cap != "core" and cap not in probe.caps:
            out.append(Result(name, "skip", f"harness lacks capability {cap!r}"))
            continue
        if cap in ("restart", "oca") and "swing" not in probe.caps:
            out.append(Result(name, "skip", "needs the swing surface"))
            continue
        h = make_harness()
        try:
            warm_up(h)
            fn(h)
            out.append(Result(name, "pass"))
        except AssertionError as e:
            out.append(Result(name, "fail", str(e) or "assertion failed"))
        except Exception as e:                     # an adapter that blows up is a failing adapter, not a crashing suite
            out.append(Result(name, "fail", f"{type(e).__name__}: {e}"))
    return out
