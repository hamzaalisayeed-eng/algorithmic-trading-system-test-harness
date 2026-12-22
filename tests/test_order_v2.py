"""Swing T2: order model v2 (TIF, oca_group, contract_id, contract_expiry, STOP_LIMIT). Defaults keep v1 behaviour."""

import datetime as dt

import pytest

from tradingharness.orders import BUY, SELL, TIF, OrderError, OrderRequest, OrderType, validate_oca_group
from tradingharness.simbroker import OrderSimBroker


def test_defaults_are_v1():
    r = OrderRequest("MES", BUY, 1)
    assert (r.tif, r.oca_group, r.contract_id, r.contract_expiry) == (TIF.DAY, "", "", None)
    assert {t.value for t in OrderType} >= {"market", "limit", "stop", "trailing_stop"}


def test_tif_coercion_and_garbage():
    assert OrderRequest("MES", SELL, 1, "stop", stop_price=10.0, tif="gtc").tif is TIF.GTC
    with pytest.raises(OrderError, match="time in force"):
        OrderRequest("MES", SELL, 1, "stop", stop_price=10.0, tif="forever")


def test_gtc_rules():
    OrderRequest("MES", SELL, 1, OrderType.STOP, stop_price=10.0, tif=TIF.GTC)
    with pytest.raises(OrderError, match="does not rest"):
        OrderRequest("MES", BUY, 1, tif=TIF.GTC)                       # market + GTC
    with pytest.raises(OrderError, match="GTC"):
        OrderRequest("MES", SELL, 1, OrderType.STOP, stop_price=10.0, tif=TIF.GTC, expire_after_minutes=5)
    with pytest.raises(OrderError):                                    # GTC stop without a stop price
        OrderRequest("MES", SELL, 1, OrderType.STOP, tif=TIF.GTC)


def test_stop_limit_rules():
    OrderRequest("MES", BUY, 1, OrderType.STOP_LIMIT, stop_price=100.0, limit_price=101.0)
    OrderRequest("MES", SELL, 1, OrderType.STOP_LIMIT, stop_price=100.0, limit_price=99.0)
    for kw in (dict(stop_price=100.0), dict(limit_price=100.0), dict(stop_price=100.0, limit_price=101.0, trail_ticks=2)):
        with pytest.raises(OrderError):
            OrderRequest("MES", BUY, 1, OrderType.STOP_LIMIT, **kw)
    with pytest.raises(OrderError, match="aggressive"):
        OrderRequest("MES", BUY, 1, OrderType.STOP_LIMIT, stop_price=100.0, limit_price=99.0)
    with pytest.raises(OrderError, match="aggressive"):
        OrderRequest("MES", SELL, 1, OrderType.STOP_LIMIT, stop_price=100.0, limit_price=101.0)


def test_other_types_still_refuse_foreign_prices():
    with pytest.raises(OrderError):
        OrderRequest("MES", BUY, 1, OrderType.STOP, stop_price=1.0, limit_price=1.0)
    with pytest.raises(OrderError):
        OrderRequest("MES", BUY, 1, OrderType.LIMIT, limit_price=1.0, stop_price=1.0)


def test_contract_fields():
    r = OrderRequest("MES", BUY, 1, contract_id="CID1", contract_expiry=dt.date(2027, 3, 19))
    assert r.contract_expiry == dt.date(2027, 3, 19)
    with pytest.raises(OrderError, match="date"):
        OrderRequest("MES", BUY, 1, contract_expiry="2027-03-19")
    with pytest.raises(OrderError, match="date"):
        OrderRequest("MES", BUY, 1, contract_expiry=dt.datetime(2027, 3, 19))
    with pytest.raises(OrderError, match="strings"):
        OrderRequest("MES", BUY, 1, contract_id=5)


def _s(cid, grp="g", sym="MES"):
    return OrderRequest(sym, SELL, 1, OrderType.STOP, stop_price=10.0, client_id=cid, oca_group=grp, tif=TIF.GTC)


def test_oca_group_validation():
    validate_oca_group([_s("a"), _s("b")])
    with pytest.raises(OrderError, match="at least 2"):
        validate_oca_group([_s("a")])
    with pytest.raises(OrderError, match="same non-empty"):
        validate_oca_group([_s("a"), _s("b", grp="h")])
    with pytest.raises(OrderError, match="same non-empty"):
        validate_oca_group([_s("a", grp=""), _s("b", grp="")])
    with pytest.raises(OrderError, match="same symbol"):
        validate_oca_group([_s("a"), _s("b", sym="MNQ")])
    with pytest.raises(OrderError, match="distinct"):
        validate_oca_group([_s("a"), _s("a")])


def test_sim_rejects_stop_limit_cleanly():
    b = OrderSimBroker(cost_profile=None)
    o = b.submit(OrderRequest("MNQ", BUY, 1, OrderType.STOP_LIMIT, stop_price=100.0, limit_price=101.0, client_id="x"))
    assert o.status.value == "rejected" and o.reject_reason == "stop_limit_unsupported"


