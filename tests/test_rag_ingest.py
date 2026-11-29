import hashlib
from pathlib import Path

import pytest

from badminton_bot import cloudflare
from badminton_bot.rag import ingest as ingest_mod
from badminton_bot.rag.ingest import ingest

FIXTURES = Path(__file__).parent / "fixtures"
RULES = (FIXTURES / "rules_sample.md").read_bytes()
PLAIN = (FIXTURES / "plain_sample.txt").read_bytes()
STRUCTURED = {"kind": "structured", "title": "BWF Laws", "language": "en", "topics": ["service"]}
PLAIN_INFO = {"kind": "plain", "title": "Guide", "language": "en", "topics": ["training"]}


class FakeDb:
    def __init__(self):
        self.shas: set[str] = set()
        self.docs: dict[str, tuple[dict, list[dict]]] = {}
        self.replace_calls = 0

    async def document_exists(self, sha):
        return sha in self.shas

    async def replace_document(self, doc, chunks, replaces=None):
        self.replace_calls += 1
        for name in (doc["name"], replaces):
            old = self.docs.pop(name, None)
            if old:
                self.shas.discard(old[0]["sha256"])
        self.docs[doc["name"]] = (doc, chunks)
        self.shas.add(doc["sha256"])
        return len(self.docs)


class FakeWorkers:
    """chat_json: the analyse call gets `info`; other calls are answered by `respond`."""

    def __init__(self, info, respond=None, fail_chat=False, fail_embed=False):
        self.info, self.respond = info, respond
        self.fail_chat, self.fail_embed = fail_chat, fail_embed
        self.prompts: list[str] = []

    async def chat_json(self, prompt):
        self.prompts.append(prompt)
        if self.fail_chat:
            raise cloudflare.CloudflareError("chat down")
        if prompt.startswith("Classify"):
            return self.info
        if self.respond:
            return self.respond(prompt)
        return {"contexts": []}

    async def embed_documents(self, texts):
        self.embedded = texts
        if self.fail_embed:
            raise cloudflare.CloudflareError("embed down")
        # deterministic: sentences mentioning nutrition point elsewhere from the rest
        return [[0.0, 1.0] if "arbohydrate" in t or "Nutrition" in t else [1.0, 0.0] for t in texts]


def contexts_for_count(prompt):
    n = int(prompt.split("with exactly ")[1].split(" entries")[0])
    return {"contexts": [f"ctx {i}" for i in range(n)]}


async def run(name, data, db, workers, puts=None, replaces=None):
    puts = [] if puts is None else puts
    summary = await ingest(
        name,
        data,
        db=db,
        workers=workers,
        put_original=lambda k, b: puts.append((k, b)),
        replaces=replaces,
    )
    return summary, puts


async def test_structured_doc_gets_sections_and_contexts():
    db, workers = FakeDb(), FakeWorkers(STRUCTURED, contexts_for_count)
    summary, _ = await run("laws.md", RULES, db, workers)
    doc, chunks = db.docs["laws.md"]
    assert (summary.status, summary.kind, summary.title) == ("ingested", "structured", "BWF Laws")
    assert summary.chunks == len(chunks) == 3
    assert doc["kind"] == "structured" and doc["topics"] == ["service"]
    sections = [c["section"] for c in chunks]
    assert sections == ["Laws of Badminton", "9. Service", "10. Faults"]  # packed per chapter
    assert all(c["context"] and c["context"].startswith("ctx") for c in chunks)
    assert [c["ord"] for c in chunks] == list(range(len(chunks)))
    assert all(c["embed_model"] == cloudflare.EMBED_MODEL for c in chunks)
    # navigation metadata travels with each chunk into the embedding and the contexts prompt
    assert all(t.startswith("BWF Laws > ") for t in workers.embedded)
    assert all("Document: BWF Laws" in p for p in workers.prompts if "with exactly" in p)


async def test_plain_doc_semantic_chunks_without_context():
    db, workers = FakeDb(), FakeWorkers(PLAIN_INFO)
    summary, _ = await run("guide.txt", PLAIN, db, workers)
    _, chunks = db.docs["guide.txt"]
    assert summary.kind == "plain"
    assert len(chunks) >= 2
    assert all(c["context"] is None and c["section"] is None for c in chunks)
    assert any("Nutrition" in c["text"] for c in chunks)
    assert len(workers.prompts) == 1  # analyse only: no outline, no contexts


async def test_duplicate_sha_skips_everything():
    db = FakeDb()
    db.shas.add(hashlib.sha256(PLAIN).hexdigest())
    workers = FakeWorkers(PLAIN_INFO)
    summary, puts = await run("guide.txt", PLAIN, db, workers)
    assert summary.status == "duplicate"
    assert puts == [] and db.replace_calls == 0 and workers.prompts == []


async def test_same_name_replaces():
    db = FakeDb()
    await run("guide.txt", PLAIN, db, FakeWorkers(PLAIN_INFO))
    edited = PLAIN + b"\nA new closing paragraph about stringing rackets at the right tension.\n"
    summary, _ = await run("guide.txt", edited, db, FakeWorkers(PLAIN_INFO))
    assert summary.status == "ingested"
    assert list(db.docs) == ["guide.txt"]
    assert db.docs["guide.txt"][0]["sha256"] == hashlib.sha256(edited).hexdigest()
    assert any("stringing" in c["text"] for c in db.docs["guide.txt"][1])


async def test_invalid_kind_falls_back_to_heuristic():
    db = FakeDb()
    await run("laws.md", RULES, db, FakeWorkers({"kind": "weird"}, contexts_for_count))
    doc, _ = db.docs["laws.md"]
    assert doc["kind"] == "structured"  # headings + numbered >= 5
    assert doc["title"] == "laws"  # missing title -> file stem
    await run("guide.txt", PLAIN, db, FakeWorkers({"kind": "weird"}))
    assert db.docs["guide.txt"][0]["kind"] == "plain"


async def test_chat_failure_writes_nothing():
    db = FakeDb()
    with pytest.raises(cloudflare.CloudflareError):
        await run("laws.md", RULES, db, FakeWorkers(STRUCTURED, fail_chat=True))
    assert db.replace_calls == 0


async def test_context_count_mismatch_leaves_contexts_empty():
    db = FakeDb()
    await run("laws.md", RULES, db, FakeWorkers(STRUCTURED, lambda p: {"contexts": ["x"] * 99}))
    chunks = db.docs["laws.md"][1]
    assert chunks and all(c["context"] is None for c in chunks)


async def test_embedding_failure_writes_nothing():
    db = FakeDb()
    with pytest.raises(cloudflare.CloudflareError):
        await run(
            "laws.md", RULES, db, FakeWorkers(STRUCTURED, contexts_for_count, fail_embed=True)
        )
    assert db.replace_calls == 0


async def test_original_stored_under_sha_key():
    db = FakeDb()
    _, puts = await run("laws.md", RULES, db, FakeWorkers(STRUCTURED, contexts_for_count))
    sha = hashlib.sha256(RULES).hexdigest()
    assert puts == [(f"originals/{sha}/laws.md", RULES)]
    assert db.docs["laws.md"][0]["s3_key"] == f"originals/{sha}/laws.md"


async def test_chat_failure_stores_no_original():
    puts = []
    with pytest.raises(cloudflare.CloudflareError):
        await run("laws.md", RULES, FakeDb(), FakeWorkers(STRUCTURED, fail_chat=True), puts)
    assert puts == []


HEADINGS = "# Laws\n\n## Service\n\n### Correct service\n\n"
LONG = (HEADINGS + "\n\n".join("Clause text. " * 120 for _ in range(12))).encode()


def contexts_mismatch_in_first_batch(prompt):
    n = int(prompt.split("with exactly ")[1].split(" entries")[0])
    return {"contexts": ["x"] * 99} if "[0] " in prompt and n == 10 else contexts_for_count(prompt)


async def test_contexts_are_batched_and_a_bad_batch_only_loses_its_own():
    db = FakeDb()
    workers = FakeWorkers(STRUCTURED, contexts_mismatch_in_first_batch)
    await run("laws.md", LONG, db, workers)
    chunks = db.docs["laws.md"][1]
    calls = [p for p in workers.prompts if "with exactly" in p]
    assert len(chunks) == 12 and len(calls) == 2
    assert [c["context"] is None for c in chunks] == [True] * 10 + [False] * 2


async def test_llm_does_the_chat_workers_only_embed():
    db, workers = FakeDb(), FakeWorkers(STRUCTURED, contexts_for_count, fail_chat=True)
    llm = FakeWorkers(STRUCTURED, contexts_for_count)
    summary = await ingest(
        "laws.md", RULES, db=db, workers=workers, put_original=lambda k, b: None, llm=llm
    )
    assert summary.status == "ingested" and workers.prompts == [] and llm.prompts
    assert workers.embedded  # embeddings still come from Workers AI


async def test_contexts_prompt_carries_the_document_outline():
    db, workers = FakeDb(), FakeWorkers(STRUCTURED, contexts_for_count)
    await run("laws.md", RULES, db, workers)
    calls = [p for p in workers.prompts if "with exactly" in p]
    assert calls and all("Outline: Laws of Badminton; 9. Service; 10. Faults" in p for p in calls)


def test_sample_takes_start_middles_and_end():
    text = "".join(f"<{i:05d}>" for i in range(5000))  # 35,000 chars, every 7 chars a marker
    s = ingest_mod._sample(text)
    parts = s.split("\n[...]\n")
    assert len(parts) == 5 and parts[0] == text[:1500] and parts[-1] == text[-500:]
    assert [len(p) for p in parts[1:-1]] == [800, 800, 800]
    assert ingest_mod._sample(s[:100]) == s[:100]  # short documents go whole


async def test_replaces_drops_the_old_name_when_the_new_file_is_named_differently():
    db = FakeDb()
    await run("laws-v1.md", RULES, db, FakeWorkers(STRUCTURED, contexts_for_count))
    await run(
        "laws-v2.md",
        RULES + b" Extra.",
        db,
        FakeWorkers(STRUCTURED, contexts_for_count),
        replaces="laws-v1.md",
    )
    assert list(db.docs) == ["laws-v2.md"]


async def test_without_replaces_a_renamed_file_is_a_second_document():
    db = FakeDb()
    await run("laws-v1.md", RULES, db, FakeWorkers(STRUCTURED, contexts_for_count))
    await run("laws-v2.md", RULES + b" Extra.", db, FakeWorkers(STRUCTURED, contexts_for_count))
    assert sorted(db.docs) == ["laws-v1.md", "laws-v2.md"]
