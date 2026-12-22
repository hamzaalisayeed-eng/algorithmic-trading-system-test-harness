"""The webhook URL is a SECRET. It is read only from the environment variable ``DISCORD_WEBHOOK_URL`` or from a key-scoped parse of a
git-ignored ``.env`` (only that one key is ever returned; nothing is exported into ``os.environ``). It lives in a :class:`Secret`
whose ``repr`` / ``str`` are masked; the raw value is exposed only by ``reveal()``, called in exactly one place (the HTTP request).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Mapping, Optional

__all__ = ["ENV_KEY", "Secret", "WebhookError", "read_webhook", "redact_generic", "MASKED"]

ENV_KEY = "DISCORD_WEBHOOK_URL"
MASKED = "https://discord.com/api/webhooks/***/***"
_URL = re.compile(r"^https://(?:(?:ptb|canary)\.)?(?:discord|discordapp)\.com/api/webhooks/(\d+)/([A-Za-z0-9_\-]+)/?$")
_ANY = re.compile(r"https?://[^\s\"'<>]*discord(?:app)?\.com/api/webhooks/[^\s\"'<>]*", re.I)
_REPO_ROOT = Path(__file__).resolve().parents[3]


class WebhookError(ValueError):
    """Raised for a malformed webhook URL. The message NEVER contains the value."""


def redact_generic(text) -> str:
    """Mask anything that looks like a Discord webhook URL (used even when no secret object is at hand)."""

    return _ANY.sub(MASKED, str(text))


class Secret:
    __slots__ = ("_url", "_parts")

    def __init__(self, url: str) -> None:
        url = (url or "").strip().strip("\"'")
        base = url.split("?", 1)[0]                          # a query string (e.g. ?wait=true) is never needed
        m = _URL.match(base)
        if not m:
            raise WebhookError("webhook URL rejected: it must look like https://discord.com/api/webhooks/<id>/<token>")
        self._url = base
        parts = {self._url, m.group(1), m.group(2), self._url.replace("https://", "")}
        self._parts = tuple(sorted((p for p in parts if len(p) >= 6), key=len, reverse=True))

    def reveal(self) -> str:
        return self._url

    def redact(self, text) -> str:
        s = redact_generic(text)
        for p in self._parts:
            s = s.replace(p, "***")
        return s

    def __repr__(self) -> str:
        return f"Secret({MASKED})"

    __str__ = __repr__

    def __reduce__(self):                                    # never pickle the value into a checkpoint by accident
        raise TypeError("Secret is not picklable")

    __hash__ = None  # type: ignore[assignment]


def _env_files(env_file) -> list:
    if env_file is not None:
        return [Path(env_file)]
    out = [Path.cwd() / ".env"] + [q / ".env" for q in (_REPO_ROOT, *_REPO_ROOT.parents)]   # a worktree has none: found upward
    seen, uniq = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def _read_key_from_file(path: Path) -> Optional[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].lstrip()
        k, sep, v = s.partition("=")
        if sep and k.strip() == ENV_KEY:                      # key-scoped: values of every other key are never kept
            return v.strip().strip("\"'")
    return None


def read_webhook(env: Optional[Mapping[str, str]] = None, env_file=None) -> Optional[Secret]:
    """The webhook secret, or None when none is configured. Environment first, then ``.env``. Raises :class:`WebhookError` (value-free
    message) for a value that is not a Discord webhook URL."""

    env = os.environ if env is None else env
    raw = env.get(ENV_KEY)
    if not raw:
        for p in _env_files(env_file):
            raw = _read_key_from_file(p)
            if raw:
                break
    return Secret(raw) if raw else None
