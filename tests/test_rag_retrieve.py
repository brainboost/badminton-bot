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
    def __init__(self, embed_fails=False):
        self.embed_fails = embed_fails

    async def embed_query(self, text):
        if self.embed_fails:
            raise CloudflareError("down")
        return [0.1]


class FakeReranker:
    def __init__(self, scores=None, fails=False):
        self.scores, self.fails, self.reranked = scores, fails, None

    async def rerank(self, query, texts):
        if self.fails:
            raise RuntimeError("down")
        self.reranked = texts
        return self.scores


async def test_search_orders_by_rerank_score_and_keeps_top_5():
    rows = [row(i, doc=i, section=f"s{i}") for i in range(8)]
    scores = [0.5, 0.4, 0.3, 0.2, 0.1, 0.0, 0.05, 0.9]  # the reranker loves the last fused row
    db, rr = FakeDb(rows), FakeReranker(scores)
    r = await retrieve.search(db, FakeWorkers(), "q", "rules", rr)
    assert [h.chunk_id for h in r.hits] == [7, 0, 1, 2, 3]
    assert r.hits[0].relevance == 0.9 and r.topic == "rules" and r.query == "q"
    assert db.calls == [("q", [0.1], EMBED_MODEL, retrieve.CANDIDATES)]
    assert rr.reranked[0] == "T0 > s0\nctx0\n\ntext0"  # navigation, context, text


async def test_search_ties_keep_the_fused_order():
    db = FakeDb([row(1, section="a"), row(2, section="b"), row(3, section="c")])
    r = await retrieve.search(db, FakeWorkers(), "q", "rules", FakeReranker([0.5, 0.5, 0.5]))
    assert [h.chunk_id for h in r.hits] == [1, 2, 3]


async def test_search_bm25_only_when_embed_fails():
    db = FakeDb([row(1)])
    await retrieve.search(db, FakeWorkers(embed_fails=True), "q", "other")
    assert db.calls[0][1] is None


async def test_search_keeps_chunks_of_one_section():
    # packed chapters share a label but hold different text: no per-section dedupe
    db = FakeDb([row(1), row(2), row(3)])
    r = await retrieve.search(db, FakeWorkers(), "q", "rules", FakeReranker([0.2, 0.9, 0.5]))
    assert [h.chunk_id for h in r.hits] == [2, 3, 1]


async def test_search_keeps_fused_order_when_rerank_fails():
    db = FakeDb([row(1, section="a"), row(2, section="b")])
    r = await retrieve.search(db, FakeWorkers(), "q", "rules", FakeReranker(fails=True))
    assert [h.chunk_id for h in r.hits] == [1, 2]
    assert all(h.relevance is None for h in r.hits)


async def test_search_without_a_reranker_keeps_the_fused_order():
    r = await retrieve.search(
        FakeDb([row(1, section="a"), row(2, section="b")]), FakeWorkers(), "q", "rules"
    )
    assert [h.chunk_id for h in r.hits] == [1, 2] and r.hits[0].relevance is None


async def test_empty_base_skips_rerank():
    rr = FakeReranker()
    r = await retrieve.search(FakeDb([]), FakeWorkers(), "q", "rules", rr)
    assert r.hits == [] and rr.reranked is None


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
    rr = FakeReranker([0.5])
    await retrieve.search(FakeDb([plain]), FakeWorkers(), "q", "other", rr)
    assert rr.reranked == ["T1 > s\n\ntext0"]


async def test_plain_docs_without_sections_keep_top_hits():
    rows = [row(i, section=None) for i in range(8)]
    r = await retrieve.search(FakeDb(rows), FakeWorkers(), "q", "other", FakeReranker([0.5] * 8))
    assert len(r.hits) == retrieve.TOP


async def test_rerank_score_count_mismatch_counts_as_failure(caplog):
    db = FakeDb([row(1, section="a"), row(2, section="b")])
    r = await retrieve.search(db, FakeWorkers(), "q", "rules", FakeReranker([0.9]))
    assert [h.chunk_id for h in r.hits] == [1, 2]
    assert all(h.relevance is None for h in r.hits)
    assert "rerank failed" in caplog.text


async def test_embed_failure_is_logged(caplog):
    await retrieve.search(FakeDb([row(1)]), FakeWorkers(embed_fails=True), "q", "other")
    assert "embedding the query failed" in caplog.text
