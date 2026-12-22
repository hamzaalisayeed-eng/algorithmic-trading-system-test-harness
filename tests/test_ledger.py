"""Swing T12: intent ledger and reconciler (every mismatch class, policy outcomes, audit row per mismatch, crash at every step of an entry)."""
import datetime as dt

import pytest

from tradingharness.orders import TIF, OrderRequest, OrderType, BUY
from tradingharness.ledger import ADOPT_IF_TAGGED, DROP_INTENT, FLATTEN, HALT, SYNC_TO_BROKER, Intent, IntentLedger, ReconcilePolicy, reconcile
from tests.swing_helpers import SYM, Rec, buy, close_of, flat_bars, mk1, sell

D = dt.date(2024, 1, 2)


def intent(target=1, held=0, stop=4900.0, contract="", sym=SYM):
    return Intent(sym, target, stop, D, "test", contract, held)


def setup(n=12, **cfg):
    bars = flat_bars(n)
    return mk1(bars, **cfg), bars


def bar(b, bars, i):
    b.advance_to(close_of(bars[i]))


def long_one(b, bars, qty=1):
    b.submit(buy("e0", qty))
    bar(b, bars, 0)
    assert b.server_positions()[SYM].qty == qty


def test_ledger_roundtrip_restart_and_fill_idempotence(tmp_path):
    p = tmp_path / "ledger.json"
    L = IntentLedger(p)
    L.set(SYM, intent(2, 0))
    L.set_meta("k", {"a": 1})
    L2 = IntentLedger(p)                                              # a restarted process sees the same state
    assert L2.get() == L.get() and L2.get_meta("k") == {"a": 1}
    b, bars = setup()
    b.submit(buy("e0", 2))
    bar(b, bars, 0)
    f = b.inner.fills[0]
    assert L2.apply_fill(f) is True and L2.apply_fill(f) is False       # a duplicated event changes nothing
    assert L2.intent(SYM).held_qty == f.qty
    assert IntentLedger(p).intent(SYM).held_qty == f.qty
    with pytest.raises(ValueError):
        L2.set("OTHER", intent())
    p.write_text("not json")
    with pytest.raises(ValueError):
        IntentLedger(p)


def test_closed_intent_is_removed_by_the_closing_fill(tmp_path):
    L = IntentLedger(tmp_path / "l.json")
    b, bars = setup()
    L.set(SYM, intent(1, 0))
    b.submit(buy("e0"))
    bar(b, bars, 0)
    L.apply_fill(b.inner.fills[-1])
    L.set(SYM, intent(0, 1))                                          # exit planned
    b.submit(sell("x0"))
    bar(b, bars, 1)
    L.apply_fill(b.inner.fills[-1])
    assert L.get() == {}


def run(b, L, **pol):
    rec, seen = Rec(), []
    rep = reconcile(L, b, ReconcilePolicy(**pol), audit=rec, notify=seen.append)
    assert len(rec.of("reconcile", status="finding")) == len(rep.findings) == len(seen)       # one audit row and one notification per finding
    return rep, rec


def test_clean_state_has_no_findings(tmp_path):
    b, bars = setup()
    L = IntentLedger(tmp_path / "l.json")
    L.set(SYM, intent(1, 0))
    b.submit(buy("e0"))
    bar(b, bars, 0)
    L.apply_fill(b.inner.fills[-1])
    b.place_protective_stop(SYM, 1, 4900.0)
    rep, _ = run(b, L)
    assert rep.clean and rep.findings == []


def test_extra_position_halt_flatten_adopt(tmp_path):
    b, bars = setup()
    long_one(b, bars)
    L = IntentLedger(tmp_path / "l.json")
    rep, _ = run(b, L)
    assert rep.halt and rep.kinds() == ["extra_position", "missing_stop"][:1] + rep.kinds()[1:]
    assert rep.findings[0].kind == "extra_position" and rep.findings[0].action == "halt"
    rep, _ = run(b, L, on_extra_position=ADOPT_IF_TAGGED)               # untagged: cannot adopt
    assert rep.halt
    b.place_protective_stop(SYM, 1, 4900.0)                            # our own tagged stop makes it adoptable
    rep, _ = run(b, L, on_extra_position=ADOPT_IF_TAGGED)
    assert rep.ok and L.intent(SYM).held_qty == 1 and L.intent(SYM).stop == 4900.0 and L.intent(SYM).strategy == "adopted"
    L2 = IntentLedger(tmp_path / "l2.json")
    rep, _ = run(b, L2, on_extra_position=FLATTEN)
    assert rep.ok and rep.findings[0].action == "flatten"
    bar(b, bars, 1)
    assert b.server_positions() == {}


def test_missing_position_halt_or_drop(tmp_path):
    b, bars = setup()
    L = IntentLedger(tmp_path / "l.json")
    L.set(SYM, intent(1, 1))
    rep, _ = run(b, L)
    assert rep.halt and rep.findings[0].kind == "missing_position"
    rep, _ = run(b, L, on_missing_position=DROP_INTENT)
    assert rep.ok and L.get() == {}


def test_quantity_mismatch_halt_or_sync(tmp_path):
    b, bars = setup()
    long_one(b, bars, 3)
    L = IntentLedger(tmp_path / "l.json")
    L.set(SYM, intent(1, 1))                                           # intends 1, broker holds 3: not explainable by an in-flight fill
    rep, _ = run(b, L)
    assert rep.halt and rep.findings[0].kind == "qty_mismatch"
    rep, _ = run(b, L, on_qty_mismatch=SYNC_TO_BROKER)
    assert rep.ok and L.intent(SYM).held_qty == 3


def test_wrong_side(tmp_path):
    b, bars = setup()
    b.submit(sell("s0", 1))
    bar(b, bars, 0)
    L = IntentLedger(tmp_path / "l.json")
    L.set(SYM, intent(1, 1))
    rep, _ = run(b, L)
    assert rep.halt and rep.findings[0].kind == "wrong_side"
    rep, _ = run(b, L, on_wrong_side=FLATTEN)
    assert rep.ok and rep.findings[0].action == "flatten"


def test_contract_month_mismatch(tmp_path):
    b, bars = setup()
    long_one(b, bars)
    b.place_protective_stop(SYM, 1, 4900.0)
    L = IntentLedger(tmp_path / "l.json")
    L.set(SYM, intent(1, 1, contract="FAKE-MESZ3"))
    rep, _ = run(b, L)
    assert rep.halt and "contract_mismatch" in rep.kinds()
    rep, _ = run(b, L, on_contract_mismatch=SYNC_TO_BROKER)
    assert rep.ok and L.intent(SYM).contract == "FAKE-MES"


def test_orphan_stop_missing_stop_and_stop_size(tmp_path):
    b, bars = setup()
    long_one(b, bars, 2)
    L = IntentLedger(tmp_path / "l.json")
    L.set(SYM, intent(2, 2))
    rep, _ = run(b, L)
    assert rep.ok and rep.kinds() == ["missing_stop"]                  # reported only: the StopManager restores it
    b.place_protective_stop(SYM, 1, 4900.0)
    rep, _ = run(b, L)
    assert rep.kinds() == ["stop_qty_mismatch"]
    b.inner._pos.pop(SYM)                                              # the position vanished at the broker but its stop is still resting
    L.set(SYM, intent(0, 0))
    rep, _ = run(b, L)
    assert rep.kinds() == ["dead_intent", "orphan_stop"] and rep.ok
    assert [o for o in b.server_open_orders() if o.tif is TIF.GTC] == []


def test_orphan_stop_halt_policy_and_orphan_order(tmp_path):
    b, bars = setup()
    long_one(b, bars)
    b.place_protective_stop(SYM, 1, 4900.0)
    b.inner._pos.pop(SYM)
    L = IntentLedger(tmp_path / "l.json")
    rep, _ = run(b, L, on_orphan_stop="HALT")
    assert rep.halt and rep.kinds() == ["orphan_stop"]
    b2, bars2 = setup()
    b2.submit(buy("lim_ent", 1))                                       # an unfilled working order nobody intends
    rep, _ = run(b2, IntentLedger(tmp_path / "l3.json"))
    assert rep.kinds() == ["orphan_order"]
    assert [o for o in b2.server_open_orders() if o.symbol == SYM] == []


def test_disconnected_broker_blocks_without_raising(tmp_path):
    b, bars = setup()
    b.disconnect()
    rec = Rec()
    rep = reconcile(IntentLedger(tmp_path / "l.json"), b, audit=rec)
    assert rep.blocked and not rep.ok and rec.of("reconcile", status="blocked")


@pytest.mark.parametrize("step", ["intent_written", "order_submitted", "partial_fill", "full_fill", "stop_placed"])
def test_crash_at_each_step_of_an_entry_then_restart_is_consistent(tmp_path, step):
    p = tmp_path / "l.json"
    b, bars = setup(max_fill_per_bar=1)
    L = IntentLedger(p)
    L.set(SYM, intent(2, 0))                                           # write-ahead
    steps = ["intent_written"]
    if step != "intent_written":
        b.submit(OrderRequest(SYM, BUY, 2, OrderType.LIMIT, limit_price=5010.0, tif=TIF.GTC, client_id="e0"))
        steps.append("order_submitted")
    if step in ("partial_fill", "full_fill", "stop_placed"):
        bar(b, bars, 0)                                                # 1 of 2 lots; the bot dies before booking the fill
        steps.append("partial_fill")
    if step in ("full_fill", "stop_placed"):
        i = 1
        while b.server_positions()[SYM].qty < 2:
            bar(b, bars, i)
            i += 1
        steps.append("full_fill")
    if step == "stop_placed":
        b.place_protective_stop(SYM, 2, 4900.0)
        steps.append("stop_placed")
    assert steps[-1] == step
    L2 = IntentLedger(p)                                               # restart
    rec = Rec()
    rep = reconcile(L2, b, audit=rec)
    assert rep.ok, rep.findings
    held = b.server_positions().get(SYM)
    assert L2.intent(SYM).held_qty == (0 if held is None else held.qty)
    assert L2.intent(SYM).target_qty == 2
    again = reconcile(L2, b)                                           # idempotent: a second pass finds nothing new
    assert again.ok and [k for k in again.kinds() if k not in ("missing_stop", "stop_qty_mismatch")] == []
