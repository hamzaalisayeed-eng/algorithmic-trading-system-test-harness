"""Swing T14: portfolio guard, persistent latch, control-plane wiring (KILL/HALTED), verified flatten on the fake, digest-pinned limits."""
import datetime as dt
import json

import pytest

from tradingharness.live import EXIT_FLATTEN_FAILED, EXIT_KILLED, EXIT_RULE_HALT
from tradingharness.live.control import KILL, KillSwitch, read_halt_marker, write_kill
from tradingharness.live.launcher import classify_exit
from tradingharness.orders import BUY, SELL, OrderRequest, OrderType
from tradingharness.clock import ManualClock, day_close_ns
from tradingharness.config import PortfolioLimits
from tradingharness.guard import LatchState, LimitsChanged, PortfolioGuard, enforce
from tradingharness.types import MarginSnapshot
from tests.swing_helpers import SYM, Rec, buy, close_of, flat_bars, mk1

LIM = PortfolioLimits(max_daily_loss_pct=2.0, max_weekly_loss_pct=4.0, max_drawdown_pct=10.0, max_consecutive_losses=3, cooldown_days=2, gap_halt_pct=4.0)
MON = dt.date(2024, 1, 1)                      # a Monday
NAME = "swingbot"


def at(day, hour=21):
    return day_close_ns(day, hour)


class G:
    """A guard on a manual clock with a state dir."""

    def __init__(self, tmp_path, limits=LIM, start=MON):
        self.tmp = tmp_path
        self.clock = ManualClock(at(start))
        self.audit = Rec()
        self.path = tmp_path / "guard.json"
        self.sd = tmp_path / "state"
        self.limits = limits
        self.g = self.new()

    def new(self, limits=None):
        return PortfolioGuard(limits or self.limits, self.path, self.clock, state_dir=self.sd, name=NAME, audit=self.audit)

    def mark(self, day, equity):
        self.clock.advance_to(max(self.clock.now_ns(), at(day)))
        return self.g.on_equity(at(day), equity)


def entry(side=BUY, qty=1, **kw):
    return OrderRequest(SYM, side, qty, OrderType.MARKET, client_id="x", **kw)


def d(n):
    return MON + dt.timedelta(days=n)


# ------------------------------------------------------------------------------------------------ scenario table
def test_quiet_account_never_latches(tmp_path):
    t = G(tmp_path)
    for i, eq in enumerate([5000, 5010, 4990, 5020, 5005]):
        assert t.mark(d(i), eq) == []
    assert t.g.latched is LatchState.NONE and t.g.check_entry(entry()).allowed


def test_daily_loss_latches_no_new_entries_until_the_next_day(tmp_path):
    t = G(tmp_path)
    t.mark(d(0), 5000)
    acts = t.mark(d(1), 4890)                                         # -2.2% on the day
    assert [a.kind for a in acts] == ["latch"] and t.g.latched is LatchState.NO_NEW_ENTRIES
    assert not t.g.check_entry(entry()).allowed
    assert t.g.check_entry(entry(SELL, 1, reduce_only=True)).allowed          # exits and stops are never blocked
    assert t.g.check_entry(entry(SELL, 1), position_qty=1).allowed            # an exit that is not flagged reduce-only is recognised too
    assert not t.g.check_entry(entry(SELL, 2), position_qty=1).allowed         # reversing through zero is an entry
    t.clock.advance_to(at(d(2), 0))
    assert t.g.latched is LatchState.NONE and t.g.check_entry(entry()).allowed


def test_weekly_loss_latches_until_monday(tmp_path):
    t = G(tmp_path)
    t.mark(d(-3), 5000)                                               # Friday before
    for i, eq in enumerate([4960, 4920, 4880, 4800]):                  # Mon..Thu: -0.8% a day, none breaches the daily limit
        assert t.mark(d(i), eq) == [] or i == 3
    assert t.g.latched is LatchState.NO_NEW_ENTRIES and "weekly" in t.g.latch_reason
    t.clock.advance_to(at(d(5)))                                      # Saturday
    assert t.g.latched is LatchState.NO_NEW_ENTRIES
    t.clock.advance_to(at(d(7), 0))                                   # next Monday
    assert t.g.latched is LatchState.NONE


def test_drawdown_latches_flatten_and_halt_and_writes_control_files(tmp_path):
    t = G(tmp_path)
    t.mark(d(0), 5000)
    t.mark(d(1), 5300)                                                # high-water
    t.mark(d(2), 5100)
    t.mark(d(3), 4950)
    acts = t.mark(d(4), 4760)                                         # -10.2% from 5300
    assert [a.kind for a in acts] == ["latch", "flatten", "halt"] and t.g.latched is LatchState.FLATTEN_AND_HALT
    kill = KillSwitch(t.sd, NAME).check()
    assert kill is not None and kill.flatten and "drawdown" in kill.reason
    m = read_halt_marker(t.sd, NAME)
    assert m["exit_code"] == EXIT_RULE_HALT and classify_exit(EXIT_RULE_HALT) != classify_exit(1)      # the unchanged launcher never restarts it
    assert not t.g.check_entry(entry()).allowed
    t.clock.advance_to(at(d(40)))
    assert t.g.latched is LatchState.FLATTEN_AND_HALT                 # no expiry for a hard latch


def test_consecutive_losses_and_a_win_in_between(tmp_path):
    t = G(tmp_path)
    t.mark(d(0), 5000)
    assert t.g.record_trade(-10) == [] and t.g.record_trade(-10) == [] and t.g.record_trade(+5) == []
    assert t.g.record_trade(-1) == [] and t.g.record_trade(-1) == []
    assert t.g.latched is LatchState.NONE
    acts = t.g.record_trade(-1)                                       # third in a row
    assert acts and t.g.latched is LatchState.NO_NEW_ENTRIES
    t.clock.advance_to(at(d(1)))
    assert t.g.latched is LatchState.NO_NEW_ENTRIES                   # cooldown_days = 2
    t.clock.advance_to(at(d(2), 0))
    assert t.g.latched is LatchState.NONE


def test_gap_halt_threshold(tmp_path):
    t = G(tmp_path)
    t.mark(d(0), 5000)
    assert t.g.on_gap("MES", -3.0) == [] and t.g.latched is LatchState.NONE
    assert t.g.on_gap("MES", -5.0) and t.g.latched is LatchState.NO_NEW_ENTRIES
    assert t.g.on_gap("MES", -6.0) == []                              # nothing new while the same latch is running


def test_excess_liquidity_blocks_entries_not_exits(tmp_path):
    t = G(tmp_path)
    acct = MarginSnapshot(1, 1000.0, 1100.0, 1100.0, -100.0)
    assert not t.g.check_entry(entry(), acct).allowed
    assert t.g.check_entry(entry(SELL, 1, reduce_only=True), acct).allowed


# ------------------------------------------------------------------------------------------------ persistence, tamper, digest
def test_soft_and_hard_latch_survive_restart(tmp_path):
    t = G(tmp_path)
    t.mark(d(0), 5000)
    t.mark(d(1), 4890)
    t2 = t.new()                                                      # process restart
    assert t2.latched is LatchState.NO_NEW_ENTRIES and not t2.check_entry(entry()).allowed
    t.mark(d(2), 6000)                                                # (old object keeps running; irrelevant)
    t3 = G(tmp_path / "hard")
    t3.mark(d(0), 5000)
    t3.mark(d(1), 4400)
    assert t3.new().latched is LatchState.FLATTEN_AND_HALT


def test_deleting_the_kill_and_halt_files_does_not_clear_the_latch(tmp_path):
    t = G(tmp_path)
    t.mark(d(0), 5000)
    t.mark(d(1), 4400)
    for f in (t.sd / "bots" / NAME).iterdir():
        f.unlink()
    assert KillSwitch(t.sd, NAME).check() is None
    g2 = t.new()
    assert g2.latched is LatchState.FLATTEN_AND_HALT
    g2.reassert_controls()
    assert KillSwitch(t.sd, NAME).check().flatten and read_halt_marker(t.sd, NAME)["exit_code"] == EXIT_RULE_HALT


def test_editing_the_state_file_to_clear_a_latch_brings_the_guard_up_halted(tmp_path):
    t = G(tmp_path)
    t.mark(d(0), 5000)
    t.mark(d(1), 4400)
    s = json.loads(t.path.read_text())
    s["latch"] = {"state": "NONE", "reason": "", "since_ns": 0, "until_day": None}
    t.path.write_text(json.dumps(s))
    g2 = t.new()
    assert g2.latched is LatchState.FLATTEN_AND_HALT and "tampered" in g2.latch_reason
    t.path.write_text("garbage")
    assert t.new().latched is LatchState.FLATTEN_AND_HALT
    g2.release("operator", "reviewed", reset_high_water=True)
    assert g2.latched is LatchState.NONE and t.new().latched is LatchState.NONE


def test_limits_are_digest_pinned(tmp_path):
    t = G(tmp_path)
    t.mark(d(0), 5000)
    t.mark(d(1), 4890)                                                # soft latch in the state
    looser = PortfolioLimits(3.0, 4.0, 10.0, 3, 2, 4.0)
    with pytest.raises(LimitsChanged):
        t.new(looser)
    mixed = PortfolioLimits(1.0, 4.0, 12.0, 3, 2, 4.0)                # one tighter, one looser: refused
    with pytest.raises(LimitsChanged):
        t.new(mixed)
    tighter = PortfolioLimits(1.5, 3.0, 8.0, 2, 3, 3.0)
    g = t.new(tighter)
    assert g.latched is LatchState.NO_NEW_ENTRIES and g.limits == tighter           # latch kept, limits re-pinned
    with pytest.raises(LimitsChanged):
        t.new(LIM)                                                     # going back is now a loosening
    assert t.new(tighter).limits == tighter


def test_release_needs_who_and_why(tmp_path):
    t = G(tmp_path)
    with pytest.raises(ValueError):
        t.g.release("", "x")


# ------------------------------------------------------------------------------------------------ control plane on the fake broker
class Mkt:
    def __init__(self, tmp_path):
        self.bars = flat_bars(30)
        self.b = mk1(self.bars)
        self.i = 0
        self.b.submit(buy("e0"))
        self.step()
        self.b.place_protective_stop(SYM, 1, 4900.0)
        assert self.b.server_positions()[SYM].qty == 1

    def step(self):
        self.b.advance_to(close_of(self.bars[self.i]))
        self.i += 1


def test_manual_kill_flattens_verified_and_returns_exit_10(tmp_path):
    m = Mkt(tmp_path)
    sd = tmp_path / "state"
    assert enforce(KillSwitch(sd, NAME), None, m.b, step=m.step) is None
    write_kill(sd, NAME, flatten=True, reason="manual", ts_ns=1)
    rec = Rec()
    res = enforce(KillSwitch(sd, NAME), None, m.b, step=m.step, audit=rec)
    assert res.verified and res.exit_code == EXIT_KILLED
    assert m.b.server_positions() == {} and m.b.server_open_orders() == []     # flat, stops and everything else cancelled
    assert rec.of("flatten_verify", ok=True) and rec.of("kill")


def test_global_kill_file_also_works(tmp_path):
    m = Mkt(tmp_path)
    sd = tmp_path / "state"
    write_kill(sd, None, flatten=True, reason="global", ts_ns=1)
    assert enforce(KillSwitch(sd, NAME), None, m.b, step=m.step).verified and m.b.server_positions() == {}


def test_kill_without_flatten_cancels_entries_but_leaves_the_protective_stops(tmp_path):
    m = Mkt(tmp_path)
    sd = tmp_path / "state"
    m.b.submit(OrderRequest(SYM, BUY, 1, OrderType.LIMIT, limit_price=4000.0, client_id="pending-entry"))
    write_kill(sd, NAME, flatten=False, reason="pause", ts_ns=1)
    res = enforce(KillSwitch(sd, NAME), None, m.b, step=m.step)
    assert res.exit_code == EXIT_KILLED and m.b.server_positions()[SYM].qty == 1
    left = m.b.server_open_orders()
    assert len(left) == 1 and left[0].req.reduce_only and left[0].stop_price == 4900.0


def test_hard_latch_with_a_disconnect_still_ends_flat_with_exit_11(tmp_path):
    m = Mkt(tmp_path)
    t = G(tmp_path)
    t.mark(d(0), 5000)
    t.mark(d(1), 4400)                                                # drawdown latch
    m.b.disconnect()
    calls = {"n": 0}

    def reconnect():
        calls["n"] += 1
        m.b.reconnect()

    res = enforce(KillSwitch(t.sd, NAME), t.g, m.b, step=m.step, reconnect=reconnect)
    assert calls["n"] >= 1 and res.verified and res.exit_code == EXIT_KILLED          # the KILL file the guard wrote is seen first: exit 10 by the kill path
    assert m.b.server_positions() == {}
    # same without a KILL file (deleted): the latch alone drives it, exit 11
    m2 = Mkt(tmp_path / "x")
    for f in (t.sd / "bots" / NAME).iterdir():
        f.unlink()
    res2 = enforce(KillSwitch(t.sd, NAME), t.g, m2.b, step=m2.step)
    assert res2.verified and res2.exit_code == EXIT_RULE_HALT and m2.b.server_positions() == {}


def test_unverifiable_flatten_returns_exit_13(tmp_path):
    m = Mkt(tmp_path)
    sd = tmp_path / "state"
    write_kill(sd, NAME, flatten=True, reason="manual", ts_ns=1)
    m.b.disconnect()
    res = enforce(KillSwitch(sd, NAME), None, m.b, step=m.step, reconnect=None, max_tries=3)
    assert not res.verified and res.exit_code == EXIT_FLATTEN_FAILED and res.tries == 3
