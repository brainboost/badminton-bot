# RAG knowledge base with live evaluation — design

Date: 2026-11-01. Status: approved design, not implemented (branch `rag`).
Research behind the choices: `docs/superpowers/research/2026-11-01-rag-stack.md`.

## 1. Intent

The chat assistant answers badminton questions (rules, BWF regulations, technique, equipment)
from a knowledge base the group's admins fill by sending documents to the bot, instead of from
the model's memory. It replaces the n8n QA agent's Qdrant tool.

Two things matter more than retrieval quality, which we tune later:

- **Every answer that used the knowledge base is evaluated live** with the RAG triad (context
  relevance, groundedness, answer relevance), and the scores are *fed back to the model*, so it
  hedges or rewrites when its sources are weak. They are not only logged.
- **Ingestion adapts to the document**: plain text gets semantic chunking; structured documents
  (numbered rules, sections, tables) get LLM-assisted structural chunking plus metadata and a
  short per-chunk context, like the n8n "Semantic Splitter with Context".

## 2. Goals, non-goals, anti-goals

Goals
- `/ingest` bot command for admins: PDF, DOCX, MD, TXT up to 10 MB.
- An offline ingestion script running the same pipeline, for bigger files.
- Hybrid retrieval: BM25 (exact words, rule numbers, names) and vector search, fused by rank,
  then reranked.
- RAG triad on every turn that retrieved; a global switch `off | log | feedback`.
- Everything on free tiers; the only new paid item is an S3 bucket costing pennies.
- A later switch to a multimodal embedding model must be possible without re-chunking.

Non-goals (now)
- Images: text only. No captioning, no image embeddings, no images in replies.
- Doc management in the bot (`/docs`, delete). A same-name re-ingest replaces; anything else
  via SQL or a script.
- Other QA tools from n8n (web search, Wikipedia, calculator).
- Retrieval quality work (query expansion, tuning k and thresholds, eval datasets).
- Migrating n8n's Qdrant vectors. The base is refilled from source files.

Anti-goals
- Non-admins able to change what every user is told.
- Evaluation blocking or breaking an answer. A failed or exhausted judge means "skipped",
  never "no answer".
- Storing users' questions or answers for evaluation. Consent covers chat memory only.
- A knowledge base that goes down when someone's home machine sleeps (why not local Qdrant).

## 3. Decided with the user

| Topic | Decision |
|---|---|
| Who ingests | Admins only: Telegram user ids in SSM `admin_ids` (comma-separated). |
| Ingest UX | `/ingest`, then send files as Telegram documents. Bot replies "queued", later a summary. Same filename replaces the old version. No URLs. |
| Size limit | Over 10 MB: reply with the offline-script command instead of ingesting. |
| Where | Separate `Ingest` Lambda, async-invoked by the worker. |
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
| Ingestion LLM | A Cloudflare Workers AI instruct model, batched per section. freellmpool keyless providers as fallback. Not OpenRouter (50 requests/day). |
| Originals | Kept in a new S3 bucket in the CDK stack, keyed by content hash. |
| Plain vs structured | Heuristic plus one LLM call on the document start (§5.2). |
| Low confidence UI | Localized footer, `feedback` mode only. |
| Answer policy | Rules/regulations: must search; weak sources → say so, mark anything added as "not from the club's documents"; `feedback` rewrites answers that contradict the sources. Technique/equipment/general: search when useful; nothing relevant → may answer from memory, saying it's general knowledge; rewritten only for low answer relevance, not groundedness. Turns without a search are not evaluated. |
| Judge reason | Not stored; used in memory for the rewrite only. |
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
- Bot API downloads are capped at 20 MB; our own cap is 10 MB.

## 5. How it works

### 5.1 Ingest flow (bot)

1. An admin sends `/ingest` in a private chat. The bot answers "send files; /cancel to stop" and
   marks the user as ingesting (`users.onboarding = 'ingest'`, the existing state column).
   Non-admins get `ingest_forbidden`.
2. Each document message from an ingesting admin:
   - Over 10 MB, or not PDF/DOCX/MD/TXT: reply with the reason. Oversized files get the
     offline-script command.
   - Otherwise async-invoke `Ingest` with
     `{chat_id, user_id, lang, file_id, file_name, file_size}` and reply `ingest_queued`.
3. Ingesting mode ends on `/cancel` or after 30 minutes without a document (my call).

### 5.2 Ingest pipeline (`Ingest` Lambda and `scripts/ingest.py`)

One function, `ingest(name, data: bytes) -> summary`, used by both entry points.

1. **Store original**: sha256 of the bytes.
   - Same hash already ingested: reply "already in the base", stop.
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
     - Split by section; sections over the size cap are split further at sentence/paragraph
       boundaries.
     - One LLM call per section writes a 1–2 sentence context for each of its chunks (what it
       covers, how it fits the document).
     - Each chunk gets `section` (path like `Laws > 9. Service`), `page`, and `context`.
   - **Plain**:
     - Split into sentences and embed them.
     - Cut where the cosine similarity of neighbouring sentences drops (percentile breakpoint),
       within min/max size.
     - No per-chunk LLM context.
5. **Embed**: `context + text` per chunk, batched, Cloudflare `qwen3-embedding-0.6b`.
6. **Write**, one transaction: replace any document with the same `name` (cascade deletes its
   chunks), insert document and chunks.
7. **Reply** `ingest_done`: title, kind, chunk count, seconds. On failure `ingest_failed` with
   a short reason. Nothing partial is written.

Sizes, breakpoint percentile, and window sizes are builder's choice. n8n used 50–500 tokens.

### 5.3 Schema (`migrations/003_rag.sql`, idempotent like the others)

```
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS lakebase_text;

documents(id, name UNIQUE, sha256 UNIQUE, s3_key, kind, title, language, topics TEXT[],
          chunks INT, ingested_by BIGINT, created TIMESTAMPTZ)
chunks(id, document_id → documents ON DELETE CASCADE, ord, text, context, section, page,
       tsv TSVECTOR (set on insert: english config over document title + section + context
                     + text; not a generated column, since the title lives in documents),
       embedding VECTOR(1024), embed_model TEXT)
  + lakebase_bm25 index on tsv, HNSW (cosine) on embedding
rag_evals(id, created, chunk_ids BIGINT[], context_relevance REAL, groundedness REAL,
          answer_relevance REAL, retried BOOL, status TEXT  -- ok | low | skipped
          answer_model TEXT, judge_model TEXT, latency_ms INT)
```

The judge's critique (`reason`) is not stored: it can quote the answer. It lives in memory only,
for the `feedback` rewrite. `rag_evals` rows older than 90 days are deleted by the refresh
job's existing cleanup step (my call).

### 5.4 Retrieval (`search_knowledge` tool)

- Tool description: badminton rules, regulations, technique, equipment; query in English.
- Steps:
  1. Embed the query.
  2. One SQL query: top 20 by BM25 and top 20 by cosine, fused with reciprocal rank fusion
     (k=60), top 20 overall.
  3. Rerank those with `bge-reranker-base`. Raw score → sigmoid → `relevance` 0–1. Keep the
     top 5.
- Tool result for the model, per chunk: `[relevance 0.82] <title> › <section> (p. 12)\n<text>`.
  When every relevance is below the context threshold, the result says the knowledge base has
  nothing relevant. The model then follows the answer policy (§3): for rules it says the club's
  documents don't cover it; otherwise it may answer from general knowledge, saying so.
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

- **Context relevance**: mean relevance of the chunks returned (no extra call).
- **Judge** (Clef-flash, one call): question, the returned chunks, the answer →
  `groundedness`, `answer_relevance` (0–1), `reason`.
- **`log` mode**: reply first, then judge and write the `rag_evals` row.
- **`feedback` mode**: judge before replying.
  - Answer relevance below threshold, or groundedness below threshold on a `rules` turn: re-run the agent once with the judge's
    reason and scores added as an instruction ("your draft scored X; rewrite using only the
    sources, or say what the sources don't cover"). The re-run's own message history plus the
    draft is enough. Judge the rewrite.
  - Still low: send it with the `rag_low_confidence` footer.
  - Write one `rag_evals` row with `retried`.
- **Judge errors or quota**: `status = skipped`, answer sent unchanged.

Thresholds (context, groundedness, answer relevance): module constants, start at 0.5 / 0.6 / 0.6
(my call, tune later).

### 5.6 Config and infra

- SSM:
  - `cloudflare_account_id`, `cloudflare_api_token` (Workers AI scope only; created with the
    Cloudflare tools).
  - `admin_ids`.
  - `rag_eval` (default `log` if missing).
  - All optional in `config.py`. Without Cloudflare values the tool isn't registered and
    `/ingest` replies "not configured".
- `rag_eval` is read with the rest of the config at cold start. A change takes effect on the
  next cold start, or immediately with a redeploy. Accepted for a global switch (my call).
- CDK:
  - `KnowledgeOriginals` S3 bucket, retained on stack delete, private.
  - `Ingest` function: handler `handlers.ingest`, 900 s, 1024 MB, retry 0, `HOME=/tmp`.
    Read/write on the bucket. Error alarm like the worker's.
  - Worker gets `INGEST_FUNCTION` and invoke permission.
- New dependencies: `pypdf`, `python-docx`. Cloudflare is called over plain `httpx` (already a
  dependency). No RAG/eval framework.

### 5.7 i18n keys (EN/PL/RU)

`ingest_start`, `ingest_forbidden`, `ingest_not_configured`, `ingest_bad_type`,
`ingest_too_big` (with the offline command), `ingest_queued`, `ingest_duplicate`,
`ingest_done`, `ingest_failed`, `ingest_cancelled`, `rag_low_confidence`; `/ingest` added to
help for admins only (or not at all; builder's call).

### 5.8 Offline script

`uv run scripts/ingest.py FILE... --profile bboost`
- Loads config from SSM through the profile.
- Same `ingest()` call, with the same limits except size.
- Prints the summary per file.

## 6. Testing

- Unit tests with fakes for Cloudflare and the database:
  - chunkers: plain and structured, the heuristic, section splitting
  - RRF fusion and degradations
  - tool result formatting and the "nothing relevant" path
  - eval modes: off, log, feedback, retry, footer, skipped
  - admin gate, size limit, ingest mode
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

## 8. Risks

- Cloudflare model ids churn. Mitigated by the live smoke tests and the model name stored per
  chunk.
- Clef as a judge is unbenchmarked. Scores may be noisy; `log` mode first, `feedback` once the
  numbers look sane.
- Free daily allowance (10k neurons) shared by embed, rerank, judge, and ingestion. A big
  ingest can starve evals for the day; evals degrade to `skipped`.
