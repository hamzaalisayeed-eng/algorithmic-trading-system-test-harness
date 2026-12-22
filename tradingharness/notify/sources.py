"""Read-only incremental readers of the engine's CSV files, and the notifier's own state file.

A :class:`Tail` remembers a byte offset and returns the complete rows appended since. It never writes to the file it reads, consumes
only whole lines, and caps a single read (so a long outage cannot make one poll heavy).
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Optional

__all__ = ["Tail", "State", "READ_CAP"]

READ_CAP = 4 * 1024 * 1024


class Tail:
    def __init__(self, path: Path, columns: tuple, offset: Optional[int] = None) -> None:
        self.path = Path(path)
        self.columns = tuple(columns)
        self.offset = offset                         # None = not yet baselined

    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def baseline_to_end(self) -> None:
        """Start from the current end of the file (history is not replayed)."""

        self.offset = self.size()

    def last_row(self) -> Optional[dict]:
        """The last complete data row (reads at most the last 8 KB)."""

        try:
            with open(self.path, "rb") as fh:
                n = fh.seek(0, 2)
                fh.seek(max(0, n - 8192))
                data = fh.read()
        except OSError:
            return None
        lines = [x for x in data.split(b"\n") if x.strip()]
        if not lines or lines[-1].decode("utf-8", "replace").startswith(self.columns[0] + ","):
            return None
        if not data.endswith(b"\n") and len(lines) > 1:
            lines = lines[:-1]                       # the last line may be incomplete
        try:
            return dict(zip(self.columns, next(csv.reader(io.StringIO(lines[-1].decode("utf-8", "replace"))))))
        except Exception:
            return None

    def read_new(self) -> list:
        if self.offset is None:
            self.baseline_to_end()
            return []
        size = self.size()
        if size < self.offset:                       # truncated (restart recovery): start over from the new end
            self.offset = size
            return []
        if size == self.offset:
            return []
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                data = fh.read(min(size - self.offset, READ_CAP))
        except OSError:
            return []
        cut = data.rfind(b"\n")
        if cut < 0:
            return []
        data = data[: cut + 1]
        at_start = self.offset == 0
        self.offset += len(data)
        rows = [r for r in csv.reader(io.StringIO(data.decode("utf-8", "replace"))) if r]
        if at_start and rows and rows[0] and rows[0][0] == self.columns[0]:
            rows = rows[1:]                          # header
        return [dict(zip(self.columns, r)) for r in rows if len(r) == len(self.columns)]


class State:
    """``notify_state.json``: offsets, running equity peak, last equity, last heartbeat and the throttle table. A missing or corrupt
    file means "no state" (baseline at the end of every file)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.d: dict = {}
        self.loaded = False

    def load(self) -> None:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                self.d, self.loaded = d, True
        except Exception:
            self.d, self.loaded = {}, False

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.d, sort_keys=True), encoding="utf-8")
            tmp.replace(self.path)
        except Exception:
            pass
