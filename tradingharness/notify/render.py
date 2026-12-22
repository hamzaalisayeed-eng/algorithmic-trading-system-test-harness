"""Message objects and their rendering into Discord webhook payloads (plain ``content`` or one embed per message), with the Discord
limits enforced: content <= 2000 characters (we cut at 1900), embed description <= 4096 (we cut at 3900), <= 25 fields, <= 10 embeds and
<= 6000 characters per payload. Every payload carries ``allowed_mentions: {"parse": []}`` so no text can ping anyone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

__all__ = ["Message", "render", "clean", "usd", "SEV_RANK", "CONTENT_LIMIT", "EMBED_DESC_LIMIT", "EMBED_TOTAL_LIMIT"]

SEV_RANK = {"info": 0, "warning": 1, "critical": 2}
TAG = {"info": "INFO", "warning": "WARN", "critical": "CRIT"}
COLOR = {"info": 0x3B82F6, "warning": 0xF59E0B, "critical": 0xEF4444}
CONTENT_LIMIT = 1900          # hard limit 2000
EMBED_DESC_LIMIT = 3900       # hard limit 4096
EMBED_TOTAL_LIMIT = 5500      # hard limit 6000
MAX_EMBEDS = 10
MAX_FIELDS = 25
FENCE = "```"
_MENTION = re.compile(r"@(?:everyone|here)|<@|<#", re.I)


@dataclass(frozen=True)
class Message:
    mtype: str                          # daily_summary | events | prop_status | heartbeat
    severity: str                       # info | warning | critical
    title: str
    lines: tuple = ()                   # prose lines (above the table)
    table: tuple = ()                   # monospace lines (rendered inside a code block)
    fields: tuple = ()                  # ((name, value), ...) used by the embed format
    key: str = ""                       # throttle key (type, kind, scope); "" = never throttled


def clean(s) -> str:
    """Make a ledger-derived string safe for Discord: one line, no backticks, no @everyone / @here / <@id> mention syntax, ASCII only
    (``allowed_mentions: {"parse": []}`` additionally stops any ping)."""

    t = str(s).replace("\r", " ").replace("\n", " ").replace("`", "'")
    t = _MENTION.sub(lambda m: m.group(0)[:-1] + " " + m.group(0)[-1] if m.group(0).startswith("<") else m.group(0).replace("@", "@ "), t)              # cell ids like noise_band@MNQ keep their "@"
    return t.encode("ascii", "replace").decode("ascii")


def usd(x: float, sign: bool = False) -> str:
    return f"{x:+,.2f}" if sign else f"{x:,.2f}"


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: max(0, n - 3)] + "..."


def _pack(head: str, table: list[str], limit: int, cap: int) -> list[str]:
    """Texts <= ``limit`` characters: the head (and as much table as fits) first, then fenced table chunks. At most ``cap`` texts."""

    head = _cut(head, limit)
    fence_cost = len(FENCE) * 2 + 2
    chunks: list[list[str]] = []
    cur: list[str] = []
    room = limit - len(head) - 1 - fence_cost
    first = True
    for ln in table:
        ln = _cut(ln, limit - fence_cost - 2)
        need = len(ln) + 1
        if need > room:
            if cur:
                chunks.append(cur)
            elif not first:
                pass
            cur = []
            first = False
            room = limit - fence_cost
        cur.append(ln)
        room -= need
    if cur:
        chunks.append(cur)
    texts: list[str] = []
    for i, ch in enumerate(chunks):
        block = FENCE + "\n" + "\n".join(ch) + "\n" + FENCE
        if i == 0 and len(head) + 1 + len(block) <= limit:
            texts.append(head + "\n" + block)
        else:
            if i == 0:
                texts.append(head)
            texts.append(block)
    if not chunks:
        texts = [head]
    if len(texts) > cap:
        dropped = sum(len([x for x in t.split("\n") if x != FENCE]) for t in texts[cap - 1:])
        texts = texts[: cap - 1] + [_cut(f"... {dropped} more line(s) not shown", limit)]
    return texts


def _head(m: Message) -> str:
    return "\n".join([f"**[{TAG[m.severity]}] {m.title}**", *m.lines])


def render(m: Message, fmt: str = "plain", username: str = "the project", max_messages: int = 4) -> list[dict]:
    """Webhook payload dicts for one message (usually 1; more when the table is long)."""

    base = {"allowed_mentions": {"parse": []}}
    if username:
        base["username"] = username
    if fmt == "plain":
        texts = _pack(_head(m), list(m.table), CONTENT_LIMIT, max_messages)
        return [{**base, "content": t} for t in texts]
    # embed: one embed per chunk, grouped into payloads under the 10-embed / 6000-character limits
    desc_head = "\n".join(m.lines)
    texts = _pack(desc_head, list(m.table), EMBED_DESC_LIMIT, max_messages)
    embeds = []
    for i, t in enumerate(texts):
        e: dict = {"description": t, "color": COLOR[m.severity]}
        if i == 0:
            e["title"] = _cut(f"[{TAG[m.severity]}] {m.title}", 256)
            budget = EMBED_TOTAL_LIMIT - len(e["title"]) - len(t)            # fields share the 6000-character payload limit
            flds = []
            for n, v in m.fields[:MAX_FIELDS]:
                f = {"name": _cut(clean(n), 256) or "-", "value": _cut(str(v), 1024) or "-", "inline": True}
                budget -= len(f["name"]) + len(f["value"])
                if budget < 0:
                    break
                flds.append(f)
            if flds:
                e["fields"] = flds
        embeds.append(e)
    payloads: list[dict] = []
    cur: list = []
    size = 0
    for e in embeds:
        n = len(e.get("title", "")) + len(e["description"]) + sum(len(f["name"]) + len(f["value"]) for f in e.get("fields", []))
        if cur and (len(cur) >= MAX_EMBEDS or size + n > EMBED_TOTAL_LIMIT):
            payloads.append({**base, "embeds": cur})
            cur, size = [], 0
        cur.append(e)
        size += n
    if cur:
        payloads.append({**base, "embeds": cur})
    return payloads


def payload_size_ok(p: dict) -> bool:
    """Self-check used by tests: the payload respects every Discord limit we know of."""

    if "content" in p and len(p["content"]) > 2000:
        return False
    embeds = p.get("embeds", [])
    if len(embeds) > MAX_EMBEDS:
        return False
    total = 0
    for e in embeds:
        if len(e.get("description", "")) > 4096 or len(e.get("title", "")) > 256 or len(e.get("fields", [])) > MAX_FIELDS:
            return False
        total += len(e.get("title", "")) + len(e.get("description", ""))
        for f in e.get("fields", []):
            if len(f["name"]) > 256 or len(f["value"]) > 1024:
                return False
            total += len(f["name"]) + len(f["value"])
    return total <= 6000
