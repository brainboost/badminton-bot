import pytest

from badminton_bot.rag import evals
from badminton_bot.rag.retrieve import Hit, Retrieval


def hit(i, rel=0.9):
    return Hit(i, 1, "d", "Laws", "9", 1, f"text {i}", rel)


class FakeWorkers:
    def __init__(self, answers=None, error=None):
        self.answers, self.error, self.calls = answers, error, []

    async def score(self, state, questions):
        self.calls.append((state, questions))
        if self.error:
            raise self.error
        return self.answers


def answers(g=0.9, a=0.9, **extra):
    return {"groundedness": g, "answer_relevance": a, "unsupported": False, **extra}


def test_merge_dedupes_and_prefers_rules():
    r1 = Retrieval("q1", "other", [hit(1), hit(2)])
    r2 = Retrieval("q2", "rules", [hit(2), hit(3)])
    hits, topic = evals.merge([r1, r2])
    assert [h.chunk_id for h in hits] == [1, 2, 3] and topic == "rules"
    assert evals.merge([r1])[1] == "other"


async def test_judge_ok():
    w = FakeWorkers(answers(uses_source_1=True, uses_source_2=True))
    s = await evals.judge(w, "q?", [hit(1, 0.9), hit(2, 0.7)], "other", "ans")
    assert (s.status, s.groundedness, s.answer_relevance) == ("ok", 0.9, 0.9)
    assert s.context_relevance == pytest.approx(0.8) and s.top_relevance == 0.9
    state, questions = w.calls[0]
    assert state == {"question": "q?", "sources": ["text 1", "text 2"], "answer": "ans"}
    assert {"uses_source_1", "uses_source_2", "unsupported"} <= questions.keys()
    assert questions["uses_source_1"]["type"] == "noul"
    assert questions["groundedness"]["type"] == "score"


async def test_judge_context_null_when_none_relevant():
    w = FakeWorkers(answers(uses_source_1=True))
    s = await evals.judge(w, "q", [hit(1, 0.3)], "other", "a")
    assert s.context_relevance is None and s.top_relevance == 0.3


async def test_judge_reads_unused_and_unsupported():
    w = FakeWorkers(answers(uses_source_1=True, uses_source_2=False, uses_source_3=False))
    w.answers["unsupported"] = True
    s = await evals.judge(w, "q", [hit(1), hit(2), hit(3)], "other", "a")
    assert s.unused == [2, 3] and s.unsupported is True


async def test_judge_low_on_rules_groundedness():
    w = FakeWorkers(answers(g=0.3, uses_source_1=True))
    s = await evals.judge(w, "q", [hit(1)], "rules", "a")
    assert s.status == "low" and evals.needs_rewrite(s, "rules")


async def test_low_groundedness_on_other_is_ok():
    w = FakeWorkers(answers(g=0.3, uses_source_1=True))
    s = await evals.judge(w, "q", [hit(1)], "other", "a")
    assert s.status == "ok" and not evals.needs_rewrite(s, "other")


async def test_low_answer_relevance_needs_rewrite_anywhere():
    w = FakeWorkers(answers(a=0.2, uses_source_1=True))
    s = await evals.judge(w, "q", [hit(1)], "other", "a")
    assert s.status == "low"


@pytest.mark.parametrize("w", [FakeWorkers(error=RuntimeError("down")), FakeWorkers({})])
async def test_judge_skipped_on_error_or_missing_key(w):
    s = await evals.judge(w, "q", [hit(1)], "rules", "a")
    assert s.status == "skipped" and s.groundedness is None and s.answer_relevance is None
    assert not evals.needs_rewrite(s, "rules")


def test_critique_names_failing_scores_and_unused_sources():
    s = evals.Scores(0.8, 0.35, 0.9, "low", unused=[2, 4], unsupported=True)
    text = evals.critique(s, "rules")
    assert "groundedness 0.35" in text and "sources 2 and 4 unused" in text
    assert "facts not in the sources" in text and "answer relevance" not in text
    assert text.endswith("Reply in the language of the user's original question.")


class RecordDb:
    def __init__(self):
        self.rows = []

    async def add_rag_eval(self, row):
        self.rows.append(row)


async def test_record_writes_no_text():
    db = RecordDb()
    s = evals.Scores(0.8, 0.7, 0.9, "ok", top_relevance=0.95, unused=[1], unsupported=True)
    await evals.record(db, s, chunk_ids=[1, 2], retried=True, answer_model="m", latency_ms=1234)
    assert set(db.rows[0]) == {
        "chunk_ids",
        "context_relevance",
        "groundedness",
        "answer_relevance",
        "top_relevance",
        "retried",
        "status",
        "answer_model",
        "judge_model",
        "latency_ms",
    }
    assert db.rows[0]["chunk_ids"] == [1, 2] and db.rows[0]["top_relevance"] == 0.95


def test_tagline_shows_scores_and_sources():
    hits = [
        Hit(7, 1, "d", "Vocabulary", "5. Explanations", 6, "t", 0.42),
        Hit(9, 1, "d", "Laws", None, None, "t", None),
    ]
    s = evals.Scores(None, 0.33, 0.59, "low", top_relevance=0.42, unused=[2], unsupported=True)
    assert evals.tagline(s, hits, retried=True, model="m1", seconds=19.58) == (
        "🔎 RAG low · grounded 0.33 · relevant 0.59 · context – · top 0.42 · unsupported claims"
        " · retried · m1 · 19.6s\n"
        "📄 #7 0.42 Vocabulary › 5. Explanations\n"
        "📄 #9 – Laws (unused)"
    )
    assert evals.tagline(None, [], retried=False, model="m1", seconds=1) == (
        "🔎 RAG: no search · m1 · 1.0s"
    )
    assert evals.tagline(None, hits[:1], retried=False, model="m1", seconds=1).startswith(
        "🔎 RAG not judged · m1"
    )
