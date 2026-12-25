# 🏸 badminton-bot

A Telegram bot for the badminton group at **Błonia Sport (Kraków)**. It shows court availability,
answers rules and technique questions from the club's own documents (BWF Laws and more), runs the
weekly attendance poll, and remembers each player's name and level, but only if they agree.

It runs serverless on AWS Lambda with Neon Postgres, so a quiet club group costs close to nothing.
It is a Python rewrite of an earlier n8n workflow.

> **Design goal: zero running cost, or as close as possible.** This is a hobby-club bot, so every
> choice favors free tiers and free models: Lambda and Neon free plans, free OpenRouter models with
> keyless providers as fallback, Cloudflare's free Workers AI allowance, and paid LLM use (DeepSeek)
> only for one-off document ingestion. A paid component has to earn its place. See
> [Estimated running cost](#estimated-running-cost).

> **Status:** court availability, the knowledge-base chat, user memory, the weekly poll, TwojTenis
> bookings and signing up for games (`/play`, `/noshow`, group polls) are live. See [Roadmap](#roadmap).

## What it does

| Feature | How you use it |
|---|---|
| **Court availability** | `/show` (today), `/show tomorrow`, `/show Friday`, `/show 25.10`, `/show 2026-10-25`. Read from a cache refreshed every 30 min. |
| **Ask anything about badminton** | Write normally. In groups, mention the bot or reply to it. It searches the club's documents and answers **in your language** (EN / PL / RU), naming the document and edition. |
| **Memory (opt-in)** | `/memory` shows what is stored, `/forgetme` erases it. With consent the bot keeps today's chat, your preferred name, your level (1–5) and recent commands. |
| **Weekly attendance poll** | Posted Sunday 20:00 for Saturday's game. On Friday 12:00 it closes the poll and DMs the admins the head-count and a court recommendation (enough courts, book one more, or consider cancelling). It never books or cancels anything itself. |
| **Court bookings** | `/book fri 18:00-20:00 1 2`, `/list` (with how many players are signed up) and `/delete <id>`. When a command needs your TwojTenis account, the bot sends a login button (you log in in your own browser; the token lasts 24 h) and then carries on with that command. Every change waits for your ✅. |
| **Signing up for games** | After `/book` the bot offers to post a poll in the group. It closes about 30 min before TwojTenis stops allowing cancellations, signs everyone who voted yes up, and DMs the organizer the head-count and a court recommendation. Anyone else uses `/play 12.12 19:00 @anna` (date, time, court or organizer; ✅ to confirm) and `/noshow` to withdraw. |
| **Admin tools** | `/rag list` lists ingested documents, newest first, paginated (admins only). |

### Honest answers
- For rules questions the bot **must** search the knowledge base first.
- If the results are weak, it says the club's documents don't cover the question and marks anything it adds as not from them.
- When two editions of a document disagree (for example Laws 4.1 and the Alternative Laws), it shows both with their titles and dates.

## Architecture

```mermaid
flowchart LR
    TG[Telegram] -->|webhook| WH[Webhook Lambda<br/>checks secret token]
    WH -->|async invoke| WK[Worker Lambda<br/>aiogram + Pydantic AI]
    EB1[EventBridge<br/>every 30 min] --> RF[Refresh Lambda]
    EB2[EventBridge<br/>Sun 20:00 / Fri 12:00] --> PL[PollPost / PollClose Lambdas]
    EB3[EventBridge<br/>every 20 min] --> BP[BookingPollsClose Lambda]
    RF -->|schedule cache| DB[(Neon Postgres<br/>pgvector + BM25)]
    RF -->|public API| TT[TwojTenis.pl]
    WK <--> DB
    PL <--> DB
    PL --> TG
    BP <--> DB
    BP --> TG
    WK -->|answers| TG
    WK -->|embed · judge| CF[Cloudflare Workers AI]
    WK -->|rerank| LQ[Liquid AI d1.2-ultra]
    WK -->|chat| LLM[OpenRouter free models<br/>then freellmpool]
    OPS[Maintainer laptop<br/>scripts/ingest.py] --> CF
    OPS --> DS[DeepSeek]
    OPS --> DB
    OPS --> S3[(S3 originals)]
```

- **Webhook, then async Worker.** The webhook answers Telegram within 10 s and hands the update to the Worker (up to 300 s), so slow LLM calls never time out Telegram.
- **Six Lambdas:** `Refresh`, `Webhook`, `Worker`, `PollPost`, `PollClose`, `BookingPollsClose`. Infrastructure is AWS CDK in `infra/`.
- **Monitoring:** CloudWatch alarms (worker, webhook and poll errors; 3+ failed refreshes in an hour) email you through SNS.
- **Secrets** live in SSM Parameter Store under `/badminton-bot/`. Nothing is in the repo.
- **Timezone:** everything uses Europe/Warsaw.

## How the knowledge base (RAG) works

```text
question ─► model writes an English query ─► embed (Qwen3) ┐
                                                           ├─► RRF fusion ─► pool (~30) ─► rerank (Liquid) ─► top 5 ─► answer
                                             BM25 (lakebase_bm25) ┘
```

1. **Chat model decides to search.** `search_knowledge(query, topic)` is a Pydantic AI tool. The model always writes the query in English, because every document is English.
2. **Hybrid retrieval.** Vector search (Qwen3-Embedding-0.6B, 1024 dimensions, pgvector) and BM25 each return their top 20. They are fused with Reciprocal Rank Fusion, and the whole union (about 30 chunks) goes to the reranker.
3. **Rerank.** Liquid's `d1.2-ultra` decision model scores every candidate: one call per passage, "does it answer the query?", returning a probability. Sorting by it replaced the old bge reranker blend (recall@1 0.78 → 0.96). Without a Liquid key, or if the call fails, the fused order is used.
4. **Answer.** The top 5 chunks go to the chat model with a relevance score. If every score is low, the model is told to say so.
5. **Live quality check** ("RAG triad"). Clef-flash scores every answer for groundedness and answer relevance, and whether each source was used. Scores (never text) go to the `rag_evals` table. A `feedback` mode can rewrite weak answers.

**Measured retrieval quality:** recall@5 **1.00**, MRR **0.99** on 45 curated questions over 33 ingested documents (`uv run scripts/rag_recall.py`, no LLM calls).

### Ingesting documents
```sh
uv run scripts/ingest.py FILE... --profile <aws-profile>     # PDF, DOCX, Markdown
uv run scripts/ingest.py NEW.pdf --replace OLD.pdf           # new edition replaces the old one
```
It extracts text and tables, chunks by document structure (up to 2000 characters, with section paths), has an LLM write a short context for each chunk, embeds with Workers AI, stores in Neon and keeps the original in S3. It runs on your machine, never in Lambda.

## Models and services

| Role | Model / service | Where it runs |
|---|---|---|
| Chat answers | `google/gemma-4-31b-it:free`, `nvidia/nemotron-3-ultra-550b-a55b:free`, `openrouter/free` on OpenRouter, then keyless providers via **freellmpool** | Worker |
| Embeddings | `@cf/qwen/qwen3-embedding-0.6b` | Cloudflare Workers AI |
| Reranker | `d1.2-ultra` (Liquid AI decision model, optional) | Liquid API |
| Answer judge | `@cf/cloudflare/clef-flash` (Clef decision model) | Cloudflare Workers AI |
| Ingest: contexts, outline, classification | `deepseek-v4-pro` (default), `deepseek-flash` or Workers AI `gemma-4-26b-a4b-it` | Your machine |
| Database | Neon Postgres with `pgvector` and `lakebase_text` (BM25) | Neon, AWS eu-central-1 |

The chat falls through its list in order, with a 60 s timeout per model. An OpenRouter key is optional: without it only the keyless providers are used.

## Tools the chat model can call
| Tool | Purpose | Available when |
|---|---|---|
| `search_knowledge(query, topic)` | Hybrid search over the club's documents | Cloudflare credentials are set |
| `set_name(name)` | Save the preferred name | The user gave memory consent |
| `set_level(level)` | Save the playing level, 1–5 | The user gave memory consent |

## Privacy
- **Memory is opt-in.** Without consent the bot stores no conversation and no preferences. `/forgetme` erases everything, and answering "No" later also erases what was stored.
- Chat history is kept 30 days at most. The live judge stores **scores only**, never questions or answers.
- Documents go to DeepSeek (China) during ingestion only. That is fine for public rules. Decide per document for anything private.

## Parameters (SSM `/badminton-bot/…`)

| Name | Required | Meaning |
|---|---|---|
| `bot_token`, `webhook_secret`, `database_url` | yes | Telegram token, webhook secret token, pooled Neon URL |
| `openrouter_api_key` | no | Enables the OpenRouter free models |
| `cloudflare_account_id`, `cloudflare_api_token` | no | Enables knowledge search and the judge (without them the bot still chats) |
| `cloudflare_account_id_1`, `cloudflare_api_token_1` (… up to `_5`) | no | Fallback Cloudflare accounts, used in order when the previous one hits its daily free allowance |
| `liquid_api_key` | no | Liquid AI key for the reranker; without it search keeps the fused order |
| `rag_eval` | no | `off`, `log` (default) or `feedback` |
| `rag_debug` | no | `on` appends scores and sources to every answer |
| `admin_ids` | no | Comma-separated Telegram ids allowed to use `/rag` and receive poll DMs |
| `poll_chat_id` | no | Group chat for the weekly poll and the per-booking polls |
| `default_club_id` | no | Club the commands use when none is named; default Błonia Sport |
| `default_sport` | no | Sport the commands use when none is named; default `badminton` |
| `deepseek_api_key` | no | Read by `ingest.py` only, never by Lambda |

## Estimated running cost

This is a rough estimate for a small club group (tens of players, a few hundred messages a month), based on the services' published free tiers, not on billing data.

| Component | Basis | Estimate |
|---|---|---|
| AWS Lambda, EventBridge, SSM, SNS | A few thousand invocations a month, inside the free tier | ≈ $0 |
| Neon Postgres | Free plan, about 1100 chunks plus small tables | $0 |
| S3 originals | A few hundred MB at most | < $0.1 |
| OpenRouter / freellmpool | Free models only | $0 |
| Cloudflare Workers AI | Free allowance of 10,000 neurons a day, shared by search and the judge | $0 inside the allowance |
| Liquid AI reranker | ≈ 30 passages × a few hundred tokens per search at $0.042 per 1M tokens (measured: $0.0007 a search) | ≈ $0.7 per 1,000 searches |
| DeepSeek (ingest only) | A few cents per document | One-off, cents |

**Expected total: about $0–2 a month** (the reranker is the one paid component, a few cents at club scale; without a key the bot still works with fused order). The weak point is the Cloudflare free allowance: it is shared, and it can run out on a heavy day (or during evaluation runs), after which search and the judge fail. The bot then degrades (BM25-only search, unjudged answers) instead of going down. Workers Paid removes the limit.

## Development

Python 3.13+, package manager [`uv`](https://docs.astral.sh/uv/).

```sh
uv sync                                 # install
uv run pytest                           # unit tests (integration and live tests are opt-in)
uv run ruff check && uv run ruff format --check
uv run python -m badminton_bot.bot      # local long polling with a test bot token
uv run scripts/build_lambda.py && npx aws-cdk@2 deploy
uv run scripts/rag_recall.py --profile <aws-profile>  # retrieval quality, no LLM calls
```

| Path | What is there |
|---|---|
| `src/badminton_bot/bot.py` | aiogram router: commands, consent flow, chat |
| `src/badminton_bot/llm.py` | Pydantic AI agent, fallback models, tools |
| `src/badminton_bot/rag/` | extract, chunk, ingest, retrieve, evals |
| `src/badminton_bot/polls.py`, `handlers.py` | weekly poll and Lambda entry points |
| `src/badminton_bot/schedule.py`, `show.py`, `twojtenis.py` | court availability |
| `src/badminton_bot/reservations.py` | `/list /book /delete`, TwojTenis login on demand, the ✅/❌ confirmation |
| `src/badminton_bot/play.py`, `booking_polls.py`, `poll_close.py` | `/play`, `/noshow`, the group poll after `/book` and its close job |
| `src/badminton_bot/clubs.py` | known clubs; default club and sport |
| `src/badminton_bot/locales/` | EN / PL / RU texts |
| `infra/` | AWS CDK stack |
| `migrations/` | idempotent SQL, applied by `scripts/db_init.py` |
| `evals/questions.json` | the retrieval question set |

**Main dependencies:** aiogram, Pydantic AI, freellmpool, psycopg, httpx, boto3, AWS CDK, and `twojtenis-mcp` (a git dependency pinned in `pyproject.toml`) for the club's schedule API.

More: [`docs/deploy.md`](docs/deploy.md) (runbook), [`docs/superpowers/specs/`](docs/superpowers/specs/) (designs), [`CLAUDE.md`](CLAUDE.md) (contributor notes).

## Roadmap
- `/deleteall` (it must not touch the permanent weekly bookings), then natural-language booking by text and voice.
- Move the n8n data and cut the production bot over.
