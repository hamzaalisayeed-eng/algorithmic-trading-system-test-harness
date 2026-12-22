"""The HTTP post behind an interface. The real client imports ``urllib.request`` lazily INSIDE ``post``; tests use :class:`FakeHttpClient`."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol

from tradingharness.notify.secret import Secret

__all__ = ["HttpResponse", "TransportError", "HttpClient", "UrllibClient", "FakeHttpClient"]


@dataclass
class HttpResponse:
    status: int
    headers: dict = field(default_factory=dict)
    body: bytes = b""


class TransportError(Exception):
    """A timeout / connection failure. The message is the exception TYPE NAME only (library messages can contain the URL)."""


class HttpClient(Protocol):
    def post(self, url: Secret, payload: bytes, timeout: float) -> HttpResponse: ...


class UrllibClient:
    USER_AGENT = "the project-notifier/1.0"

    def post(self, url: Secret, payload: bytes, timeout: float) -> HttpResponse:
        import urllib.error
        import urllib.request
        req = urllib.request.Request(url.reveal(), data=payload, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": self.USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:                    # noqa: S310 (https host validated by Secret)
                return HttpResponse(int(r.status), dict(r.headers), r.read(2000))
        except urllib.error.HTTPError as e:
            try:
                body = e.read(2000)
            except Exception:
                body = b""
            return HttpResponse(int(e.code), dict(e.headers or {}), body)
        except BaseException as e:                                                     # timeouts, DNS, TLS, anything
            raise TransportError(type(e).__name__) from None


class FakeHttpClient:
    """Scripted client for tests. ``script``: list of ``HttpResponse`` or Exception instances consumed in order; when exhausted,
    ``default`` (204) is returned. Every call is recorded in ``calls`` as ``(masked_url, payload_bytes, timeout)``."""

    def __init__(self, script: Optional[list] = None, default: Optional[HttpResponse] = None) -> None:
        self.script = list(script or [])
        self.default = default or HttpResponse(204)
        self.calls: list = []

    def post(self, url: Secret, payload: bytes, timeout: float) -> HttpResponse:
        self.calls.append((repr(url), bytes(payload), timeout))
        item = self.script.pop(0) if self.script else self.default
        if isinstance(item, BaseException):
            raise item
        return item
