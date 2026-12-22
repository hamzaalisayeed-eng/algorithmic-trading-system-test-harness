"""Trade journal of the swing bot (plan 3.11): one row per trade with the signal snapshot at decision time, intended vs actual entry price
(slippage), stop history, exit reason, costs, R multiple and the backtest's predicted fill for the same bar (model-vs-reality gap from day one).

Average-price accounting identical to the broker sims (``OrderSimBroker._book``): an opposite fill closes at the running average entry price; a fill
larger than the open position closes it and opens the remainder as a NEW trade. Costs are per side per contract (``fee_per_side_usd``; the fake
broker applies none, so a journal fee > 0 is the journal's own estimate, never a broker figure; any real figure is UNVERIFIED until the broker
profile is VERIFIED, see ``tradingharness.fees``).

Persistence: closed trades are appended to ``trades.jsonl`` (fsynced); the open trades, pending intents and the per-fill realized log are replaced
atomically in ``journal_state.json`` after every change, so a restart resumes exactly. Time is passed in (injected clock), nothing here reads a
machine clock. No broker library.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from tradingharness.live.control import read_json, write_json_atomic
from tradingharness.orders import Fill
from tradingharness.secrets import redact_obj

__all__ = ["TradeJournal", "EXIT_REASONS", "exit_reason_of_fill"]

EXIT_REASONS = ("stop", "gap_stop", "signal", "roll", "guard", "manual")
_STOP_FILL_REASONS = {"stop": "stop", "gap_stop": "gap_stop", "trailing_stop": "stop"}
STATE_VERSION = 1


def exit_reason_of_fill(fill_reason: str, expected: Optional[str]) -> str:
    """A stop fill is a stop (or gap_stop) whatever the pipeline expected; any other exit takes the reason the pipeline announced, else manual."""
    if fill_reason in _STOP_FILL_REASONS:
        return _STOP_FILL_REASONS[fill_reason]
    return expected if expected in EXIT_REASONS else "manual"


def _r(x: Optional[float], nd: int = 10) -> Optional[float]:
    return None if x is None else round(float(x), nd)


class TradeJournal:
    def __init__(self, directory, multiplier_of: Callable[[str], float], fee_per_side_usd: float = 0.0, *, audit=None) -> None:
        if not fee_per_side_usd >= 0:
            raise ValueError("fee_per_side_usd must be >= 0")
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.multiplier_of = multiplier_of
        self.fee = float(fee_per_side_usd)
        self.audit = audit
        self.trades_path = self.dir / "trades.jsonl"
        self.state_path = self.dir / "journal_state.json"
        self.intents: dict = {}              # symbol -> pending intent (before the entry fill)
        self.open: dict = {}                 # symbol -> open trade dict
        self.expected_exit: dict = {}        # symbol -> reason announced by the pipeline
        self.realized_log: list = []         # [ts_ns, symbol, gross_usd, fee_usd] per fill (the equity ledger is rebuilt from this)
        self.closed: list = []
        self._n = 0
        self._load()

    # ------------------------------------------------------------------ persistence
    def _load(self) -> None:
        d = read_json(self.state_path)
        if d is not None:
            if d.get("version") != STATE_VERSION:
                raise ValueError(f"{self.state_path}: unsupported journal state version {d.get('version')!r}")
            self.intents, self.open, self.expected_exit = d["intents"], d["open"], d["expected_exit"]
            self.realized_log, self._n = d["realized_log"], int(d["n"])
        if self.trades_path.exists():
            self.closed = [json.loads(line) for line in self.trades_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _save(self) -> None:
        write_json_atomic(self.state_path, {"version": STATE_VERSION, "intents": self.intents, "open": self.open, "expected_exit": self.expected_exit,
                                            "realized_log": self.realized_log, "n": self._n})

    def _append_closed(self, row: dict) -> None:
        with self.trades_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(redact_obj(row), sort_keys=True) + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        self.closed.append(row)

    def _audit(self, kind: str, **f) -> None:
        if self.audit is not None:
            self.audit.write(kind, **f)

    # ------------------------------------------------------------------ the pipeline's announcements (before fills)
    def intend(self, symbol: str, *, strategy: str, side: int, qty: int, intended_entry: float, stop: Optional[float], signal_day: str,
               snapshot: dict, now_ns: int, predicted_entry: Optional[float] = None) -> None:
        """Record WHY a trade is about to be opened: the strategy, the decision-time inputs and values, the intended entry price, the stop and the
        backtest's predicted entry fill."""
        self.intents[symbol] = {"strategy": strategy, "side": int(side), "qty": int(qty), "intended_entry": float(intended_entry),
                                "stop": None if stop is None else float(stop), "stop0": None if stop is None else float(stop), "signal_day": str(signal_day), "snapshot": redact_obj(dict(snapshot)),
                                "decided_ns": int(now_ns), "predicted_entry": predicted_entry}
        self._audit("journal_open", symbol=symbol, phase="intent", strategy=strategy, side=side, qty=qty, intended_entry=intended_entry, stop=stop)
        self._save()

    def set_stop(self, symbol: str, stop: float, reason: str, now_ns: int) -> None:
        t = self.open.get(symbol)
        entry = [int(now_ns), float(stop), str(reason)]
        if t is not None:
            t["stop_history"].append(entry)
        elif symbol in self.intents:
            self.intents[symbol].setdefault("stop_history", []).append(entry)
            self.intents[symbol]["stop"] = float(stop)
        else:
            return
        self._save()

    def expect_exit(self, symbol: str, reason: str) -> None:
        if reason not in EXIT_REASONS:
            raise ValueError(f"exit reason must be one of {EXIT_REASONS}")
        self.expected_exit[symbol] = reason
        self._save()

    def set_predicted_exit(self, symbol: str, price: float) -> None:
        if symbol in self.open:
            self.open[symbol]["predicted_exit"] = float(price)
            self._save()

    # ------------------------------------------------------------------ fills
    def on_fill(self, fill: Fill) -> None:
        """Apply one broker fill. Call it exactly once per fill (the caller de-duplicates by event)."""
        sym, remaining, px, ts = fill.symbol, int(fill.qty), float(fill.price), int(fill.ts_ns)
        mult = float(self.multiplier_of(sym))
        t = self.open.get(sym)
        if t is not None and (t["side"] != fill.side):
            close_q = min(t["qty"], remaining)
            fee = self.fee * close_q
            gross = t["side"] * close_q * mult * (px - t["avg_entry"])
            t["gross_usd"] += gross
            t["costs_usd"] += fee
            t["exit_qty"] += close_q
            t["exit_value"] += px * close_q
            t["qty"] -= close_q
            t["last_exit_reason_fill"] = str(fill.reason)
            self.realized_log.append([ts, sym, gross, fee])
            remaining -= close_q
            if t["qty"] == 0:
                self._close(sym, t, ts, px, str(fill.reason))
                t = None
        if remaining > 0:
            fee = self.fee * remaining
            if t is None:
                t = self._new_trade(sym, fill, ts)                    # qty 0, avg_entry = this fill's price
            else:
                t["avg_entry"] = (t["avg_entry"] * t["qty"] + px * remaining) / (t["qty"] + remaining)
            t["entry_value"] += px * remaining
            t["entry_qty"] += remaining
            t["qty"] += remaining
            t["costs_usd"] += fee
            self.realized_log.append([ts, sym, 0.0, fee])
            self.open[sym] = t
        self._save()

    def _new_trade(self, sym: str, fill: Fill, ts: int) -> dict:
        self._n += 1
        it = self.intents.pop(sym, None) or {}
        stop0 = it.get("stop0")
        hist = ([[int(it.get("decided_ns") or ts), float(stop0), "initial"]] if stop0 is not None else []) + [list(x) for x in it.get("stop_history", [])]
        return {"trade_id": f"T{self._n:05d}", "symbol": sym, "side": int(fill.side), "qty": 0, "avg_entry": float(fill.price),
                "entry_ts_ns": ts, "entry_qty": 0, "entry_value": 0.0, "exit_qty": 0, "exit_value": 0.0, "gross_usd": 0.0, "costs_usd": 0.0,
                "strategy": it.get("strategy", "unknown"), "signal_day": it.get("signal_day", ""), "snapshot": it.get("snapshot", {}),
                "intended_entry": it.get("intended_entry"), "decided_ns": it.get("decided_ns"), "predicted_entry": it.get("predicted_entry"),
                "predicted_exit": None, "initial_stop": it.get("stop"), "stop_history": hist}

    def _close(self, sym: str, t: dict, ts: int, last_px: float, fill_reason: str) -> None:
        mult = float(self.multiplier_of(sym))
        side, n_in = t["side"], t["entry_qty"]
        avg_exit = t["exit_value"] / t["exit_qty"]
        net = t["gross_usd"] - t["costs_usd"]
        ie = t.get("intended_entry")
        slip_pts = None if ie is None else side * (t["avg_entry"] - ie)            # adverse slippage > 0
        stop0 = t.get("initial_stop")
        risk = None if stop0 is None else abs(t["avg_entry"] - stop0) * n_in * mult
        reason = exit_reason_of_fill(fill_reason, self.expected_exit.pop(sym, None))
        pe, px_ = t.get("predicted_entry"), t.get("predicted_exit")
        row = {"trade_id": t["trade_id"], "symbol": sym, "strategy": t["strategy"], "side": side, "qty": n_in, "signal_day": t["signal_day"],
               "snapshot": t["snapshot"], "decided_ns": t["decided_ns"], "intended_entry": ie, "actual_entry": _r(t["avg_entry"]),
               "entry_slippage_pts": _r(slip_pts), "entry_slippage_usd": _r(None if slip_pts is None else slip_pts * n_in * mult),
               "entry_ts_ns": t["entry_ts_ns"], "exit_ts_ns": ts, "exit_price": _r(avg_exit), "exit_reason": reason, "stop_history": t["stop_history"],
               "initial_stop": stop0, "gross_usd": _r(t["gross_usd"]), "costs_usd": _r(t["costs_usd"]), "net_usd": _r(net), "risk_usd": _r(risk),
               "r_multiple": _r(None if not risk else net / risk), "predicted_entry": pe, "predicted_exit": px_,
               "model_gap_entry_pts": _r(None if pe is None else side * (t["avg_entry"] - pe)),
               "model_gap_exit_pts": _r(None if px_ is None else side * (px_ - avg_exit))}
        self.open.pop(sym, None)
        self._append_closed(row)
        self._audit("journal_close", symbol=sym, trade_id=t["trade_id"], exit_reason=reason, net_usd=row["net_usd"], r_multiple=row["r_multiple"])

    # ------------------------------------------------------------------ views for the equity ledger
    def realized_net_upto(self, ts_ns: int) -> float:
        return sum(g - f for ts, _s, g, f in self.realized_log if ts <= ts_ns)

    def fees_upto(self, ts_ns: int) -> float:
        return sum(f for ts, _s, _g, f in self.realized_log if ts <= ts_ns)

    def open_pnl(self, closes: dict) -> float:
        out = 0.0
        for sym, t in self.open.items():
            px = closes.get(sym, t["avg_entry"])
            out += t["side"] * t["qty"] * float(self.multiplier_of(sym)) * (px - t["avg_entry"])
        return out

    def open_positions(self) -> dict:
        return {s: t["side"] * t["qty"] for s, t in sorted(self.open.items())}
