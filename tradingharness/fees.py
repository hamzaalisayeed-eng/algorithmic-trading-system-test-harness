"""IBKR fee / margin profile loader (T5) and the placeholder guard.

A profile is a toml file where every number is a table ``{value, status, note}``. ``status`` is ``VERIFIED`` or anything else (a placeholder).
``VERIFIED`` additionally requires ``verified_on`` and ``verified_by``. ``require_verified_for_live`` raises while ANY value is a placeholder and
the configuration is live (label ``live`` or mode ``live``): the user must enter verified numbers before any real order path can start.
No network, no broker library.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

__all__ = ["FeeProfileError", "PlaceholderInLiveError", "FeeProfile", "load_fee_profile", "require_verified_for_live", "PROFILE_DIR"]

PROFILE_DIR = Path(__file__).resolve().parents[1] / "config" / "fee_profiles"
_NUMERIC_SECTIONS = ("commission_per_side_usd", "exchange_fee_per_side_usd", "nfa_per_side_usd")


class FeeProfileError(ValueError):
    pass


class PlaceholderInLiveError(RuntimeError):
    """A live configuration tried to use a fee/margin profile that still contains unverified placeholder values."""


def _leaves(prefix: str, d: dict):
    if "value" in d and "status" in d:
        yield prefix, d
        return
    for k, v in d.items():
        if isinstance(v, dict):
            yield from _leaves(f"{prefix}.{k}" if prefix else k, v)


@dataclass(frozen=True)
class FeeProfile:
    path: str
    broker: str
    values: dict          # dotted path -> {value, status, note, ...}

    def value(self, path: str) -> float:
        try:
            return float(self.values[path]["value"])
        except KeyError:
            raise FeeProfileError(f"{self.path}: no value {path!r}") from None

    def placeholders(self) -> list:
        return sorted(p for p, v in self.values.items() if v["status"] != "VERIFIED")

    @property
    def fully_verified(self) -> bool:
        return not self.placeholders()

    def round_turn_cost_usd(self, kind: str = "micro", contracts: int = 1) -> float:
        """Round-turn trading cost of ``contracts`` contracts: 2 x (commission + exchange + NFA) per side. Uses the values as they are
        (placeholders included); callers that need verified numbers must call ``require_verified_for_live`` first."""
        side = sum(self.value(f"{s}.{kind}") for s in _NUMERIC_SECTIONS)
        return 2.0 * side * int(contracts)

    def margin_usd(self, symbol: str, kind: str = "initial") -> float:
        if kind not in ("initial", "maintenance"):
            raise FeeProfileError("kind must be 'initial' or 'maintenance'")
        return self.value(f"margin_overnight_usd.{symbol}.{kind}")


def load_fee_profile(path) -> FeeProfile:
    p = Path(path)
    if not p.is_absolute() and not p.exists():
        p = PROFILE_DIR / (p.name if p.suffix else f"{p.name}.toml")
    try:
        d = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise FeeProfileError(f"{p}: {e}") from None
    meta = d.get("meta", {})
    leaves = dict(_leaves("", {k: v for k, v in d.items() if k != "meta"}))
    if not leaves:
        raise FeeProfileError(f"{p}: no value tables found")
    for path_, v in leaves.items():
        x = v["value"]
        if isinstance(x, bool) or not isinstance(x, (int, float)) or x < 0:
            raise FeeProfileError(f"{p}: {path_} value must be a non-negative number, got {x!r}")
        if v["status"] == "VERIFIED" and not (v.get("verified_on") and v.get("verified_by")):
            raise FeeProfileError(f"{p}: {path_} is marked VERIFIED without verified_on and verified_by")
        extra = set(v) - {"value", "status", "note", "verified_on", "verified_by"}
        if extra:
            raise FeeProfileError(f"{p}: {path_} has unknown key(s) {sorted(extra)}")
    for s in _NUMERIC_SECTIONS:
        if f"{s}.micro" not in leaves:
            raise FeeProfileError(f"{p}: missing {s}.micro")
    return FeeProfile(str(p), str(meta.get("broker", "")), leaves)


def require_verified_for_live(profile: FeeProfile, cfg) -> None:
    """Raise ``PlaceholderInLiveError`` if ``cfg`` (a ``SwingBotConfig``) is live and ``profile`` has any unverified value."""
    live = bool(getattr(cfg, "is_live", False)) or getattr(cfg, "mode", "") == "live"
    if live and not profile.fully_verified:
        ph = profile.placeholders()
        raise PlaceholderInLiveError(f"{profile.path}: {len(ph)} UNVERIFIED value(s) cannot be used while live (label={cfg.account_label}, mode={cfg.mode}); "
                                     f"first: {ph[:3]}. Enter verified figures from the broker and set status = VERIFIED with verified_on/verified_by.")
