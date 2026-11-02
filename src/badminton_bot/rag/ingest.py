"""Ingest one document: hash, extract, analyse, chunk, embed, store original, write.

Script-side only (never imported by the Lambda). Club documents go to Cloudflare chat only:
any LLM or embedding error propagates, so a failed file writes nothing.
"""

import bisect
import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePath

from badminton_bot import cloudflare
from badminton_bot.rag import chunk, extract, retrieve
from badminton_bot.rag.extract import Line

OUTLINE_WINDOW = 300
ANALYSE_CHARS = 3000
MIN_HEADINGS = 3
CONTEXT_BATCH = 10  # chunks per contexts call


@dataclass
class Summary:
    name: str
    status: str  # ingested | duplicate
    title: str = ""
    kind: str = ""
    chunks: int = 0
    seconds: float = 0.0


def _text(lines: list[Line]) -> str:
    return "\n".join(x.text for x in lines)


async def _analyse(workers, name: str, lines: list[Line], signals: dict) -> dict:
    prompt = (
        "Classify this document from a badminton club's library. Reply with JSON "
        '{"kind": "structured" | "plain", "title": str, "language": ISO 639-1 code, '
        '"topics": [up to 5 short strings]}. "structured" means numbered clauses, headings or '
        "tables (rules, regulations); "
        '"plain" means flowing prose (guides, articles).\n'
        f"Structure signals: {json.dumps(signals)}\n\n"
        f"Document start:\n{_text(lines)[:ANALYSE_CHARS]}"
    )
    res = await workers.chat_json(prompt)
    kind = res.get("kind")
    if kind not in ("structured", "plain"):
        kind = "structured" if signals["headings"] + signals["numbered"] >= 5 else "plain"
    topics = res.get("topics")
    return {
        "kind": kind,
        "title": str(res.get("title") or PurePath(name).stem),
        "language": str(res.get("language") or "en"),
        "topics": [str(t) for t in topics] if isinstance(topics, list) else [],
    }


async def _outline(workers, lines: list[Line]) -> list[tuple[int, str, int]]:
    out = []
    for start in range(0, len(lines), OUTLINE_WINDOW):
        window = lines[start : start + OUTLINE_WINDOW]
        numbered = "\n".join(f"{start + i}: {x.text}" for i, x in enumerate(window))
        res = await workers.chat_json(
            "These are numbered lines of a document. List the section headings as JSON "
            '{"sections": [{"line": int, "title": str, "level": int}]} where level 1 is the '
            "top level. Use the line numbers shown. Reply with an empty list if there are none.\n\n"
            + numbered
        )
        for s in res.get("sections") or []:
            try:
                line, title, level = int(s["line"]), str(s["title"]), int(s["level"])
            except (KeyError, TypeError, ValueError):
                continue
            if start <= line < start + len(window) and level >= 1:
                out.append((line, title, level))
    return out


async def _contexts(
    workers, title: str, section: chunk.Section, pieces: list[str]
) -> list[str | None]:
    """One context per piece, CONTEXT_BATCH pieces per call; a batch that comes back with the
    wrong number of contexts gets None for each of its pieces."""
    out: list[str | None] = []
    for start in range(0, len(pieces), CONTEXT_BATCH):
        batch = pieces[start : start + CONTEXT_BATCH]
        listing = "\n".join(f"[{i}] {p}" for i, p in enumerate(batch))
        res = await workers.chat_json(
            f"Document: {title}\nSection: {section.path or '(untitled)'}\n\nFor each numbered "
            "chunk below write 1-2 sentences that situate it within the document and section "
            "(what it is about, who says or does it and when, how it relates), "
            'so it can be found by search. Reply with JSON {"contexts": [str, ...]} with exactly '
            f"{len(batch)} entries in order.\n\n{listing}"
        )
        ctx = res.get("contexts")
        ok = isinstance(ctx, list) and len(ctx) == len(batch)
        out += [str(c) for c in ctx] if ok else [None] * len(batch)
    return out


def _page_finder(lines: list[Line]):
    """Return f(piece) -> page of the line where the piece starts (best effort, monotonic)."""
    starts, pos = [], 0
    for x in lines:
        starts.append(pos)
        pos += len(x.text) + 1
    text = _text(lines)
    cursor = 0

    def find(piece: str) -> int | None:
        nonlocal cursor
        idx = text.find(piece[:30], cursor)
        if idx >= 0:
            cursor = idx
        return lines[bisect.bisect_right(starts, cursor) - 1].page if lines else None

    return find


async def _structured(workers, lines: list[Line], title: str) -> list[dict]:
    bounds = chunk.heading_boundaries(lines)
    if len(bounds) < MIN_HEADINGS:
        bounds = await _outline(workers, lines)
    out = []
    for section in chunk.pack(chunk.sections(lines, bounds)):
        if not _text(section.lines).strip():
            continue
        pieces = chunk.split(_text(section.lines))
        contexts = await _contexts(workers, title, section, pieces)
        page_of = _page_finder(section.lines)
        out += [
            {
                "text": p,
                "context": contexts[i],
                "section": section.path or None,
                "page": page_of(p),
            }
            for i, p in enumerate(pieces)
        ]
    return out


async def _plain(workers, lines: list[Line]) -> list[dict]:
    sents = chunk.sentences(_text(lines))
    if not sents:
        return []
    pieces = chunk.semantic(sents, await workers.embed_documents(sents))
    page_of = _page_finder(lines)
    return [{"text": p, "context": None, "section": None, "page": page_of(p)} for p in pieces]


async def ingest(
    name: str,
    data: bytes,
    *,
    db,
    workers,
    put_original: Callable[[str, bytes], None],
) -> Summary:
    t0 = time.monotonic()
    sha = hashlib.sha256(data).hexdigest()
    if await db.document_exists(sha):
        return Summary(name, "duplicate", seconds=time.monotonic() - t0)
    s3_key = f"originals/{sha}/{name}"

    lines = extract.lines(name, data)
    info = await _analyse(workers, name, lines, chunk.signals(lines))
    if info["kind"] == "structured":
        parts = await _structured(workers, lines, info["title"])
    else:
        parts = await _plain(workers, lines)
    if not parts:
        raise ValueError("no text to index")

    inputs = [retrieve.passage(info["title"], p["section"], p["context"], p["text"]) for p in parts]
    embeddings = await workers.embed_documents(inputs)
    chunks = [
        {**p, "ord": i, "embedding": e, "embed_model": cloudflare.EMBED_MODEL}
        for i, (p, e) in enumerate(zip(parts, embeddings, strict=True))
    ]
    put_original(s3_key, data)  # just before the write: a failed file stores nothing
    await db.replace_document({"name": name, "sha256": sha, "s3_key": s3_key, **info}, chunks)
    return Summary(
        name, "ingested", info["title"], info["kind"], len(chunks), time.monotonic() - t0
    )
