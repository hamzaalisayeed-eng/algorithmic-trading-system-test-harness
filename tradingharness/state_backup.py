"""Atomic backup / restore of the swing bot's state files (intent ledger, portfolio-guard latch, trade journal, equity rows, optional audit log and the
control-plane KILL / HALTED files), with a manifest and sha256 checksums, and a restore that is a DRY RUN unless you say otherwise.

Why: the bot's durable memory (what it intends to hold, which latch is set, what trades it made) lives in a few small files on one PC. If the PC dies,
the broker still knows the positions and the stops, but the bot's intent, latch and journal are gone unless a copy exists. See the runbook section
"PC died / restore".

Backup
  * every source must lie under one ``root`` (the state directory); paths are stored relative to it;
  * each file is read ONCE; its sha256 comes from the same bytes that are written to the copy; ``.json`` files must parse as an object and every line
    of a ``.jsonl`` file must parse (a half-written last line fails the backup and it is retried);
  * after the copy the sources' size and mtime are compared with the values before: if anything changed meanwhile the whole backup is retried (up to
    ``retries``), then ``BackupError`` (stop the bot or retry);
  * the copy is built in ``<dest>/<label>.partial`` and renamed to ``<dest>/<label>`` in one ``os.replace``: a crash leaves either no backup or a
    complete one, never half of one; an existing label is never overwritten;
  * ``manifest.json`` records role, relative path, size and sha256 of each file plus a sha256 over the manifest body.
Restore
  * ``restore(..., dry_run=True)`` (the default) verifies the backup and returns the plan (NEW / IDENTICAL / DIFFERS per file) and warnings; it writes nothing;
  * a real restore needs ``confirm_stopped=True`` (the bot must not be running), refuses a damaged backup, first copies every file it is about to replace into
    ``<target>/.pre_restore_<label>/``, writes each file through a temp file and ``os.replace``, then re-hashes the targets;
  * it never deletes anything, in particular never a KILL / HALTED file in the target;
  * restoring an OLDER guard state over a MORE severe latch (e.g. NO_NEW_ENTRIES or FLATTEN_AND_HALT) would silently lift a protective halt: refused unless
    ``allow_loosen_latch=True``.
After a restore: start the bot only through its normal start-up checks; the restored intent ledger may be older than the broker's reality, and the
reconciler (not this module) decides what to do about a difference.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

__all__ = ["BackupError", "RestoreError", "StateFile", "standard_files", "backup", "verify_backup", "restore", "list_backups", "default_label", "main"]

MANIFEST = "manifest.json"
VERSION = 1
_LATCH_RANK = {"NONE": 0, "NO_NEW_ENTRIES": 1, "FLATTEN_AND_HALT": 2}


class BackupError(RuntimeError):
    pass


class RestoreError(RuntimeError):
    pass


@dataclass(frozen=True)
class StateFile:
    role: str            # ledger | guard | journal_state | journal_trades | equity | audit | kill | halted | other
    path: Path


def default_label(now_ns: int) -> str:
    return _dt.datetime.fromtimestamp(int(now_ns) / 1e9, tz=_dt.timezone.utc).strftime("state-%Y%m%dT%H%M%SZ")


def standard_files(root, *, ledger=None, guard=None, journal_dir=None, equity=None, audit=None, bot_control_dir=None, include_audit: bool = False) -> list:
    """The usual set. Pass the real paths; files that do not exist yet are skipped (a fresh bot has no journal)."""
    out: list = []

    def add(role, p):
        if p is not None and Path(p).is_file():
            out.append(StateFile(role, Path(p)))
    add("ledger", ledger)
    add("guard", guard)
    if journal_dir is not None:
        add("journal_state", Path(journal_dir) / "journal_state.json")
        add("journal_trades", Path(journal_dir) / "trades.jsonl")
    add("equity", equity)
    if include_audit:
        add("audit", audit)
    if bot_control_dir is not None:
        add("kill", Path(bot_control_dir) / "KILL")
        add("halted", Path(bot_control_dir) / "HALTED.json")
    return out


# ---------------------------------------------------------------------------------------------------------------------- helpers
def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _manifest_body_sha(m: dict) -> str:
    body = {k: v for k, v in m.items() if k != "manifest_sha256"}
    return _sha(json.dumps(body, sort_keys=True).encode("utf-8"))


def _validate(name: str, b: bytes) -> None:
    if name.endswith(".json"):
        try:
            if not isinstance(json.loads(b.decode("utf-8")), dict):
                raise ValueError("not a JSON object")
        except ValueError as e:
            raise BackupError(f"{name}: not a valid JSON object ({e})") from None
    elif name.endswith(".jsonl"):
        for i, line in enumerate(b.decode("utf-8").splitlines(), 1):
            if line.strip():
                try:
                    json.loads(line)
                except ValueError as e:
                    raise BackupError(f"{name}: line {i} is not valid JSON ({e}); a writer may be mid-append") from None
    elif name in ("KILL", "HALTED.json"):
        pass


def _fsync_write(p: Path, b: bytes) -> None:
    with p.open("wb") as fh:
        fh.write(b)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass


def _rel(p: Path, root: Path) -> str:
    try:
        return Path(p).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        raise BackupError(f"{p} is not under the state root {root}") from None


# ---------------------------------------------------------------------------------------------------------------------- backup
def backup(root, files: Sequence[StateFile], dest_dir, label: str, now_ns: int, *, retries: int = 3) -> Path:
    """Write ``<dest_dir>/<label>`` atomically and return it. Raises ``BackupError`` (and leaves no half backup) on any problem."""
    root, dest = Path(root), Path(dest_dir)
    if not label or any(c in label for c in "/\\:") or label.endswith(".partial"):
        raise BackupError(f"bad label {label!r}")
    if not files:
        raise BackupError("nothing to back up")
    final, part = dest / label, dest / (label + ".partial")
    if final.exists():
        raise BackupError(f"backup {final} already exists: never overwritten")
    rels = [_rel(f.path, root) for f in files]
    if len(set(rels)) != len(rels):
        raise BackupError("duplicate file in the set")
    last_err: Optional[Exception] = None
    for _ in range(max(1, retries)):
        if part.exists():
            shutil.rmtree(part)
        try:
            stats0 = {f.path: (f.path.stat().st_size, f.path.stat().st_mtime_ns) for f in files}
            entries, blobs = [], []
            for f, rel in zip(files, rels):
                b = f.path.read_bytes()
                _validate(f.path.name, b)
                entries.append({"role": f.role, "rel": rel, "size": len(b), "sha256": _sha(b)})
                blobs.append(b)
            stats1 = {f.path: (f.path.stat().st_size, f.path.stat().st_mtime_ns) for f in files}
            if stats0 != stats1:
                raise BackupError("a state file changed while it was being read")
            for e, b in zip(entries, blobs):
                target = part / "files" / e["rel"]
                target.parent.mkdir(parents=True, exist_ok=True)
                _fsync_write(target, b)
            m = {"version": VERSION, "label": label, "created_ns": int(now_ns), "root_name": root.name, "files": entries}
            m["manifest_sha256"] = _manifest_body_sha(m)
            _fsync_write(part / MANIFEST, json.dumps(m, indent=2, sort_keys=True).encode("utf-8"))
            problems = verify_backup(part)
            if problems:
                raise BackupError("the fresh copy does not verify: " + "; ".join(problems))
            os.replace(part, final)
            return final
        except (BackupError, OSError) as e:
            last_err = e
            if part.exists():
                shutil.rmtree(part, ignore_errors=True)
    raise BackupError(f"backup failed after {retries} attempt(s): {last_err}")


def list_backups(dest_dir) -> list:
    d = Path(dest_dir)
    return sorted(p.name for p in d.iterdir() if p.is_dir() and not p.name.endswith(".partial") and (p / MANIFEST).is_file()) if d.is_dir() else []


def verify_backup(backup_dir) -> list:
    """Problems found in a backup directory (empty list = intact): manifest readable and self-consistent, every file present with size and sha256."""
    b = Path(backup_dir)
    try:
        m = json.loads((b / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"manifest unreadable: {e}"]
    probs = []
    if m.get("version") != VERSION:
        probs.append(f"unsupported manifest version {m.get('version')!r}")
    if m.get("manifest_sha256") != _manifest_body_sha(m):
        probs.append("manifest checksum does not match (the manifest was edited or damaged)")
    for e in m.get("files", []):
        p = b / "files" / e["rel"]
        try:
            data = p.read_bytes()
        except OSError:
            probs.append(f"missing file {e['rel']}")
            continue
        if len(data) != e["size"] or _sha(data) != e["sha256"]:
            probs.append(f"checksum mismatch {e['rel']}")
    if not m.get("files"):
        probs.append("manifest lists no files")
    return probs


# ---------------------------------------------------------------------------------------------------------------------- restore
def _latch_state(b: Optional[bytes]) -> Optional[str]:
    if b is None:
        return None
    try:
        return str(json.loads(b.decode("utf-8")).get("latch", {}).get("state"))
    except (ValueError, AttributeError):
        return "UNREADABLE"


def restore(backup_dir, target_root, *, dry_run: bool = True, confirm_stopped: bool = False, allow_loosen_latch: bool = False) -> dict:
    """Plan (dry run) or perform a restore into ``target_root``. Returns ``{"label", "plan": [{rel, role, action}], "warnings": [...], "restored": bool}``."""
    b, tgt = Path(backup_dir), Path(target_root)
    probs = verify_backup(b)
    if probs:
        raise RestoreError("backup is damaged, refusing: " + "; ".join(probs))
    m = json.loads((b / MANIFEST).read_text(encoding="utf-8"))
    plan, warnings, blobs = [], [], {}
    for e in m["files"]:
        data = (b / "files" / e["rel"]).read_bytes()
        blobs[e["rel"]] = data
        cur = tgt / e["rel"]
        if not cur.exists():
            action = "NEW"
        else:
            action = "IDENTICAL" if _sha(cur.read_bytes()) == e["sha256"] else "DIFFERS"
        plan.append({"rel": e["rel"], "role": e["role"], "action": action})
        if e["role"] == "guard" and action == "DIFFERS":
            now_s, then_s = _latch_state(cur.read_bytes()), _latch_state(data)
            if _LATCH_RANK.get(now_s, 3) > _LATCH_RANK.get(then_s, 0):
                warnings.append(f"LATCH WOULD BE LOOSENED: the target guard state is {now_s}, the backup's is {then_s}")
    n_diff = sum(1 for p in plan if p["action"] == "DIFFERS")
    if n_diff:
        warnings.append(f"{n_diff} existing file(s) would be replaced (copies go to .pre_restore_{m['label']}/)")
    report = {"label": m["label"], "created_ns": m["created_ns"], "plan": plan, "warnings": warnings, "restored": False, "dry_run": dry_run}
    if dry_run:
        return report
    if not confirm_stopped:
        raise RestoreError("refused: pass confirm_stopped=True once you are sure the bot is NOT running")
    if any(w.startswith("LATCH WOULD BE LOOSENED") for w in warnings) and not allow_loosen_latch:
        raise RestoreError("refused: " + next(w for w in warnings if w.startswith("LATCH")) + " (allow_loosen_latch=True only after a human decision)")
    pre = tgt / f".pre_restore_{m['label']}"
    for p in plan:
        cur = tgt / p["rel"]
        if p["action"] == "DIFFERS":
            keep = pre / p["rel"]
            keep.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cur, keep)
    for p in sorted(plan, key=lambda x: (x["role"] == "guard", x["rel"])):               # the guard last
        if p["action"] == "IDENTICAL":
            continue
        cur = tgt / p["rel"]
        cur.parent.mkdir(parents=True, exist_ok=True)
        tmp = cur.with_name(cur.name + ".restore.tmp")
        _fsync_write(tmp, blobs[p["rel"]])
        os.replace(tmp, cur)
    bad = [e["rel"] for e in m["files"] if _sha((tgt / e["rel"]).read_bytes()) != e["sha256"]]
    if bad:
        raise RestoreError("restored files do not hash to the backup: " + ", ".join(bad))
    report["restored"] = True
    return report


# ---------------------------------------------------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    """``backup <root> <dest> --ledger REL --guard REL --journal-dir REL [--equity REL] [--audit REL] [--control-dir REL] [--label L]``,
    ``verify <backup_dir>``, ``restore <backup_dir> <target_root> [--apply --i-have-stopped-the-bot] [--allow-loosen-latch]`` (dry run by default).
    Local files only; the only machine-clock read is the default label."""
    import argparse
    import time
    ap = argparse.ArgumentParser(prog="state_backup", description=main.__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("root")
    b.add_argument("dest")
    for k in ("ledger", "guard", "journal-dir", "equity", "audit", "control-dir"):
        b.add_argument("--" + k)
    b.add_argument("--include-audit", action="store_true")
    b.add_argument("--label")
    v = sub.add_parser("verify")
    v.add_argument("backup_dir")
    r = sub.add_parser("restore")
    r.add_argument("backup_dir")
    r.add_argument("target_root")
    r.add_argument("--apply", action="store_true")
    r.add_argument("--i-have-stopped-the-bot", action="store_true")
    r.add_argument("--allow-loosen-latch", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "backup":
            root = Path(a.root)
            rp = lambda x: None if x is None else root / x                                   # noqa: E731
            files = standard_files(root, ledger=rp(a.ledger), guard=rp(a.guard), journal_dir=rp(a.journal_dir), equity=rp(a.equity), audit=rp(a.audit),
                                   bot_control_dir=rp(a.control_dir), include_audit=a.include_audit)
            now = time.time_ns()
            out = backup(root, files, a.dest, a.label or default_label(now), now)
            print(f"backup written: {out} ({len(files)} files)")
            return 0
        if a.cmd == "verify":
            probs = verify_backup(a.backup_dir)
            print("OK: backup intact" if not probs else "PROBLEMS: " + "; ".join(probs))
            return 0 if not probs else 1
        rep = restore(a.backup_dir, a.target_root, dry_run=not a.apply, confirm_stopped=a.i_have_stopped_the_bot, allow_loosen_latch=a.allow_loosen_latch)
        for p in rep["plan"]:
            print(f"{p['action']:9s} {p['role']:15s} {p['rel']}")
        for w in rep["warnings"]:
            print("WARNING:", w)
        print("restored" if rep["restored"] else "DRY RUN: nothing written (use --apply --i-have-stopped-the-bot)")
        return 0
    except (BackupError, RestoreError) as e:
        print(f"state_backup: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
