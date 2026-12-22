"""T5: IBKR profile format; a placeholder must never be usable while live."""
from __future__ import annotations

import copy
import tomllib
from pathlib import Path

import pytest

from tradingharness.break_even import cost_bp
from tradingharness.config import parse_swing_config
from tradingharness.fees import FeeProfileError, PlaceholderInLiveError, PROFILE_DIR, load_fee_profile, require_verified_for_live

ROOT = Path(__file__).resolve().parents[1]
PROFILE = PROFILE_DIR / "example_fee_profile.toml"
EXAMPLE = tomllib.loads((ROOT / "config" / "swing" / "example_paper.toml").read_text(encoding="utf-8"))


def _cfg(tmp_path, label="paper", mode="shadow"):
    d = copy.deepcopy(EXAMPLE)
    d["bot"].update(account_label=label, mode=mode)
    if label == "live":
        g = tmp_path / "gate"
        g.write_text("user", encoding="utf-8")
        d["bot"].update(allow_live=True, live_confirm_account_id=d["bot"]["account_id"], live_gate_file=str(g))
    return parse_swing_config(d)


def test_profile_loads_and_every_value_is_labelled_unverified():
    p = load_fee_profile(PROFILE)
    assert p.broker == "EXAMPLE_ONLY" and len(p.values) >= 9
    assert p.placeholders() == sorted(p.values)           # nothing is claimed as verified
    assert "UNVERIFIED" in PROFILE.read_text(encoding="utf-8").split("[meta]")[0]
    assert load_fee_profile("example_fee_profile").path == p.path    # name lookup in config/fee_profiles


def test_round_turn_and_margin_accessors_and_break_even_hook():
    p = load_fee_profile(PROFILE)
    assert p.round_turn_cost_usd("micro") == pytest.approx(2 * (0.20 + 0.30 + 0.10))
    assert p.round_turn_cost_usd("micro", 3) == pytest.approx(3 * p.round_turn_cost_usd("micro"))
    assert p.margin_usd("MES") > p.margin_usd("MES", "maintenance") > 0
    bp = cost_bp(p.round_turn_cost_usd("micro"), price=5000.0, point_value=5.0)
    assert 0 < bp < 5


def test_placeholder_fails_while_live(tmp_path):
    p = load_fee_profile(PROFILE)
    require_verified_for_live(p, _cfg(tmp_path))                                   # paper/shadow: allowed
    with pytest.raises(PlaceholderInLiveError, match="UNVERIFIED"):
        require_verified_for_live(p, _cfg(tmp_path, "live", "live"))               # real money
    with pytest.raises(PlaceholderInLiveError):
        require_verified_for_live(p, _cfg(tmp_path, "paper", "live"))              # orders enabled: stricter, by design (G2 precedes G3)


def _verified_text(drop_one=False):
    t = PROFILE.read_text(encoding="utf-8")
    t = t.replace('status = "UNVERIFIED_PLACEHOLDER"', 'status = "VERIFIED"\nverified_on = "2027-01-05"\nverified_by = "user"')
    if drop_one:
        t = t.replace('status = "VERIFIED"\nverified_on = "2027-01-05"\nverified_by = "user"', 'status = "UNVERIFIED_PLACEHOLDER"', 1)
    return t


def test_fully_verified_profile_passes_live_but_one_placeholder_still_blocks(tmp_path):
    for drop, ok in ((False, True), (True, False)):
        f = tmp_path / f"p{int(drop)}.toml"
        f.write_text(_verified_text(drop), encoding="utf-8")
        p = load_fee_profile(f)
        if ok:
            require_verified_for_live(p, _cfg(tmp_path, "live", "live"))
        else:
            with pytest.raises(PlaceholderInLiveError):
                require_verified_for_live(p, _cfg(tmp_path, "live", "live"))


def test_format_errors(tmp_path):
    f = tmp_path / "bad.toml"
    t = PROFILE.read_text(encoding="utf-8")
    f.write_text(t.replace('status = "UNVERIFIED_PLACEHOLDER"', 'status = "VERIFIED"', 1), encoding="utf-8")
    with pytest.raises(FeeProfileError, match="verified_on"):
        load_fee_profile(f)                                                         # VERIFIED needs date and name
    f.write_text(t.replace("value = 0.20", "value = -1", 1), encoding="utf-8")
    with pytest.raises(FeeProfileError):
        load_fee_profile(f)
    f.write_text(t.replace('note = "EXAMPLE_ONLY: invented', 'extra = 1\nnote = "EXAMPLE_ONLY: invented', 1), encoding="utf-8")
    with pytest.raises(FeeProfileError, match="unknown key"):
        load_fee_profile(f)
