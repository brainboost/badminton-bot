"""Live RAG triad: judge an answer with Clef, decide on a rewrite, log scores (never text)."""

from dataclasses import dataclass, field
from datetime import timedelta

from ..cloudflare import JUDGE_MODEL
from .retrieve import CONTEXT_MIN, Hit, Retrieval

GROUNDED_MIN = 0.6
RELEVANT_MIN = 0.6
DEADLINE_S = 90  # past this since the turn started, no rewrite: the user is already waiting
BUDGET_S = 240  # rewrite + re-judge must end by then (worker Lambda timeout is 300 s)
RETENTION = timedelta(days=90)


@dataclass
class Scores:
    context_relevance: float | None
    groundedness: float | None
    answer_relevance: float | None
    status: str  # ok | low | skipped
    top_relevance: float | None = None
    unused: list[int] = field(default_factory=list)  # 1-based numbers of unused sources
    unsupported: bool | None = None
    judge_model: str = JUDGE_MODEL


def merge(retrievals: list[Retrieval]) -> tuple[list[Hit], str]:
    seen: dict[int, Hit] = {}
    for r in retrievals:
        for h in r.hits:
            seen.setdefault(h.chunk_id, h)
    topic = "rules" if any(r.topic == "rules" for r in retrievals) else "other"
    return list(seen.values()), topic


def _groundedness_low(s: Scores, topic: str) -> bool:
    return topic == "rules" and (s.groundedness or 0) < GROUNDED_MIN


def _relevance_low(s: Scores) -> bool:
    return (s.answer_relevance or 0) < RELEVANT_MIN


def needs_rewrite(s: Scores, topic: str) -> bool:
    return s.status != "skipped" and (_relevance_low(s) or _groundedness_low(s, topic))


async def judge(workers, question: str, hits: list[Hit], topic: str, answer: str) -> Scores:
    known = [h.relevance for h in hits if h.relevance is not None]
    top = max(known, default=None)
    context = sum(known) / len(known) if known and top >= CONTEXT_MIN else None
    questions = {
        f"uses_source_{i}": {"type": "noul", "instructions": f"Does the answer use source {i}?"}
        for i in range(1, len(hits) + 1)
    } | {
        "unsupported": {
            "type": "noul",
            "instructions": "Does the answer state facts found in none of the sources?",
        },
        "groundedness": {
            "type": "score",
            "instructions": "How well do the sources support the answer?",
            "criteria": [
                "Not supported by the sources",
                "Partly supported",
                "Mostly supported",
                "Fully supported",
            ],
        },
        "answer_relevance": {
            "type": "score",
            "instructions": "How well does the answer address the question?",
            "criteria": [
                "Off-topic",
                "Partly answers the question",
                "Mostly answers it",
                "Fully answers it",
            ],
        },
    }
    state = {"question": question, "sources": [h.text for h in hits], "answer": answer}
    try:
        res = await workers.score(state, questions)
        s = Scores(
            context,
            res["groundedness"],
            res["answer_relevance"],
            "ok",
            top_relevance=top,
            unused=[i for i in range(1, len(hits) + 1) if not res[f"uses_source_{i}"]],
            unsupported=res["unsupported"],
        )
    except Exception:  # judging never blocks an answer
        return Scores(None, None, None, "skipped")
    if needs_rewrite(s, topic):
        s.status = "low"
    return s


def critique(s: Scores, topic: str) -> str:
    """The rewrite instruction. Clef returns no text, so it is built from its answers."""
    problems = []
    if _groundedness_low(s, topic):
        problems.append(f"groundedness {s.groundedness:.2f}")
    if _relevance_low(s):
        problems.append(f"answer relevance {s.answer_relevance:.2f}")
    text = f"Your draft scored {' and '.join(problems)}"
    if s.unused:
        numbers = ", ".join(map(str, s.unused[:-1]))
        text += f"; sources {numbers + ' and ' if numbers else ''}{s.unused[-1]} unused"
    if s.unsupported:
        text += "; it states facts not in the sources"
    return text + (
        ". Rewrite using only the sources above, or say plainly what they don't cover."
        " Reply in the language of the user's original question."
    )


async def record(
    db, s: Scores, *, chunk_ids: list[int], retried: bool, answer_model: str, latency_ms: int
) -> None:
    await db.add_rag_eval(
        {
            "chunk_ids": chunk_ids,
            "context_relevance": s.context_relevance,
            "groundedness": s.groundedness,
            "answer_relevance": s.answer_relevance,
            "top_relevance": s.top_relevance,
            "retried": retried,
            "status": s.status,
            "answer_model": answer_model,
            "judge_model": s.judge_model,
            "latency_ms": latency_ms,
        }
    )


def _num(x: float | None) -> str:
    return "–" if x is None else f"{x:.2f}"


def tagline(s: Scores | None, hits: list[Hit], *, retried: bool, model: str, seconds: float) -> str:
    """Debug footer (SSM rag_debug=on): the triad and the sources behind this answer."""
    tail = f"{'retried · ' if retried else ''}{model} · {seconds:.1f}s"
    if not hits:
        return f"🔎 RAG: no search · {tail}"
    if s is None:
        head = "🔎 RAG not judged"
    else:
        head = (
            f"🔎 RAG {s.status} · grounded {_num(s.groundedness)}"
            f" · relevant {_num(s.answer_relevance)} · context {_num(s.context_relevance)}"
            f" · top {_num(s.top_relevance)}" + (" · unsupported claims" if s.unsupported else "")
        )
    unused = set(s.unused) if s else set()
    sources = [
        f"📄 #{h.chunk_id} {_num(h.relevance)} {h.title}"
        + (f" › {h.section[:60]}" if h.section else "")
        + (" (unused)" if i in unused else "")
        for i, h in enumerate(hits, 1)
    ]
    return "\n".join([f"{head} · {tail}", *sources])
