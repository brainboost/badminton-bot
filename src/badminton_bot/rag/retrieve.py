"""Hybrid retrieval for the chat tool: embed, fuse (BM25 + vector), blend in the reranker."""

import logging
from dataclasses import dataclass

from ..cloudflare import EMBED_MODEL

log = logging.getLogger(__name__)

CANDIDATES = 20
TOP = 5
CONTEXT_MIN = 0.5  # below this relevance the passages probably don't answer the question

LOW_RELEVANCE = (
    "Low relevance: these passages may not answer the question; follow the answer policy."
)
NOTHING_FOUND = "The knowledge base has nothing on this; follow the answer policy."


@dataclass
class Hit:
    chunk_id: int
    document_id: int
    name: str
    title: str
    section: str | None
    page: int | None
    text: str
    relevance: float | None


@dataclass
class Retrieval:
    query: str
    topic: str
    hits: list[Hit]


async def search(db, workers, query: str, topic: str) -> Retrieval:
    try:
        embedding = await workers.embed_query(query)
    except Exception:  # ponytail: any Cloudflare failure degrades to BM25 only
        log.warning("embedding the query failed; BM25 only", exc_info=True)
        embedding = None
    rows = await db.hybrid_search(query, embedding, EMBED_MODEL, limit=CANDIDATES)
    if not rows:
        return Retrieval(query, topic, [])
    try:
        texts = [passage(r["title"], r["section"], r["context"], r["text"]) for r in rows]
        scores: list[float | None] = list(await workers.rerank(query, texts))
        if len(scores) != len(rows):
            raise ValueError(f"rerank returned {len(scores)} scores for {len(rows)} passages")
    except Exception:
        log.warning("rerank failed; fused order", exc_info=True)
        scores = [None] * len(rows)
    hits = [
        Hit(r["id"], r["document_id"], r["name"], r["title"], r["section"], r["page"], r["text"], s)
        for r, s in zip(rows, scores, strict=True)
    ]
    if scores[0] is not None:
        # The reranker (512 tokens, EN/ZH) votes, it doesn't decide: RRF of the fused position
        # and the rerank position (recall@5 0.90 -> 0.95 on evals/questions.json).
        by_score = sorted(range(len(hits)), key=lambda i: -(hits[i].relevance or 0))
        rerank_pos = {i: p for p, i in enumerate(by_score)}
        order = sorted(range(len(hits)), key=lambda i: -(1 / (60 + i) + 1 / (60 + rerank_pos[i])))
        hits = [hits[i] for i in order]
    return Retrieval(query, topic, hits[:TOP])


def passage(title: str, section: str | None, context: str | None, text: str) -> str:
    """What gets embedded and reranked: the chunk with its navigation (document > section) and
    context, so an item like "You used your communication device." keeps its meaning."""
    where = " > ".join(filter(None, (title, section)))
    return "\n".join(filter(None, (where, context))) + "\n\n" + text


def render(r: Retrieval) -> str:
    if not r.hits:
        return NOTHING_FOUND
    blocks = []
    for h in r.hits:
        rel = "?" if h.relevance is None else f"{h.relevance:.2f}"
        where = h.title + (f" › {h.section}" if h.section else "")
        if h.page is not None:
            where += f" (p. {h.page})"
        blocks.append(f"[relevance {rel}] {where}\n{h.text}")
    body = "\n\n".join(blocks)
    known = [h.relevance for h in r.hits if h.relevance is not None]
    if known and all(x < CONTEXT_MIN for x in known):
        return f"{LOW_RELEVANCE}\n\n{body}"
    return body


def rank(hits: list[Hit], document: str, section: str) -> int | None:
    """1-based rank of the first hit whose document name starts with `document` (a stem, so a
    new edition under a new file name still counts) and whose section starts with `section`."""
    for i, h in enumerate(hits, 1):
        if h.name.startswith(document) and (h.section or "").startswith(section):
            return i
    return None


def recall_summary(ranks: list[int | None]) -> tuple[float, float]:
    """(recall@TOP, MRR) over the ranks of the expected hit."""
    n = len(ranks) or 1
    return (
        sum(r is not None and r <= TOP for r in ranks) / n,
        sum(1 / r for r in ranks if r) / n,
    )
