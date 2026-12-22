"""Delivery: dry-run file writer or a rate-limited, retrying, non-blocking webhook sender. NOTHING here ever raises into the caller.

* dry-run (``cfg.dry_run`` or no webhook secret): every payload is appended to ``dryrun_outbox.jsonl``; no client is ever built.
* real: ``submit`` only enqueues (bounded; when full the oldest non-critical item is dropped and logged). A daemon worker posts with a
  bounded timeout, retries timeouts / connection errors / HTTP 5xx with exponential backoff plus jitter, honours HTTP 429 ``Retry-After``
  (pausing the whole sender; a wait above 60 s drops the item), never retries other 4xx, keeps a sliding-window cap of
  ``max_per_minute`` messages, and opens a 300 s circuit after 5 consecutive failed items.
* every log line and the outgoing text pass through the secret redactor.
"""

from __future__ import annotations

import json
import random
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

from tradingharness.timeutil import iso_utc
from tradingharness.notify.render import SEV_RANK, Message, render
from tradingharness.notify.secret import Secret, redact_generic
from tradingharness.notify.settings import NotifyConfig
from tradingharness.notify.transport import HttpClient, TransportError, UrllibClient

__all__ = ["Sender", "SafeLog"]

RETRY_AFTER_CAP_S = 60.0
BACKOFF_CAP_S = 30.0
CIRCUIT_FAILURES = 5
CIRCUIT_OPEN_S = 300.0


class SafeLog:
    """``notify_status.log``: one line per notifier action, secret-redacted, never raises. Also keeps lines in memory (tests, status)."""

    def __init__(self, path: Optional[Path], secret: Optional[Secret] = None, wall_ns: Callable[[], int] = time.time_ns) -> None:
        self.path = Path(path) if path is not None else None
        self.secret = secret
        self.wall_ns = wall_ns
        self.lines: list[str] = []

    def redact(self, text) -> str:
        return self.secret.redact(text) if self.secret is not None else redact_generic(text)

    def line(self, text: str) -> None:
        try:
            s = f"{iso_utc(self.wall_ns())} {self.redact(' '.join(str(text).split()))}"
            self.lines.append(s)
            if len(self.lines) > 2000:
                del self.lines[:1000]
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(s + "\n")
        except Exception:
            pass


class Sender:
    def __init__(self, cfg: NotifyConfig, out_dir: str | Path, *, secret: Optional[Secret] = None,
                 client: Optional[HttpClient] = None, client_factory: Optional[Callable[[], HttpClient]] = None,
                 log: Optional[SafeLog] = None, monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, rng: Optional[random.Random] = None, threaded: bool = True) -> None:
        self.cfg = cfg
        self.out = Path(out_dir)
        self.secret = secret
        self.log = log or SafeLog(self.out / "notify_status.log", secret)
        self._client = client
        self._factory = client_factory or UrllibClient
        self._mono = monotonic
        self._sleep = sleep
        self._rng = rng or random.Random()
        self.dry = bool(cfg.dry_run or secret is None)
        self.threaded = bool(threaded) and not self.dry
        self.stats = {"queued": 0, "sent": 0, "dropped": 0, "failed": 0, "retries": 0, "rate_limited": 0, "dry_run": 0, "payloads": 0}
        self._q: deque = deque()
        self._cv = threading.Condition()
        self._window: deque = deque()
        self._paused_until = 0.0
        self._circuit_until = 0.0
        self._fails = 0
        self._stop = False
        self._worker: Optional[threading.Thread] = None
        self.sleeps: list[float] = []            # every sleep requested (tests assert bounds)

    # ------------------------------------------------------------------ public
    def submit(self, msg: Message) -> None:
        try:
            payloads = render(msg, self.cfg.format, self.cfg.username, self.cfg.max_table_messages)
        except Exception as e:
            self.log.line(f"render failed type={msg.mtype} error={type(e).__name__}")
            self.stats["dropped"] += 1
            return
        for p in payloads:
            self._enqueue(msg, p)

    def drain(self, max_items: Optional[int] = None) -> int:
        """Process queued items in the calling thread (synchronous mode, tests, shutdown)."""

        n = 0
        while max_items is None or n < max_items:
            with self._cv:
                if not self._q:
                    return n
                item = self._q.popleft()
            self._process(item)
            n += 1
        return n

    def close(self, timeout: float = 2.0) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        w = self._worker
        if w is not None and w.is_alive():
            w.join(timeout)

    # ------------------------------------------------------------------ queue
    def _enqueue(self, msg: Message, payload: dict) -> None:
        try:
            item = (msg.severity, msg.mtype, payload)
            self.stats["payloads"] += 1
            if self.dry:
                self._dry_run(item)
                return
            with self._cv:
                if len(self._q) >= self.cfg.queue_size:
                    victim = next((i for i, it in enumerate(self._q) if SEV_RANK[it[0]] < SEV_RANK["critical"]), None)
                    if victim is None and SEV_RANK[msg.severity] < SEV_RANK["critical"]:
                        self.stats["dropped"] += 1
                        self.log.line(f"dropped (queue full) type={msg.mtype} severity={msg.severity}")
                        return
                    del self._q[0 if victim is None else victim]
                    self.stats["dropped"] += 1
                    self.log.line("dropped (queue full): oldest non-critical item")
                self._q.append(item)
                self.stats["queued"] += 1
                if self.threaded:
                    self._ensure_worker()
                self._cv.notify()
            if not self.threaded:
                self.drain()
        except Exception as e:
            self.stats["dropped"] += 1
            self.log.line(f"enqueue failed error={type(e).__name__}")

    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._run, name="tradingharness-notify", daemon=True)
            self._worker.start()

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._q and not self._stop:
                    self._cv.wait(1.0)
                if self._stop and not self._q:
                    return
                item = self._q.popleft() if self._q else None
            if item is not None:
                self._process(item)

    # ------------------------------------------------------------------ delivery
    def _body(self, payload: dict) -> bytes:
        text = json.dumps(payload, ensure_ascii=True)
        safe = self.secret.redact(text) if self.secret is not None else redact_generic(text)
        if safe != text:
            self.log.line("redaction applied to an outgoing payload")
        return safe.encode("ascii")

    def _dry_run(self, item) -> None:
        sev, mtype, payload = item
        try:
            self.out.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"type": mtype, "severity": sev, "payload": payload}, ensure_ascii=True)
            line = self.secret.redact(line) if self.secret is not None else redact_generic(line)
            with open(self.out / "dryrun_outbox.jsonl", "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
            self.stats["dry_run"] += 1
            self.log.line(f"dry-run type={mtype} severity={sev} chars={len(json.dumps(payload))}")
        except Exception as e:
            self.stats["dropped"] += 1
            self.log.line(f"dry-run write failed error={type(e).__name__}")

    def _nap(self, s: float) -> None:
        s = max(0.0, float(s))
        self.sleeps.append(s)
        try:
            self._sleep(s)
        except Exception:
            pass

    def _wait_slot(self) -> None:
        """Block (in the worker) until the per-minute window and any 429 pause allow one more request."""

        while True:
            now = self._mono()
            wait = max(0.0, self._paused_until - now)
            while self._window and now - self._window[0] >= 60.0:
                self._window.popleft()
            if len(self._window) >= self.cfg.max_per_minute:
                wait = max(wait, 60.0 - (now - self._window[0]))
            if wait <= 0:
                self._window.append(now)
                return
            self._nap(min(wait, 60.0) + 0.01)

    def _process(self, item) -> None:
        sev, mtype, payload = item
        try:
            self._deliver(sev, mtype, payload)
        except Exception as e:                                           # belt and braces: nothing escapes
            self.stats["failed"] += 1
            self.log.line(f"deliver crashed type={mtype} error={type(e).__name__}")

    def _deliver(self, sev: str, mtype: str, payload: dict) -> None:
        now = self._mono()
        if now < self._circuit_until:
            self.stats["dropped"] += 1
            self.log.line(f"dropped (circuit open) type={mtype}")
            return
        if self._client is None:
            try:
                self._client = self._factory()
            except Exception as e:
                self.stats["failed"] += 1
                self.log.line(f"http client unavailable error={type(e).__name__}")
                return
        body = self._body(payload)
        attempts = self.cfg.max_retries + 1
        for attempt in range(attempts):
            self._wait_slot()
            err = ""
            try:
                resp = self._client.post(self.secret, body, self.cfg.timeout_seconds)
            except TransportError as e:
                resp, err = None, f"transport {e}"
            except Exception as e:
                resp, err = None, f"client error {type(e).__name__}"
            if resp is not None:
                st = int(resp.status)
                if 200 <= st < 300:
                    self.stats["sent"] += 1
                    self._fails = 0
                    self.log.line(f"sent type={mtype} severity={sev} status={st}")
                    return
                if st == 429:
                    self.stats["rate_limited"] += 1
                    ra = _retry_after(resp)
                    if ra > RETRY_AFTER_CAP_S:
                        self.log.line(f"dropped (retry-after {ra:.0f}s too long) type={mtype}")
                        self.stats["dropped"] += 1
                        self._paused_until = max(self._paused_until, self._mono() + min(ra, 3600.0))
                        return
                    self._paused_until = max(self._paused_until, self._mono() + ra)
                    err = f"http 429 retry-after {ra:.2f}s"
                elif 500 <= st < 600:
                    err = f"http {st}"
                else:                                                      # other 4xx and anything odd: retrying cannot help
                    self.stats["failed"] += 1
                    self._note_failure()
                    self.log.line(f"failed (no retry) type={mtype} status={st}")
                    return
            if attempt + 1 < attempts:
                self.stats["retries"] += 1
                if "429" not in err:
                    back = min(BACKOFF_CAP_S, 2.0 ** attempt)
                    self._nap(back + self._rng.uniform(0.0, 0.25 * back + 0.1))
                self.log.line(f"retry {attempt + 1}/{attempts - 1} type={mtype} reason={err}")
        self.stats["failed"] += 1
        self._note_failure()
        self.log.line(f"gave up type={mtype} reason={err}")

    def _note_failure(self) -> None:
        self._fails += 1
        if self._fails >= CIRCUIT_FAILURES:
            self._circuit_until = self._mono() + CIRCUIT_OPEN_S
            self._fails = 0
            self.log.line(f"circuit opened for {CIRCUIT_OPEN_S:.0f}s after {CIRCUIT_FAILURES} consecutive failures")


def _retry_after(resp) -> float:
    for k, v in (resp.headers or {}).items():
        if str(k).lower() == "retry-after":
            try:
                return max(0.0, float(v))
            except (TypeError, ValueError):
                break
    try:
        return max(0.0, float(json.loads(resp.body.decode("utf-8", "replace")).get("retry_after", 1.0)))
    except Exception:
        return 1.0
