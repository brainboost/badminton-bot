# Review notes: RAG design (`2026-11-01-rag-design.md`)

Reviewed 2026-11-01 against the spec, the research notes (`research/2026-11-01-rag-stack.md`),
and the plan (`plans/2026-11-01-rag.md`). Every external claim I could check was verified
against primary sources (Cloudflare catalog/model pages, Lakebase/Databricks docs, Neon pricing,
Qwen model card) — see §5.

**Verdict: approve with changes.** The turning-point decisions (Neon over a vector DB,
Cloudflare models, hybrid + rerank, eval-never-blocks) hold up. One finding (P1-1) is a
correctness bug in waiting; three others should shape the spec before implementation.

---

## 1. Load-bearing claims — verification results

| Claim in spec/research | Status | Note |
|---|---|---|
| `@cf/qwen/qwen3-embedding-0.6b` exists, 1024 dims | ✅ | In the Workers AI catalog; 1024 is the Qwen3-0.6B default (MRL 32–1024); cosine is the right metric |
| `@cf/baai/bge-reranker-base` returns raw scores → sigmoid | ✅ | Confirmed on the model page; response refers to context array indexes (plan's id-alignment is needed) |
| Clef/Clef-flash exists, score mode | ✅ | `clef` 27B, `clef-flash` 9B, `clef-omni` 30B MoE (Oct 2026). Score questions take ordered `criteria` and return a probability-weighted 0–1; no output-token billing |
| Clef pricing fits free tier | ✅ | clef-flash ≈ 3,455 neurons/M input tokens → ~2.9M input tokens/day free. A judge call (~3–4k tokens) ≈ 12 neurons |
| Embeddings ~1,075 neurons/M tokens | ✅ | ~9.3M tokens/day free |
| `lakebase_text` / `lakebase_bm25` on Neon, `<@>` negative scores, sort ascending | ✅ | Confirmed verbatim in Lakebase docs — **but the docs add constraints the spec misses (P1-1)** |
| Neon free: 1 GB/project, 100 CU-hours/month | ✅ | Matches current plans page |
| `@cf/google/gemma-4-26b-a4b-it` (plan's ingest chat model) | ✅ | In catalog |
| Clef language coverage (EN/PL/RU answers vs EN evidence) | ⚠️ **Unverified** | Nothing public states multilingual support — see P1-3 |
| Gemini free tier barred for EEA-facing apps | not re-checked | Consistent with known Gemini API terms; immaterial to the outcome |
| Workers AI trains on inputs / data governance for user questions | ⚠️ not checked | Worth one line of confirmation before user questions flow to the judge (P3-9) |

The research doc itself flagged the right things as *unverified*; two of them (Clef as judge,
Clef languages) remain the weakest links in the design and drive findings P1-3/P2-6.

---

## 2. Findings

### P1-1 — BM25 corpus statistics: the index is created on an empty table and ingest never VACUUMs

The Lakebase docs are explicit: *"BM25 computes corpus-wide statistics at index build time, not
incrementally, so the index must be created on a populated table"* and statistics are *"updated
by VACUUM"*; after bulk loads, *"run VACUUM manually"*.

The design (§5.3) creates `lakebase_bm25` in migration `003` — on an empty `chunks` table — and
the ingest pipeline (§5.2 step 6) writes chunks in one transaction with no VACUUM or REINDEX.
Consequences:

- From first deploy until the first VACUUM, BM25 ranks against an empty-corpus IDF — the BM25
  half of hybrid retrieval is silently wrong or degenerate.
- Every re-ingest (same-name replace cascades deletes, then inserts) leaves statistics stale
  until something vacuums; dead index entries linger meanwhile.
- Databricks specifically recommends `autovacuum_vacuum_insert_scale_factor = 0` for tables
  dedicated to text search — exactly what `chunks` is.

**Fix (small):** end `rag/ingest.py` with `VACUUM ANALYZE chunks;` (or `REINDEX`), set the
autovacuum storage parameter in the migration, and add an integration test that ingests two
documents and asserts BM25 ordering *without* a manual vacuum between ingest and query. Also
decide `default_limit` (index param or session GUC — default 1000; 20 is what retrieval wants).

### P1-2 — Query-side embedding ignores Qwen3's instruction asymmetry

Qwen3-Embedding is an instruction-asymmetric retriever: queries should carry a one-sentence
task instruction ("Instruct: … Query: …"), documents should not. The Qwen card quantifies the
loss at ~1–5% retrieval when the instruction is skipped. Cloudflare's endpoint supports this
directly: a `queries` parameter with an `instruction` field (default: the web-search passage
instruction), separate from `documents`/`text`.

The design embeds `context + text` per chunk (correct, document side clean — this is Anthropic's
contextual retrieval pattern) but "Embed the query" (§5.4) and the plan's single generic
`Workers.embed(texts)` (Task 1) blur query vs document encoding. A 0.6B model gives up little
headroom; don't spend 1–5% of it on a formatting detail.

**Fix:** two methods — `embed_documents(texts)` (plain) and `embed_queries(texts, instruction)`
using the `queries` field; instruction in English regardless of query language (per the card).
Also filter or warn at retrieval time when `chunks.embed_model` ≠ the configured model, so a
partial re-embed can't silently mix vector spaces (the column exists for exactly this and is
never read).

### P1-3 — The judge must compare PL/RU answers against EN evidence; Clef's language coverage is unpublished

Users write EN/PL/RU; sources are EN; the answering model replies in the user's language. So
Clef-flash judges groundedness/answer relevance **cross-lingually on most turns**. Nothing in
Cloudflare's materials states Clef's language coverage (its marketing is about decision
quality/format, not languages). If it's English-leaning, groundedness scores for Polish and
Russian answers are noise — and in `feedback` mode noise triggers rewrites and low-confidence
footers, i.e. the flagship feature misfires on 2/3 of the traffic.

The spec's own risk list says "Clef as a judge is unbenchmarked … log mode first", but log mode
only shows score *distributions*; without ground truth you can't tell a miscalibrated judge from
a genuinely bad answer.

**Fix:** before enabling `feedback`, hand-label ~30–50 turns (mix EN/PL/RU answers, some
deliberately ungrounded) and measure agreement with Clef per language. Cheap, one-off, and it
doubles as threshold calibration (P1-4). If PL/RU agreement is poor, options: judge only the
`rules` topic in English, or ask the answering agent for a parallel EN summary of its own answer
and judge that (one extra cheap call, keeps user text out of the judge input).

### P1-4 — Reranker sigmoid as "context relevance" with a fixed 0.5 gate: uncalibrated across queries

Two distinct issues compounded:

1. **The triad's context leg** (§5.5: "mean relevance of the chunks returned") is the mean of
   bge-reranker-base sigmoid scores. Cross-encoder sigmoids are *not* calibrated probabilities
   and vary with query hardness/length: short technical queries ("service fault 9.1.2") can score
   low across the board even when the right chunk was found; verbose queries inflate scores.
2. **The "nothing relevant" gate** (§5.4) fires when every relevance < 0.5 — a fixed absolute
   threshold on those same scores. A miscalibrated query type would systematically tell the model
   the KB has nothing, which for `rules` questions forces "the club's documents don't cover it"
   even when they do.

Also, bge-reranker-base (2023, ~110M) is English/Chinese-focused and dated — fine here since
queries are English, but it's the weakest reranker available; acceptable on this budget, just
don't expect calibrated numbers.

**Fix:** calibrate on the golden set (P2-7): pick the gate at max-F1 over labeled (query, chunk)
pairs rather than 0.5 by fiat; additionally make the gate *relative* — e.g. fail only when
top-score < gate AND top-to-second score gap is small — or normalize scores per query
(softmax over the 20 candidates) before thresholding. Store the raw top-score alongside the
mean in `rag_evals` so calibration can be redone from logs.

### P2-5 — Feedback mode can blow the 300 s Lambda budget

The worker is `timeout=300` with a comment "up to 4 models × 60 s LLM timeout" — the existing
FallbackModel path can already consume ~240 s worst case. `feedback` mode adds, serially:
judge call → (if low) a full agent re-run (which may itself burn the fallback chain and call
`search_knowledge` again) → second judge → reply. Worst case comfortably exceeds 300 s, and the
async-invoked worker is not retried — the user gets silence.

**Fix:** pass a deadline into the eval path: if elapsed > ~60–90 s at judge time, downgrade to
`log`-mode behavior for that turn (row with `status='skipped'` and a reason); never let the
rewrite path start inside the last ~120 s. One unit test with a slow fake agent.

### P2-6 — Score-only critique makes the rewrite prompt nearly content-free

Clef returns numbers only, so the feedback instruction becomes "your draft scored 0.4 on
groundedness; rewrite using only the sources" — no *where* it failed. The spec already noticed
this ("reason is templated"), but Clef's own API offers a cheap upgrade: up to 64 typed
questions per call, including boolean (`noul`) and `choice` questions. In the same judge call
you can ask, per chunk: "does the answer use this chunk?" and "does the answer state facts
absent from all provided chunks?" — the per-chunk used/unused pattern and the
unsupported-additions flag give the rewrite something concrete to act on ("chunks 2 and 4 are
unused; unsupported additions: yes"), still with zero output tokens.

**Fix:** extend the judge schema with 2–3 boolean/choice questions; template the rewrite
critique from those instead of bare numbers.

### P2-7 — No ground truth anywhere: challenge one non-goal

"Retrieval quality work … eval datasets" is a non-goal, and the live triad can't detect the
failure modes that matter most (chunker regression, rule-number lookup broken, a model swap
quietly worsening recall) — a judge scoring a well-written answer off bad chunks looks
*grounded* precisely when retrieval found the wrong-but-plausible chunk. The n8n repo already
has the raw material: `use-cases.md` and `evals.md` QA cases (per CLAUDE.md).

**Fix:** 30–50 questions with expected chunk/section ids, run by a script against the live DB,
reporting recall@5 and MRR. No LLM needed, no cost, catches regressions on every re-ingest and
re-embed, and supplies the calibration data for P1-3/P1-4. An afternoon of work that the
"tune later" stance silently depends on.

### P2-8 — tsvector design loses field weights and may mangle rule numbers

The concatenated tsv (title + section + context + text, §5.3) means BM25 can't weight a match
in `section` (e.g. "9. Service") above one in body text — no `setweight` lanes in one vector.
More importantly, the spec motivates BM25 with "exact words, **rule numbers**, names", but the
`english` text-search config's parser does not obviously preserve `9.1.2` as a single
searchable token (the default parser splits version-like numbers unpredictably), and stemming
does nothing useful for identifiers. This is the primary BM25 use case; verify it before
freezing the schema.

**Fix:** integration test: ingest the Laws, query `9.1.2` and "Law 9", assert the right chunk
tops BM25. If tokenization fails, options: a second tsv with `simple` config (or
`lakebase_tokenizer` whole-word tokenization) over just `section`, or keeping the dotted number
verbatim in `context` text. `to_bm25query()` also takes the index by name — pin it in one place
so a rename doesn't break the hybrid SQL at runtime.

### P2-9 — Near-duplicate chunks can crowd out the top-5

Two files covering the same laws (or a re-ingest under a new name — different sha256, same
content) produce parallel chunks; RRF dedups by chunk id only, so the user-visible top-5 can be
five copies of one paragraph. **Fix:** after reranking, keep at most one chunk per
`(document_id, section)` (or per normalized text hash) before cutting to 5.

### P3 — smaller notes

1. **tsv set by app on insert** — invariant spread across code paths; a BEFORE INSERT trigger
   (or a single writer function) keeps it honest when the re-embed script lands.
2. **`chunks(document_id)` index** — Postgres doesn't auto-index FK referencing columns;
   cascade deletes seq-scan. Trivial scale, one line in the migration.
3. **S3 orphans** — same-name replace keeps the old sha256 object forever (retained bucket).
   Acceptable; note it in the runbook or delete `originals/<old sha>` on replace.
4. **Empty-result context relevance** — when the gate says "nothing relevant", the stored mean
   is the mean of garbage; store NULL for that leg (status `low` already tells the story).
5. **Scanned/image-heavy PDFs** — BWF documents are diagram-heavy; pypdf drops figures, so
   answers may reference "Diagram T" with nothing behind it, and scanned PDFs hard-fail (by
   design). Fine as a non-goal; worth one line in the KB description for the maintainer.
6. **Multilingual claim in §5.7** — only the footer is localized; good. Keep it that way.
7. **freellmpool fallback for ingestion** (§3) — sends the *knowledge base documents* to
   unknown keyless providers. Club-internal rules/regulations going to arbitrary endpoints is a
   different exposure than chat text; consider restricting the fallback to non-sensitive kinds
   (`plain`/technique docs) or dropping it.
8. **`rag_eval` cold-start visibility** — a mode change taking effect "next cold start" is
   accepted; fine, but log the active mode once at startup so a stale mode is diagnosable.
9. **Data governance** — user question + answer now flow to Cloudflare for judging; confirm
   Workers AI's no-training stance covers score-mode inputs, and that this is within the
   existing consent framing (consent currently covers chat memory).

---

## 3. Decisions that hold up (no change)

- **Neon over a dedicated vector DB.** One datastore, one transaction for replace-and-chunks,
  no idle-suspension (Qdrant Cloud free suspends after a week and deletes after four), free tier
  comfortably sized (9.5 MB used; even 5k chunks ≈ 4 KB vectors each ≈ 20 MB + text). The
  anti-goal about home machines was the right instinct. lakebase is young (0.1.x) but is now the
  *supported* path on Neon — pg_search is gone — so there's no safer alternative there.
- **Hybrid BM25 + vector, RRF k=60, rerank top-20 → top-5.** Standard shape; candidates/k are
  reasonable defaults. The one caveat (from the search-quality playbook): with an
  instruction-tuned embedder (P1-2) verify pure-vector quality *first* — hybrid search can mask
  a broken embedder and adds diagnosis surface.
- **Contextual chunk prefixes** (context + text embedded, context in the tsv) — matches
  Anthropic's contextual-retrieval results; a good import from the n8n workflow.
- **bge-reranker-base as the budget reranker** — right call on this budget; the objection is
  only to treating its sigmoid as a calibrated 0–1 (P1-4).
- **Clef-flash as a *scoring* judge** — the API genuinely fits (typed questions, ordered
  criteria, probability-weighted 0–1, no output billing, ~12 neurons/call). The objections are
  empirical, not architectural (P1-3, P2-6).
- **Eval never blocks the answer; judge failure = skipped** — correct failure politics.
- **Manual local ingestion, S3 originals by hash, same-name replace semantics** — simple and
  fits a maintainer-run workflow; orphan handling is a nit (P3-3).
- **Storing `embed_model` per chunk** — right future-proofing for the multimodal switch; just
  read it back at retrieval (P1-2).
- **No eval framework dependency** (Ragas/TruLens/etc.) — agree; one `httpx` call returning
  typed scores is the right size for a Lambda zip.

## 4. Free-tier budget (sanity check)

10,000 neurons/day, resets 00:00 UTC, hard-fails past it:

| Call | Neurons each | ~100 retrieved turns/day |
|---|---|---|
| Query embed (~100 tok @ 1,075/M) | ~0.1 | ~11 |
| Rerank (20 × ~500 tok @ ~283/M) | ~3 | ~283 |
| Clef judge (~3.5k tok @ 3,455/M) | ~12 | ~1,210 |
| Rewrite re-run + re-judge (minority) | ~50–100 | ~1,000 |

≈ 2.5k neurons/day at 100 retrieved turns — comfortable. The real consumer is **ingestion**
(embed ~9.3M tokens/day free, but gemma-4-26b section-context calls at LLM rates): the spec's
"big ingest starves evals, run at night" stands, and the plan should cap ingest LLM usage or
sequence it after checking remaining-day neurons.

## 5. Sources

- [Workers AI models catalog](https://developers.cloudflare.com/workers-ai/models/) — qwen3-embedding-0.6b, bge-reranker-base, clef/clef-flash/clef-omni, gemma-4-26b-a4b-it all listed
- [clef-flash model page](https://developers.cloudflare.com/workers-ai/models/clef-flash/) — score mode, criteria levels, 24,576-token context, $0.038/M input
- [qwen3-embedding-0.6b model page](https://developers.cloudflare.com/workers-ai/models/qwen3-embedding-0.6b/) — `queries` + `instruction` parameter, 8,192-token inputs
- [bge-reranker-base model page](https://developers.cloudflare.com/workers-ai/models/bge-reranker-base/) — raw scores, sigmoid mapping, context-index alignment
- [Workers AI pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/) — 10,000 neurons/day free; clef-flash 3,455 neurons/M input; embeddings 1,075/M
- [Qwen3-Embedding-0.6B model card](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) — instruction asymmetry (1–5% loss without), MRL 32–1024, cosine, 100+ languages
- [lakebase_text reference](https://learn.microsoft.com/en-us/azure/databricks/oltp/projects/lakebase-text) — `<@>` negative ascending scores, **build-on-populated-table / VACUUM statistics**, autovacuum tuning, GUCs
- [Neon plans](https://neon.com/docs/introduction/plans) — free: 1 GB/project, 100 CU-hours/month
- [Cloudflare Clef announcement coverage](https://blog.cloudflare.com/clef-decision-models) — decision models, open weights (language coverage unstated)
