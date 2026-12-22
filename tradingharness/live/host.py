"""Host helpers: free disk space (the only host check the harness needs)."""

from __future__ import annotations

import shutil
from pathlib import Path

__all__ = ["free_disk_mb"]


def free_disk_mb(path) -> float:
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free / (1024 * 1024)
