"""Deterministic 250-day fake run used by the T16 tests: a dumb plumbing-only driver (NOT a strategy, NOT an edge) around FakeSwingBroker and the
SwingRecorder. Random entries, a 1.5% GTC protective stop placed the day after the fill, a time exit after 6 days, a few injected gaps and a
broker restart. Everything is seeded; two runs with the same arguments produce byte-identical files."""

from __future__ import annotations

import json
import random
from pathlib import Path

from tradingharness.instruments import get_instrument
from tradingharness.orders import BUY, SELL, OrderRequest, OrderType
from tradingharness.clock import ManualClock, day_close_ns
from tradingharness.fake_broker import FakeBrokerConfig, FakeSwingBroker
from tradingharness.notifier import SwingNotifier
from tradingharness.recorder import SwingRecorder
from tradingharness.synth import synthetic_daily_bars

SYM = "MES"


def run_fake(workdir, notifier=None, *, n_days: int = 250, seed: int = 11, fee: float = 0.0, p_entry: float = 0.2, hold_days: int = 6):
    wd = Path(workdir)
    bars = synthetic_daily_bars(seed, n_days, daily_vol=0.012, contract="MESH4")
    clock = ManualClock(day_close_ns(bars[0].day) - 10**9 * 3600 * 30)
    broker = FakeSwingBroker({SYM: bars}, FakeBrokerConfig(start_balance=50_000.0), clock)
    mult = get_instrument(SYM).point_value
    rec = SwingRecorder(wd, bot_name="t16", start_balance=50_000.0, multiplier_of=lambda s: get_instrument(s).point_value, now_ns=clock.now_ns,
                        fee_per_side_usd=fee, notifier=notifier if notifier is not None else SwingNotifier(), margin_buffer_pct=20.0,
                        notes=("synthetic data; plumbing run only",))
    rng = random.Random(seed + 1000)
    gap_days = {rng.randrange(20, n_days - 5) for _ in range(6)}
    held, n_entries = 0, 0
    for i, b in enumerate(bars):
        ts = day_close_ns(b.day)
        for ev in broker.advance_to(ts):
            rec.on_event(ev)
        close = broker.processed_bars(SYM)[-1].close
        rec.end_of_day(b.day, ts, {SYM: close}, broker.account_state().equity, broker.margin_snapshot())
        if i == n_days - 1:
            break
        pos = broker.positions().get(SYM)
        if pos is None or pos.qty == 0:
            held = 0
            if not any(o.reduce_only if hasattr(o, "reduce_only") else o.req.reduce_only for o in broker.open_orders()) and not broker.open_orders():
                if rng.random() < p_entry:
                    side, qty = rng.choice([BUY, SELL]), rng.choice([1, 2])
                    n_entries += 1
                    stop = round(close * (1 - side * 0.015) * 4) / 4
                    rec.journal.intend(SYM, strategy="plumbing_random", side=side, qty=qty, intended_entry=close, stop=stop, signal_day=b.day.isoformat(),
                                       snapshot={"close": close, "rule": "random", "entry_no": n_entries}, now_ns=clock.now_ns(), predicted_entry=close)
                    broker.submit(OrderRequest(SYM, side, qty, OrderType.MARKET, client_id=f"e{n_entries}"))
        else:
            held += 1
            has_stop = any(o.req.type is OrderType.STOP for o in broker.open_orders())
            if held >= hold_days:
                broker.cancel_all(SYM)
                rec.journal.expect_exit(SYM, "signal")
                broker.submit(OrderRequest(SYM, -pos.side, abs(pos.qty), OrderType.MARKET, reduce_only=True, client_id=f"x{i}"))
                held = 0
            elif not has_stop:
                px = round(close * (1 - pos.side * 0.015) * 4) / 4
                broker.place_protective_stop(SYM, abs(pos.qty), px)
                rec.journal.set_stop(SYM, px, "protective", clock.now_ns())
        if i in gap_days:
            broker.inject_gap(SYM, rng.choice([-0.04, 0.04, -0.025]))
    rec.close()
    return rec, broker, n_entries


def engine_files(wd) -> dict:
    """Every engine-owned output file (bytes) under ``wd`` (the notifier writes elsewhere)."""
    wd = Path(wd)
    return {str(p.relative_to(wd)): p.read_bytes() for p in sorted(wd.rglob("*")) if p.is_file()}


def snap_bytes(broker) -> bytes:
    return json.dumps(broker.snapshot(), sort_keys=True).encode()
