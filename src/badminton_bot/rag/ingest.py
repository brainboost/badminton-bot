"""Ingest one document: hash, extract, analyse, chunk, embed, store original, write.

Script-side only (never imported by the Lambda). Classify / outline / contexts go to `llm`
(DeepSeek when its key is in SSM, else Workers AI's Gemma); embeddings to Workers AI. Any LLM
or embedding error propagates, so a failed file writes nothing.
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
# Classify on excerpts, not the whole file: start (title page, intro), evenly spaced middles
# (deterministic: the same file classifies the same way) and the end.
SAMPLE_START, SAMPLE_MIDDLE, SAMPLE_MIDDLES, SAMPLE_END = 1500, 800, 3, 500
OUTLINE_CHARS = 1500  # chapter titles shown to each contexts call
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


def _sample(text: str) -> str:
    budget = SAMPLE_START + SAMPLE_MIDDLE * SAMPLE_MIDDLES + SAMPLE_END
    if len(text) <= budget:
        return text
    step = len(text) // (SAMPLE_MIDDLES + 1)
    middles = [text[step * k : step * k + SAMPLE_MIDDLE] for k in range(1, SAMPLE_MIDDLES + 1)]
    return "\n[...]\n".join([text[:SAMPLE_START], *middles, text[-SAMPLE_END:]])


async def _analyse(llm, name: str, lines: list[Line], signals: dict) -> dict:
    prompt = (
        "Classify this document from a badminton club's library. Reply with JSON "
        '{"kind": "structured" | "plain", "title": str, "language": ISO 639-1 code, '
        '"topics": [up to 5 short strings]}. "structured" means numbered clauses, headings or '
        "tables (rules, regulations); "
        '"plain" means flowing prose (guides, articles). If the document states an edition, '
        'in-force date or version, end the title with it, e.g. "Laws of Badminton (in force '
        '2025-04-26, v5.0)": readers must tell editions apart.\n'
        f"Structure signals: {json.dumps(signals)}\n\n"
        f"Document excerpts (start, middle, end; [...] marks gaps):\n{_sample(_text(lines))}"
    )
    res = await llm.chat_json(prompt)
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


async def _outline(llm, lines: list[Line]) -> list[tuple[int, str, int]]:
    out = []
    for start in range(0, len(lines), OUTLINE_WINDOW):
        window = lines[start : start + OUTLINE_WINDOW]
        numbered = "\n".join(f"{start + i}: {x.text}" for i, x in enumerate(window))
        res = await llm.chat_json(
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
    llm, title: str, outline: str, section: chunk.Section, pieces: list[str]
) -> list[str | None]:
    """One context per piece, CONTEXT_BATCH pieces per call; a batch that comes back with the
    wrong number of contexts gets None for each of its pieces. `outline` (the document's chapter
    titles) tells the model where the section sits."""
    out: list[str | None] = []
    for start in range(0, len(pieces), CONTEXT_BATCH):
        batch = pieces[start : start + CONTEXT_BATCH]
        listing = "\n".join(f"[{i}] {p}" for i, p in enumerate(batch))
        res = await llm.chat_json(
            f"Document: {title}\nOutline: {outline}\n"
            f"Section: {section.path or '(untitled)'}\n\nFor each numbered "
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


async def _structured(llm, lines: list[Line], title: str) -> list[dict]:
    bounds = chunk.heading_boundaries(lines)
    if len(bounds) < MIN_HEADINGS:
        bounds = await _outline(llm, lines)
    secs = chunk.pack(chunk.sections(lines, bounds))
    chapters = dict.fromkeys(s.path.split(" > ")[0] for s in secs if s.path)
    outline = "; ".join(chapters)[:OUTLINE_CHARS]
    out = []
    for section in secs:
        if not _text(section.lines).strip():
            continue
        pieces = chunk.split(_text(section.lines))
        contexts = await _contexts(llm, title, outline, section, pieces)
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
    llm=None,
    replaces: str | None = None,
) -> Summary:
    """`llm` (anything with `chat_json`) does classify / outline / contexts; default `workers`.
    `replaces`: name of an older version to drop in the same transaction as the write."""
    llm = llm or workers
    t0 = time.monotonic()
    sha = hashlib.sha256(data).hexdigest()
    if await db.document_exists(sha):
        return Summary(name, "duplicate", seconds=time.monotonic() - t0)
    s3_key = f"originals/{sha}/{name}"

    lines = extract.lines(name, data)
    info = await _analyse(llm, name, lines, chunk.signals(lines))
    if info["kind"] == "structured":
        parts = await _structured(llm, lines, info["title"])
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
    await db.replace_document(
        {"name": name, "sha256": sha, "s3_key": s3_key, **info}, chunks, replaces
    )
    return Summary(
        name, "ingested", info["title"], info["kind"], len(chunks), time.monotonic() - t0
    )
