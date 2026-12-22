"""Intent ledger and reconciler (plan 3.4, task T12).

``IntentLedger`` is the bot's own durable record of what it INTENDS to hold (one atomic JSON file per bot). ``reconcile`` compares it with the
broker's own view (``server_positions`` / ``server_open_orders``, the source of truth) and either explains the difference, repairs it by policy, or
reports a HALT. It runs at start-up (before any order), after every disconnect, once per day after the close and before any roll.

An Intent carries both ``target_qty`` (what the bot wants) and ``held_qty`` (what fills have confirmed). The ledger is written BEFORE an order is
sent (write-ahead), so a crash at any step of an entry leaves a state the reconciler can explain: a broker quantity that lies between ``held_qty``
and ``target_qty`` is a fill the bot did not get to record (``in_flight_fill``) and is synced automatically; anything else is a mismatch and goes
through the policy.

Mismatch kinds: ``extra_position``, ``missing_position``, ``qty_mismatch``, ``wrong_side``, ``contract_mismatch``, ``orphan_stop``,
``orphan_order``, ``missing_stop``, ``stop_qty_mismatch`` (+ info kinds ``in_flight_fill``, ``dead_intent``). Every finding produces one audit row
and one notification. Stop kinds are reported only: restoring a stop is the StopManager's job (``tradingharness/swing/stops.py``).
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Optional

from tradingharness.live.control import read_json, write_json_atomic
from tradingharness.orders import WORKING_STATES, BrokerDisconnected, Fill, OrderType

__all__ = ["Intent", "IntentLedger", "ReconcilePolicy", "Finding", "ReconcileReport", "reconcile", "working_stops", "PROTECTIVE_TAG", "HALT", "FLATTEN",
           "ADOPT_IF_TAGGED", "DROP_INTENT", "SYNC_TO_BROKER", "CANCEL", "REPORT"]

PROTECTIVE_TAG = "protective_stop"
HALT, FLATTEN, ADOPT_IF_TAGGED, DROP_INTENT, SYNC_TO_BROKER, CANCEL, REPORT = ("HALT", "FLATTEN", "ADOPT_IF_TAGGED", "DROP_INTENT", "SYNC_TO_BROKER",
                                                                                "CANCEL", "REPORT")
_MAX_APPLIED = 2000


def _sgn(x: int) -> int:
    return (x > 0) - (x < 0)


@dataclass(frozen=True)
class Intent:
    symbol: str
    target_qty: int                           # signed: what the bot wants to hold
    stop: Optional[float]
    opened_day: _dt.date
    strategy: str
    contract: str = ""                        # broker contract id; blank = not checked
    held_qty: int = 0                         # signed: what fills have confirmed
    expiry: Optional[_dt.date] = None
    root: str = ""                            # "MES" for symbol "MESH4"; blank = the symbol itself

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValueError("Intent needs a symbol")
        for nm in ("target_qty", "held_qty"):
            v = getattr(self, nm)
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError(f"{nm} must be an int")

    @property
    def root_symbol(self) -> str:
        return self.root or self.symbol

    def to_json(self) -> dict:
        d = asdict(self)
        d["opened_day"] = self.opened_day.isoformat()
        d["expiry"] = None if self.expiry is None else self.expiry.isoformat()
        return d

    @staticmethod
    def from_json(d: dict) -> "Intent":
        return Intent(d["symbol"], int(d["target_qty"]), d["stop"], _dt.date.fromisoformat(d["opened_day"]), d["strategy"], d.get("contract", ""),
                      int(d.get("held_qty", 0)), None if d.get("expiry") is None else _dt.date.fromisoformat(d["expiry"]), d.get("root", ""))


def _fill_key(f: Fill) -> str:
    return f"{f.order_id}|{f.ts_ns}|{f.price!r}|{f.qty}|{f.side}|{f.symbol}"


class IntentLedger:
    """Atomic JSON, one file per bot. Every mutation is written before the call returns; a new object on the same path sees the same state."""

    VERSION = 1

    def __init__(self, path) -> None:
        self.path = Path(path)
        self._intents: dict = {}
        self._applied: list = []
        self._meta: dict = {}
        if self.path.exists():
            d = read_json(self.path)
            if d is None or d.get("version") != self.VERSION:
                raise ValueError(f"{self.path}: unreadable or unsupported intent ledger (refusing to guess)")
            self._intents = {k: Intent.from_json(v) for k, v in d.get("intents", {}).items()}
            self._applied = list(d.get("applied", []))
            self._meta = dict(d.get("meta", {}))

    def _save(self) -> None:
        write_json_atomic(self.path, {"version": self.VERSION, "intents": {k: v.to_json() for k, v in sorted(self._intents.items())},
                                      "applied": self._applied[-_MAX_APPLIED:], "meta": self._meta})

    def get(self) -> dict:
        return dict(self._intents)

    def intent(self, symbol: str) -> Optional[Intent]:
        return self._intents.get(symbol)

    def set(self, symbol: str, intent: Intent) -> None:
        if intent.symbol != symbol:
            raise ValueError("intent.symbol must equal the ledger key")
        self._intents[symbol] = intent
        self._save()

    def remove(self, symbol: str) -> bool:
        if symbol in self._intents:
            del self._intents[symbol]
            self._save()
            return True
        return False

    def apply_fill(self, fill: Fill) -> bool:
        """Book a fill into ``held_qty``. Idempotent (a duplicated event changes nothing). Returns True if it was applied. A fill for a symbol without
        an intent is ignored here (the reconciler reports the resulting extra position)."""
        key = _fill_key(fill)
        if key in self._applied:
            return False
        it = self._intents.get(fill.symbol)
        self._applied.append(key)
        if it is None:
            self._save()
            return False
        held = it.held_qty + fill.side * fill.qty
        if held == 0 and it.target_qty == 0:
            del self._intents[fill.symbol]                      # a closed position leaves no intent behind
        else:
            self._intents[fill.symbol] = replace(it, held_qty=held)
        self._save()
        return True

    def get_meta(self, key: str, default=None):
        return self._meta.get(key, default)

    def meta_keys(self, prefix: str = "") -> list:
        return sorted(k for k in self._meta if k.startswith(prefix))

    def set_meta(self, key: str, value) -> None:
        json.dumps(value)
        self._meta[key] = value
        self._save()


@dataclass(frozen=True)
class ReconcilePolicy:
    on_extra_position: str = HALT            # HALT | FLATTEN | ADOPT_IF_TAGGED
    on_missing_position: str = HALT          # HALT | DROP_INTENT
    on_qty_mismatch: str = HALT              # HALT | SYNC_TO_BROKER
    on_wrong_side: str = HALT                # HALT | FLATTEN
    on_contract_mismatch: str = HALT         # HALT | SYNC_TO_BROKER
    on_orphan_stop: str = CANCEL             # CANCEL | HALT | REPORT
    on_orphan_order: str = CANCEL            # CANCEL | HALT | REPORT
    tag_prefixes: tuple = ("pstop-", "roll-", "swing-")    # client-id prefixes that identify this bot's own orders

    def __post_init__(self) -> None:
        allowed = {"on_extra_position": (HALT, FLATTEN, ADOPT_IF_TAGGED), "on_missing_position": (HALT, DROP_INTENT),
                   "on_qty_mismatch": (HALT, SYNC_TO_BROKER), "on_wrong_side": (HALT, FLATTEN), "on_contract_mismatch": (HALT, SYNC_TO_BROKER),
                   "on_orphan_stop": (CANCEL, HALT, REPORT), "on_orphan_order": (CANCEL, HALT, REPORT)}
        for k, ok in allowed.items():
            if getattr(self, k) not in ok:
                raise ValueError(f"{k} must be one of {ok}")


@dataclass(frozen=True)
class Finding:
    kind: str
    symbol: str
    detail: str
    action: str                               # what was done: halt | flatten | adopt | drop_intent | sync | cancel | report | none
    severity: str                             # "halt" | "repair" | "info"


@dataclass
class ReconcileReport:
    findings: list = field(default_factory=list)
    halt: bool = False
    blocked: bool = False                     # the broker could not be read: nothing may be traded on this reconcile
    reason: str = ""

    @property
    def ok(self) -> bool:
        return not self.halt and not self.blocked

    @property
    def clean(self) -> bool:
        return self.ok and not self.findings

    def kinds(self) -> list:
        return [f.kind for f in self.findings]


def working_stops(orders, symbol: str, pos_qty: Optional[int] = None) -> list:
    """Working reduce-only stop orders on ``symbol`` (on the side that closes ``pos_qty`` when given)."""
    out = []
    for o in orders:
        if o.symbol != symbol or o.status not in WORKING_STATES:
            continue
        if o.req.type is not OrderType.STOP or not o.req.reduce_only:
            continue
        if pos_qty is not None and pos_qty != 0 and o.side != -_sgn(pos_qty):
            continue
        out.append(o)
    return out


def _is_ours(o, policy: ReconcilePolicy) -> bool:
    return o.req.tag == PROTECTIVE_TAG or any(o.client_id.startswith(p) for p in policy.tag_prefixes)


def reconcile(ledger: IntentLedger, broker, policy: Optional[ReconcilePolicy] = None, audit=None, notify: Optional[Callable] = None,
              today: Optional[_dt.date] = None) -> ReconcileReport:
    """Compare ledger and broker, repair what the policy allows, report the rest. Never raises on a disconnect: it returns ``blocked``.

    ``audit`` is anything with ``write(kind, **fields)`` (``tradingharness.live.audit.AuditLog``); ``notify(finding)`` is called once per finding."""
    policy = policy or ReconcilePolicy()
    rep = ReconcileReport()
    try:
        pos = broker.server_positions()
        orders = list(broker.server_open_orders())
    except BrokerDisconnected as e:
        rep.blocked, rep.reason = True, f"broker unreachable: {e}"
        if audit is not None:
            audit.write("reconcile", status="blocked", reason=rep.reason)
        return rep

    def add(kind, symbol, detail, action, severity):
        f = Finding(kind, symbol, detail, action, severity)
        rep.findings.append(f)
        if severity == "halt":
            rep.halt = True
        if audit is not None:
            audit.write("reconcile", status="finding", finding=kind, symbol=symbol, detail=detail, action=action, severity=severity)
        if notify is not None:
            notify(f)

    intents = ledger.get()
    for sym in sorted(set(intents) | set(pos)):
        it, bp = intents.get(sym), pos.get(sym)
        b = 0 if bp is None else bp.qty
        if it is None:                                                        # ------- no intent
            if b == 0:
                continue
            mine = [o for o in orders if o.symbol == sym and _is_ours(o, policy)]
            act = policy.on_extra_position
            if act == ADOPT_IF_TAGGED and mine:
                st = working_stops(orders, sym, b)
                ledger.set(sym, Intent(sym, b, st[0].stop_price if st else None, today or _dt.date.min, "adopted",
                                       bp.contract_id, b, bp.expiry))
                add("extra_position", sym, f"broker holds {b}, no intent; tagged orders found", "adopt", "repair")
            elif act == FLATTEN:
                broker.flatten(sym)
                add("extra_position", sym, f"broker holds {b}, no intent", "flatten", "repair")
            else:
                add("extra_position", sym, f"broker holds {b}, no intent" + ("; not tagged, cannot adopt" if act == ADOPT_IF_TAGGED else ""), "halt", "halt")
            continue
        h, t = it.held_qty, it.target_qty                                      # ------- intent exists
        if h == 0 and t == 0 and b == 0:
            ledger.remove(sym)
            add("dead_intent", sym, "closed intent removed", "drop_intent", "info")
            continue
        lo, hi = min(h, t), max(h, t)
        if b == h:
            pass
        elif lo <= b <= hi:
            ledger.set(sym, replace(it, held_qty=b))
            it = ledger.intent(sym)
            add("in_flight_fill", sym, f"broker {b}, ledger held {h}, target {t}: fill not yet booked", "sync", "repair")
        elif b == 0:
            if policy.on_missing_position == DROP_INTENT:
                ledger.remove(sym)
                add("missing_position", sym, f"intent held {h} target {t}, broker flat", "drop_intent", "repair")
            else:
                add("missing_position", sym, f"intent held {h} target {t}, broker flat", "halt", "halt")
        elif (h != 0 and _sgn(b) != _sgn(h)) or (h == 0 and t != 0 and _sgn(b) != _sgn(t)):
            if policy.on_wrong_side == FLATTEN:
                broker.flatten(sym)
                add("wrong_side", sym, f"broker {b} against intent held {h} target {t}", "flatten", "repair")
            else:
                add("wrong_side", sym, f"broker {b} against intent held {h} target {t}", "halt", "halt")
        else:
            if policy.on_qty_mismatch == SYNC_TO_BROKER:
                ledger.set(sym, replace(it, held_qty=b, target_qty=b if abs(b) < abs(t) or _sgn(b) != _sgn(t) else t))
                add("qty_mismatch", sym, f"broker {b}, ledger held {h} target {t}", "sync", "repair")
            else:
                add("qty_mismatch", sym, f"broker {b}, ledger held {h} target {t}", "halt", "halt")
        it = ledger.intent(sym)
        if it is not None and bp is not None and it.contract and bp.contract_id and it.contract != bp.contract_id:
            if policy.on_contract_mismatch == SYNC_TO_BROKER:
                ledger.set(sym, replace(it, contract=bp.contract_id))
                add("contract_mismatch", sym, f"intent {it.contract} vs broker {bp.contract_id}", "sync", "repair")
            else:
                add("contract_mismatch", sym, f"intent {it.contract} vs broker {bp.contract_id}", "halt", "halt")

    intents = ledger.get()
    for sym in sorted({o.symbol for o in orders} | set(pos)):                  # ------- stops and orders
        b = 0 if sym not in pos else pos[sym].qty
        stops = working_stops(orders, sym, b if b else None)
        if b != 0:
            if not stops:
                add("missing_stop", sym, f"position {b} has no working stop", REPORT.lower(), "info")
            elif len(stops) > 1 or sum(o.qty - o.filled_qty for o in stops) != abs(b):
                add("stop_qty_mismatch", sym, f"stops {[o.qty for o in stops]} vs position {b}", REPORT.lower(), "info")
        else:
            for o in stops:
                if policy.on_orphan_stop == CANCEL:
                    broker.cancel(o.client_id)
                add("orphan_stop", sym, f"stop {o.client_id} with no position", policy.on_orphan_stop.lower(), "halt" if policy.on_orphan_stop == HALT else "repair" if policy.on_orphan_stop == CANCEL else "info")
        if sym not in intents:
            for o in orders:
                if o.symbol == sym and o.status in WORKING_STATES and o not in stops and not (o.req.reduce_only and o.req.type is OrderType.STOP):
                    if policy.on_orphan_order == CANCEL:
                        broker.cancel(o.client_id)
                    add("orphan_order", sym, f"working order {o.client_id} with no intent", policy.on_orphan_order.lower(),
                        "halt" if policy.on_orphan_order == HALT else "repair" if policy.on_orphan_order == CANCEL else "info")
    if audit is not None:
        audit.write("reconcile", status="done", ok=rep.ok, n_findings=len(rep.findings))
    return rep
