"""Plain data types shared by the paper engine (lean ``__slots__`` classes for the hot loop)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

__all__ = ["BarEvent", "DayInfo", "Ctx", "Plan", "ExitSignal", "CELL_STATES", "TRADING_STATES", "SIGNAL_STATES"]

#: Roster states. ``shadow``/``benched`` produce signals and shadow trades but no paper trades; ``retired`` drains and stops.
CELL_STATES: tuple[str, ...] = ("active", "probation", "benched", "retired", "shadow")
TRADING_STATES: tuple[str, ...] = ("active", "probation")          # may open realized (paper) trades
SIGNAL_STATES: tuple[str, ...] = ("active", "probation", "benched", "shadow")   # plugin keeps running


class BarEvent:
    """One COMPLETED 1-minute bar. ``ts_ns`` is the bar-OPEN timestamp, UTC nanoseconds since the epoch.

    ``una_close`` is the unadjusted close (the cost/notional reference price of a back-adjusted replay); it
    defaults to ``close`` (live per-contract bars are not adjusted).
    """

    __slots__ = ("symbol", "ts_ns", "open", "high", "low", "close", "volume", "una_close", "una_high", "una_low")

    def __init__(self, symbol: str, ts_ns: int, open: float, high: float, low: float, close: float,
                 volume: float = 0.0, una_close: Optional[float] = None, una_high: Optional[float] = None,
                 una_low: Optional[float] = None):
        self.symbol = symbol
        self.ts_ns = ts_ns
        self.open = open
        self.high = high
        self.low = low
        self.close = close
        self.volume = volume
        self.una_close = close if una_close is None else una_close
        self.una_high = high if una_high is None else una_high      # unadjusted extremes (round-number levels)
        self.una_low = low if una_low is None else una_low

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (f"BarEvent({self.symbol}, {self.ts_ns}, o={self.open}, h={self.high}, l={self.low}, "
                f"c={self.close}, v={self.volume})")


class DayInfo:
    """Exchange-schedule facts about one ET date (known in advance; carries no price information)."""

    __slots__ = ("date", "first_min", "last_min", "n_rth", "valid", "leg_first", "leg_last", "sess_idx", "leg_idx")

    def __init__(self, date: int, first_min: int, last_min: int, n_rth: int, valid: bool,
                 leg_first: int, leg_last: int, sess_idx: int, leg_idx: int):
        self.date = date                # ET date ordinal
        self.first_min = first_min      # first / last bar-open minute with the CORRECT flag [09:30, 16:00)
        self.last_min = last_min
        self.n_rth = n_rth
        self.valid = valid              # >= 60 correct-flag RTH bars (the research's session rule)
        self.leg_first = leg_first      # first / last bar-open minute with the LEGACY flag (09:30, 16:00]; -1 if none
        self.leg_last = leg_last
        self.sess_idx = sess_idx        # index among valid correct-flag sessions (-1 if not valid)
        self.leg_idx = leg_idx          # index among legacy sessions (-1 if none)


class Ctx:
    """What a plugin sees on a decision bar: bars up to and including the decision bar, nothing later."""

    __slots__ = ("symbol", "bar", "prev", "minute", "date", "td", "day", "is_rth", "is_leg", "is_first_rth",
                 "is_last_rth", "is_first_leg", "is_last_leg", "cal")

    def __init__(self, symbol, bar, prev, minute, date, td, day, is_rth, is_leg, is_first_rth, is_last_rth,
                 is_first_leg, is_last_leg, cal):
        self.symbol = symbol
        self.bar = bar
        self.prev = prev                # previous bar of the same symbol (None at the start)
        self.minute = minute            # ET minute of day of the bar-open
        self.date = date                # ET date ordinal
        self.td = td                    # trading date ordinal (18:00 ET roll)
        self.day = day                  # DayInfo or None (not a session date)
        self.is_rth = is_rth            # correct flag [09:30, 16:00) and a valid session
        self.is_leg = is_leg            # legacy flag (09:30, 16:00]
        self.is_first_rth = is_first_rth
        self.is_last_rth = is_last_rth
        self.is_first_leg = is_first_leg
        self.is_last_leg = is_last_leg
        self.cal = cal                  # the SessionCalendar (schedule only)


@dataclass(frozen=True)
class Plan:
    """How a candidate trade is carried out and exited. Everything is decided at the decision bar except fills.

    ``entry``: ``"next_open"`` (settled rule: market order filled at the open of the next bar) or ``"moc"``
    (research convention: filled at the decision bar's own close). ``guard_lo``/``guard_hi`` are EXCLUSIVE bounds
    on the fill price: a next-open entry whose open is not strictly inside is cancelled.
    ``timer_minute``: exit at the open of the first bar of the entry date with ET minute >= this, capped at that
    date's last RTH bar. ``exit_date`` + ``exit_basis``: exit at the close (MOC) of the last RTH bar of that date
    (``"leg"`` = legacy last bar, ``"rth"`` = correct last bar). ``flat_at_close``: exit at the close of the entry
    date's last correct-flag RTH bar if still open. ``managed``: the plugin emits :class:`ExitSignal`s for it.
    """

    entry: str = "next_open"
    guard_lo: Optional[float] = None
    guard_hi: Optional[float] = None
    stop: Optional[float] = None
    target: Optional[float] = None
    timer_minute: Optional[int] = None
    exit_date: Optional[int] = None
    exit_basis: str = "rth"
    flat_at_close: bool = False
    managed: bool = False
    hold_note: str = ""
    # --- 5.2 extensions (all optional; the defaults reproduce the 5.1 behaviour exactly) ---------------------
    #: entry may also be ``"session_open"``: fill at the open of the first bar of the next valid RTH session
    #: (market-on-open; the research entered the daily oscillator legs this way). ``exit_basis`` may also be
    #: ``"leg_first"``: exit at the CLOSE of the first legacy bar of ``exit_date``.
    risk_lo: Optional[float] = None        # cancel unless risk_lo <= |fill - stop| <= risk_hi (the research's risk filter)
    risk_hi: Optional[float] = None
    stop_dist: Optional[float] = None      # stop expressed as a distance from the FILL price (long: fill - dist)


@dataclass(frozen=True)
class ExitSignal:
    """A plugin's order to close the virtual trade it opened as candidate ``local_id`` (market, next bar open)."""

    local_id: int
    reason: str = "signal"
    when: str = "next_open"                # "next_open" or "session_open" (first bar of the next valid RTH session)
