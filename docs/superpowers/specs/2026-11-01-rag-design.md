# RAG knowledge base with live evaluation — design

Date: 2026-11-01. Status: approved with review changes (`2026-11-01-rag-design-review.md`); not implemented (branch `rag`).
Research behind the choices: `docs/superpowers/research/2026-11-01-rag-stack.md`.

## 1. Intent

The chat assistant answers badminton questions (rules, BWF regulations, technique, equipment)
from a knowledge base the maintainer fills with a local ingestion script, instead of from the
model's memory. It replaces the n8n QA agent's Qdrant tool.

Two things matter more than retrieval quality, which we tune later:

- **Every answer that used the knowledge base is evaluated live** with the RAG triad (context
  relevance, groundedness, answer relevance), and the scores are *fed back to the model*, so it
  hedges or rewrites when its sources are weak. They are not only logged.
- **Ingestion adapts to the document**: plain text gets semantic chunking; structured documents
  (numbered rules, sections, tables) get LLM-assisted structural chunking plus metadata and a
  short per-chunk context, like the n8n "Semantic Splitter with Context".

## 2. Goals, non-goals, anti-goals

Goals
- A local ingestion script (manual task): PDF, DOCX, MD, TXT, no size limit.
- Hybrid retrieval: BM25 (exact words, rule numbers, names) and vector search, fused by rank,
  then reranked.
- RAG triad on every turn that retrieved; a global switch `off | log | feedback`.
- Everything on free tiers; the only new paid item is an S3 bucket costing pennies.
- A later switch to a multimodal embedding model must be possible without re-chunking.

Non-goals (now)
- Images: text only. No captioning, no image embeddings, no images in replies.
- Ingestion from Telegram (`/ingest`), and doc management in the bot (`/docs`, delete).
  Ingestion is a manual task for now. A same-name re-ingest replaces; anything else
  via SQL or a script.
- Other QA tools from n8n (web search, Wikipedia, calculator).
- Retrieval quality work (query expansion, tuning k and thresholds). Exception, from the review:
  a small reference question set with a recall script (§5.8), the ground truth for regressions
  and for calibrating the judge.
- Migrating n8n's Qdrant vectors. The base is refilled from source files.

Anti-goals
- Bot users able to change what every user is told.
- Evaluation blocking or breaking an answer. A failed or exhausted judge means "skipped",
  never "no answer".
- Storing users' questions or answers for evaluation. Consent covers chat memory only.
- A knowledge base that goes down when someone's home machine sleeps (why not local Qdrant).

## 3. Decided with the user

| Topic | Decision |
|---|---|
| Ingestion | Manual: `scripts/ingest.py` run locally by the maintainer. No `/ingest` command, no ingest Lambda (dropped after the first draft). Same filename replaces the old version. |
| Retrieval | On demand: a `search_knowledge` tool the agent calls (the n8n way), query in English. |
| Evals when | On every agent run that called `search_knowledge` at least once; never otherwise. |
| Evals in context | Before generation: per-chunk relevance in the tool result. After: judge; in `feedback` mode one rewrite with the critique, then a confidence footer if still low. |
| Switch | Global SSM parameter `rag_eval` = `off` / `log` / `feedback`. |
| Eval storage | Scores, chunk ids, models, latency, status. No question or answer text, no user id. |
| Languages | Docs mostly EN; users EN/PL/RU. The model writes tool queries in English. |
| Multimodal | Text only now. Chunks keep their text and embedding model name, so a re-embed script can switch models later. |
| Store | Neon (same database), not local Qdrant. |
| Embeddings | Cloudflare Workers AI `@cf/qwen/qwen3-embedding-0.6b`, 1024 dims (free daily allowance). |
| Reranker | Cloudflare Workers AI `@cf/baai/bge-reranker-base`. Its score is also the context-relevance leg. (My call; user delegated.) |
| Judge | Cloudflare Clef-flash in score mode: one call scores groundedness and answer relevance. |
| Ingestion LLM | A Cloudflare Workers AI instruct model, batched per section. No fallback: club documents don't go to unknown keyless providers; the script fails and is re-run. Not OpenRouter (50 requests/day). |
| Originals | Kept in a new S3 bucket in the CDK stack, keyed by content hash. |
| Plain vs structured | Heuristic plus one LLM call on the document start (§5.2). |
| Low confidence UI | Localized footer, `feedback` mode only. |
| Answer policy | Rules/regulations: must search; weak sources → say so, mark anything added as "not from the club's documents"; `feedback` rewrites answers that contradict the sources. Technique/equipment/general: search when useful; nothing relevant → may answer from memory, saying it's general knowledge; rewritten only for low answer relevance, not groundedness. Turns without a search are not evaluated. |
| Judge reason | Clef returns no text. The rewrite critique is built from the scores and per-chunk yes/no answers; nothing of it is stored. |
| Data governance | The judge sees question, sources, answer in transit only, like the answering providers already do. `rag_evals` stores no text. |
| Cloudflare | User's existing account. Token and account id in SSM, created via Cloudflare tools. |

## 4. Facts the design rests on

- Neon project: Postgres 18.6. Available, not yet installed: `vector` 0.8.6,
  `lakebase_text` 0.1.3 (BM25 index over `tsvector`, `<@>` operator, negative scores, sort
  ascending), `lakebase_tokenizer` 0.2.0, `lakebase_vector` 1.1.2, `pg_trgm`, `unaccent`.
  The database is 9.5 MB of the 1 GB free.
- ParadeDB `pg_search` is listed but retired on Neon (Sep 2026). Don't use it.
- Gemini's free tier is barred for EEA-facing apps. NVIDIA Nemotron embeddings are trial credits
  only. Hence Cloudflare.
- Free OpenRouter chat models: 50 requests/day account-wide, so nothing in RAG uses them except
  the existing answering agent.

## 5. How it works

### 5.1 Ingest script

`uv run scripts/ingest.py FILE... --profile <aws-profile>`
- Loads config (database URL, Cloudflare credentials) from SSM and the bucket name from the
  stack output, through the profile.
- Runs `ingest(name, data)` per file and prints its summary or the failure reason; one failed
  file doesn't stop the rest.

### 5.2 Ingest pipeline (`rag/ingest.py`)

1. **Store original**: sha256 of the bytes.
   - Same hash already ingested: report "already in the base", skip.
   - Otherwise put the file to S3 at `originals/<sha256>/<file_name>`.
2. **Extract text** to a light markdown-ish form keeping page numbers:
   - PDF: `pypdf`.
   - DOCX: `python-docx`, headings become `#`, tables become markdown tables.
   - MD/TXT: as is.
   - A PDF with no extractable text (scanned) fails with a clear message.
3. **Analyse**:
   - Heuristic counts: markdown/DOCX headings, numbered clauses (`^\d+(\.\d+)+`), tables.
   - One LLM call on the first ~3k characters plus those counts returns
     `{kind: plain|structured, title, language, topics[]}`.
4. **Chunk**:
   - **Structured**:
     - Section boundaries come from headings when present. Otherwise the LLM gets numbered
       lines in windows and returns `[{line, title, level}]`.
     - Split by section; sections under the minimum size merge into the next one (keeping the
       next one's path); sections over the size cap are split further at sentence/paragraph
       boundaries.
     - One LLM call per section (batches of 10 chunks) writes a 1–2 sentence context for each
       of its chunks (what it covers, how it fits the document).
     - Each chunk gets `section` (path like `Laws > 9. Service`), `page`, and `context`.
   - **Plain**:
     - Split into sentences and embed them.
     - Cut where the cosine similarity of neighbouring sentences drops (percentile breakpoint),
       within min/max size.
     - No per-chunk LLM context.
5. **Embed**: `context + text` per chunk, batched, Cloudflare `qwen3-embedding-0.6b` as
   documents (no instruction). Queries are embedded with an English task instruction (Qwen3
   is instruction-asymmetric).
6. **Write**, one transaction: replace any document with the same `name` (cascade deletes its
   chunks), insert document and chunks.
7. **Summary**: title, kind, chunk count, seconds. On failure a short reason. Nothing partial
   is written.
8. **Refresh BM25 statistics**: `VACUUM ANALYZE chunks` after the script's last file.
   `lakebase_bm25` computes corpus statistics at index build and updates them only by VACUUM.

Sizes, breakpoint percentile, and window sizes are builder's choice. n8n used 50–500 tokens.

### 5.3 Schema (`migrations/003_rag.sql`, idempotent like the others)

```
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS lakebase_text;

documents(id, name UNIQUE, sha256 UNIQUE, s3_key, kind, title, language, topics TEXT[],
          chunks INT, created TIMESTAMPTZ)
chunks(id, document_id → documents ON DELETE CASCADE, ord, text, context, section, page,
       tsv TSVECTOR (set on insert: english config over document title + section + context
                     + text; not a generated column, since the title lives in documents),
       embedding VECTOR(1024), embed_model TEXT)
  + lakebase_bm25 index on tsv WITH (default_limit = 20), HNSW (cosine) on embedding,
    btree on document_id; autovacuum_vacuum_insert_scale_factor = 0 (Lakebase advice)
rag_evals(id, created, chunk_ids BIGINT[], context_relevance REAL, groundedness REAL,
          answer_relevance REAL, top_relevance REAL, retried BOOL,
          status TEXT  -- ok | low | skipped
          answer_model TEXT, judge_model TEXT, latency_ms INT)
```

`top_relevance` (best reranker score) is kept so the context threshold can be recalibrated
from logs. `context_relevance` is NULL when nothing passed the threshold. `rag_evals` rows older than 90 days are deleted by the refresh
job's existing cleanup step (my call).

### 5.4 Retrieval (`search_knowledge` tool)

- Tool description: badminton rules, regulations, technique, equipment; query in English.
- Steps:
  1. Embed the query (with instruction).
  2. One SQL query: top 20 by BM25 and top 20 by cosine, fused with reciprocal rank fusion
     (k=60), top 20 overall. Only chunks whose `embed_model` is the current model take part in
     the vector list.
  3. Rerank those with `bge-reranker-base`. Score (already 0–1 from the API) → `relevance`. Keep the
     top 5, at most one chunk per (document, section) (chunks without a section count singly), so copies don't crowd the list.
- Tool result for the model, per chunk: `[relevance 0.82] <title> › <section> (p. 12)\n<text>`.
  When every relevance is below the context threshold the hits are still returned, headed
  "low relevance: these may not answer the question" (the reranker's scores are not calibrated,
  so hiding them could tell the model the documents are silent when they aren't). The model then
  follows the answer policy (§3). An empty result says the knowledge base has nothing.
- Agent instructions: always search for rules/regulations questions; search for technique,
  equipment, and the like when it helps. The judge is told which kind the question was
  (the agent states it in the tool call as `topic: rules|other`), so `feedback` mode can apply
  groundedness only to `rules`.
- Degradation:
  - Embedding call fails: BM25 only.
  - Reranker fails: fused order, relevance unknown, triad context leg `null`.
- Every call records `(query, chunks, relevances)` in `ChatDeps.retrievals` for the evaluator.

### 5.5 Live evaluation

After `agent.run`, if `deps.retrievals` is non-empty and `rag_eval != off`:

- **Context relevance**: mean relevance of the chunks returned (no extra call); NULL when none
  passed the threshold.
- **Judge** (Clef-flash, one call): question, the returned chunks, the answer →
  `groundedness`, `answer_relevance` (0–1), plus yes/no questions: per source "does the answer
  use it?" and "does the answer state facts that are in none of the sources?". Clef returns no
  text, so the rewrite critique is templated from these ("sources 2 and 4 unused; unsupported
  additions: yes").
- **`log` mode**: reply first, then judge and write the `rag_evals` row.
- **`feedback` mode**: judge before replying.
  - Answer relevance below threshold, or groundedness below threshold on a `rules` turn: re-run
    the agent once with the critique added as an instruction ("your draft scored X; rewrite using only the
    sources, or say what the sources don't cover"). The re-run's own message history plus the
    draft is enough. Judge the rewrite.
  - Still low: send it with the `rag_low_confidence` footer.
  - Write one `rag_evals` row with `retried`.
- **Judge errors or quota**: `status = skipped`, answer sent unchanged.
- **Deadline**: the worker has 300 s and the fallback chain alone can take ~240 s. If the turn
  has used more than 90 s when the judge would run, `feedback` behaves like `log` for that turn
  (no rewrite). The rewrite and its judge must finish by 240 s into the turn; past that the
  draft goes out with the low-confidence footer.

Thresholds (context, groundedness, answer relevance): module constants, start at 0.5 / 0.6 / 0.6
(my call). `feedback` stays off until the judge is checked against hand labels (§5.8):
answers are EN/PL/RU, sources EN, and Clef's language coverage is unpublished.

### 5.6 Config and infra

- SSM:
  - `cloudflare_account_id`, `cloudflare_api_token` (Workers AI scope only; created with the
    Cloudflare tools).
  - `rag_eval` (default `log` if missing).
  - `knowledge_bucket` is not in SSM: the script reads it from the stack output.
  - All optional in `config.py`. Without Cloudflare values the tool isn't registered.
- `rag_eval` is read with the rest of the config at cold start and logged once. A change takes
  effect on the next cold start, or immediately with a redeploy. Accepted for a global switch
  (my call).
- CDK:
  - `KnowledgeOriginals` S3 bucket, retained on stack delete, private.
  - No new Lambda. The worker needs no bucket access (only the script reads/writes it).
- New dependencies: `pypdf`, `python-docx` (dev/script group is enough if the Lambda never
  imports `rag/ingest.py`; builder's call). Cloudflare is called over plain `httpx` (already a
  dependency). No RAG/eval framework.

### 5.7 i18n keys (EN/PL/RU)

`rag_low_confidence` only.

### 5.8 Reference questions and judge check

- `evals/questions.json`: ~30 questions written against the ingested documents, each with the
  expected document name and a section path prefix (chunk ids change on re-ingest).
- `uv run scripts/rag_recall.py --profile <aws-profile>` runs `search` for each and prints recall@5
  and MRR. No LLM calls. Run after every ingest or model change.
- Before `feedback` goes on: the maintainer labels ~30 answers (EN/PL/RU, some deliberately
  ungrounded) and compares with Clef per language; thresholds are set from that. Manual step,
  not code.

## 6. Testing

- Unit tests with fakes for Cloudflare and the database:
  - chunkers: plain and structured, the heuristic, section splitting
  - RRF fusion and degradations
  - tool result formatting and the "nothing relevant" path
  - eval modes: off, log, feedback, retry, footer, skipped
  - ingest pipeline end to end with fakes (duplicate hash, same-name replace, failure rollback)
- Integration tests (`-m integration`): local pgserver has no `lakebase_text`, so retrieval SQL
  runs against a Neon branch via `TEST_DATABASE_URL`. Tests needing it skip when the extension
  is missing.
- One `-m live` smoke test per Cloudflare model (embed, rerank, Clef, chat) to catch renamed or
  retired model ids.

## 7. Left to the builder

- Chunk sizes, overlap, breakpoint percentile, LLM window sizes, prompts.
- Exact Cloudflare instruct model for ingestion. Exact Clef model id and score-mode request
  shape (verify against Cloudflare docs).
- `lakebase_bm25` index DDL and query syntax (verify against Neon docs).
- Module layout (suggested: `rag/ingest.py`, `rag/retrieve.py`, `rag/evals.py`,
  `cloudflare.py`).
- Re-embed script: not now. Write it when a model switch is actually planned.
- Runbook notes: replaced documents leave their old S3 original (harmless); figures in PDFs
  are dropped; run big ingests at night (shared daily allowance).

## 8. Risks

- Cloudflare model ids churn. Mitigated by the live smoke tests and the model name stored per
  chunk.
- Clef as a judge is unbenchmarked, especially cross-lingual. `log` mode first, `feedback` only
  after the hand-label check (§5.8).
- Free daily allowance (10k neurons) shared by embed, rerank, judge, and ingestion. A big
  ingest can starve evals for the day; evals degrade to `skipped`. Run big ingests at night.
