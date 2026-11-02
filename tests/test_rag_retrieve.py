from badminton_bot.cloudflare import EMBED_MODEL, CloudflareError
from badminton_bot.rag import retrieve


def row(i, doc=1, section="s", rrf=0.0):
    return {
        "id": i,
        "document_id": doc,
        "name": f"d{doc}",
        "text": f"text{i}",
        "context": f"ctx{i}",
        "section": section,
        "page": 3,
        "title": f"T{doc}",
        "rrf": rrf,
    }


class FakeDb:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    async def hybrid_search(self, query, embedding, embed_model, limit=20):
        self.calls.append((query, embedding, embed_model, limit))
        return self.rows


class FakeWorkers:
    def __init__(self, scores=None, embed_fails=False, rerank_fails=False):
        self.scores, self.embed_fails, self.rerank_fails = scores, embed_fails, rerank_fails
        self.reranked = None

    async def embed_query(self, text):
        if self.embed_fails:
            raise CloudflareError("down")
        return [0.1]

    async def rerank(self, query, texts):
        if self.rerank_fails:
            raise CloudflareError("down")
        self.reranked = texts
        return self.scores


async def test_search_blends_fused_and_rerank_order_keeps_top_5():
    rows = [row(i, doc=i, section=f"s{i}") for i in range(8)]
    scores = [0.5, 0.4, 0.3, 0.2, 0.1, 0.0, 0.05, 0.9]  # the reranker loves the last fused row
    db, w = FakeDb(rows), FakeWorkers(scores)
    r = await retrieve.search(db, w, "q", "rules")
    assert [h.chunk_id for h in r.hits] == [0, 1, 2, 7, 3]  # it gets a vote, not the final say
    assert r.hits[0].relevance == 0.5 and r.topic == "rules" and r.query == "q"
    assert db.calls == [("q", [0.1], EMBED_MODEL, retrieve.CANDIDATES)]
    assert w.reranked[0] == "T0 > s0\nctx0\n\ntext0"  # navigation, context, text


async def test_search_bm25_only_when_embed_fails():
    db = FakeDb([row(1)])
    await retrieve.search(db, FakeWorkers([0.9], embed_fails=True), "q", "other")
    assert db.calls[0][1] is None


async def test_search_keeps_chunks_of_one_section():
    # packed chapters share a label but hold different text: no per-section dedupe
    db = FakeDb([row(1), row(2), row(3)])
    r = await retrieve.search(db, FakeWorkers([0.2, 0.9, 0.5]), "q", "rules")
    assert [h.chunk_id for h in r.hits] == [2, 1, 3]


async def test_search_keeps_fused_order_when_rerank_fails():
    db = FakeDb([row(1, section="a"), row(2, section="b")])
    r = await retrieve.search(db, FakeWorkers(rerank_fails=True), "q", "rules")
    assert [h.chunk_id for h in r.hits] == [1, 2]
    assert all(h.relevance is None for h in r.hits)


async def test_empty_base_skips_rerank():
    w = FakeWorkers()
    r = await retrieve.search(FakeDb([]), w, "q", "rules")
    assert r.hits == [] and w.reranked is None


def hit(rel, section="9. Service", page=12):
    return retrieve.Hit(1, 1, "d", "BWF Laws", section, page, "body", rel)


def test_render_formats_hits():
    out = retrieve.render(retrieve.Retrieval("q", "rules", [hit(0.82)]))
    assert out == "[relevance 0.82] BWF Laws › 9. Service (p. 12)\nbody"
    out = retrieve.render(retrieve.Retrieval("q", "rules", [hit(None, None, None)]))
    assert out == "[relevance ?] BWF Laws\nbody"


def test_render_low_relevance_keeps_hits():
    out = retrieve.render(retrieve.Retrieval("q", "rules", [hit(0.3), hit(0.3)]))
    assert out.startswith(retrieve.LOW_RELEVANCE) and out.count("body") == 2


def test_render_nothing_found_when_empty():
    assert retrieve.render(retrieve.Retrieval("q", "rules", [])) == retrieve.NOTHING_FOUND


async def test_rerank_input_skips_missing_context():
    plain = {**row(0), "context": None}
    w = FakeWorkers([0.5])
    await retrieve.search(FakeDb([plain]), w, "q", "other")
    assert w.reranked == ["T1 > s\n\ntext0"]


async def test_plain_docs_without_sections_keep_top_hits():
    rows = [row(i, section=None) for i in range(8)]
    r = await retrieve.search(FakeDb(rows), FakeWorkers([0.5] * 8), "q", "other")
    assert len(r.hits) == retrieve.TOP


async def test_rerank_score_count_mismatch_counts_as_failure(caplog):
    db = FakeDb([row(1, section="a"), row(2, section="b")])
    r = await retrieve.search(db, FakeWorkers([0.9]), "q", "rules")
    assert [h.chunk_id for h in r.hits] == [1, 2]
    assert all(h.relevance is None for h in r.hits)
    assert "rerank failed" in caplog.text


async def test_embed_failure_is_logged(caplog):
    await retrieve.search(FakeDb([row(1)]), FakeWorkers([0.9], embed_fails=True), "q", "other")
    assert "embedding the query failed" in caplog.text
