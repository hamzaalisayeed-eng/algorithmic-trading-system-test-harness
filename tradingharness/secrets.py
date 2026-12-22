"""Secret handling of the swing stack: a registry of secret strings plus patterns, applied to every log line, audit row, notifier message and
exception text that could carry one. No I/O, no broker library. (Independent of the prop-firm redactor on purpose: nothing in ``tradingharness/swing``
may depend on prop-firm-only modules.)

Patterns that are ID FORMATS (IBKR account ids) are UNVERIFIED guesses; the registry (``register_secret``) is the reliable mechanism: the
IBKR adapter registers its configured account id on construction."""

from __future__ import annotations

import re
from typing import Any

__all__ = ["MASKED", "register_secret", "clear_registry", "redact_text", "redact_obj", "mask_id"]

MASKED = "***"
_REGISTERED: set = set()
_PATTERNS = (
    (re.compile(r"https?://(?:[\w-]+\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w\-]+"), "https://discord.com/api/webhooks/***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1***"),
    (re.compile(r"(?i)(access_token=)[^&\s\"']+"), r"\1***"),
    (re.compile(r"(?i)(\"?(?:apiKey|api_key|token|secret|password|passwd)\"?\s*[:=]\s*\"?)[^\",\s}&]{3,}"), r"\1***"),
    (re.compile(r"\b(?:DU|DF|DI)\d{5,9}\b"), MASKED),            # UNVERIFIED guess at IBKR paper-account id shape
)


def register_secret(value) -> None:
    v = str(value or "").strip()
    if len(v) >= 4:
        _REGISTERED.add(v)


def clear_registry() -> None:                       # tests only
    _REGISTERED.clear()


def redact_text(text) -> str:
    s = str(text)
    for v in sorted(_REGISTERED, key=len, reverse=True):
        s = s.replace(v, MASKED)
    for pat, rep in _PATTERNS:
        s = pat.sub(rep, s)
    return s


def redact_obj(x: Any) -> Any:
    """Recursively redact the strings of a JSON-like structure (dict keys are kept)."""
    if isinstance(x, str):
        return redact_text(x)
    if isinstance(x, dict):
        return {k: redact_obj(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [redact_obj(v) for v in x]
    return x


def mask_id(value: str, keep: int = 2) -> str:
    """``DU1234567`` -> ``***67`` (for display only)."""
    v = str(value or "")
    return MASKED if len(v) <= keep else MASKED + v[-keep:]
