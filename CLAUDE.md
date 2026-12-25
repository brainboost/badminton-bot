# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Status

Python rewrite in progress. Shipped: the schedule refresh job (`handlers.refresh` Lambda, EventBridge every 30 min 07:00–22:30 Warsaw, writes `club_schedules` in Neon; CDK in `infra/`, runbook `docs/deploy.md`); Telegram webhook (`handlers.webhook`, Function URL) → async-invoked `handlers.worker` running the aiogram dispatcher in `bot.py`: `/show` and free-text chat (`llm.py`, Pydantic AI `FallbackModel`: free OpenRouter models → freellmpool keyless providers). Chat history and user memory (`history.py`, consent-gated: today's turns or the last 5, recent commands, preferred name, level 1–5; `/memory`, `/forgetme`; spec `docs/superpowers/specs/2026-10-28-chat-history-design.md`). RAG: `search_knowledge` tool (hybrid BM25 + vector with rerank), live eval triad (`rag_eval` SSM param) and manual ingestion (`scripts/ingest.py`, originals in S3; `docs/deploy.md`). Weekly attendance poll (`polls.py` template; `handlers.poll_post` Sunday 20:00 / `handlers.poll_close` Friday 12:00 Warsaw; posts the poll, then stops it and DMs the admins the player count and a court recommendation; spec `docs/superpowers/specs/2026-11-29-weekly-poll-design.md`). Court reservations (`reservations.py`: `/list /book /delete`, ✅/❌ confirmation, TwojTenis tokens in DynamoDB; login on demand: no `/register`, a command without a token sends a login link and resumes after the paste; specs `docs/superpowers/specs/2026-12-05-reservations-design.md`, `docs/superpowers/specs/2026-12-24-login-on-demand-design.md`). Game sign-ups (`play.py`: `/play`, `/noshow`; `booking_polls.py` offers a group poll after `/book`, `poll_close.py` closes it every 20 min before the TwojTenis cancel deadline and signs voters up; `club_id`/`sport` are config defaults, `clubs.py`; spec `docs/superpowers/specs/2026-12-06-play-noshow-polls-design.md`). Not yet: `/deleteall` (must not cancel the permanent weekly bookings), natural-language booking, voice, n8n data migration (plan `docs/superpowers/plans/2026-10-07-platform-core.md`). Goal: one Telegram bot combining the **QA chatbot** (badminton knowledge assistant with RAG) and the **court reservation assistant** (TwojTenis.pl bookings at Błonia Sport, Kraków), replacing the n8n implementation.

## Commands

Package manager is `uv` (build backend `uv_build`, Python pinned to 3.14 in `.python-version`, `requires-python >=3.13`).

```sh
uv sync                      # create .venv and install deps
uv add <pkg>                 # add runtime dependency
uv add --dev <pkg>           # add dev dependency (pytest, ruff, ...)
```

```sh
uv run pytest                          # unit tests
uv run pytest tests/test_dates.py::test_parse -v
uv run pytest -m integration           # needs TEST_DATABASE_URL; RAG tests need a DB with lakebase_text (Neon branch)
uv run pytest -m live                  # hits the real TwojTenis API
uv run ruff check && uv run ruff format --check
uv run scripts/build_lambda.py         # build/lambda for CDK
uv run scripts/ingest.py FILE... --profile <aws-profile>    # RAG ingestion (Cloudflare creds + optional deepseek_api_key in SSM)
uv run scripts/set_webhook.py <url> --profile <p>  # manual; moves the SSM bot's traffic (cutover for prod)
uv run python -m badminton_bot.bot     # local long polling, test bot token
npx aws-cdk@2 deploy                   # alarm_email in ~/.cdk.json, see docs/deploy.md
```

## Reference implementation (n8n)

Source of truth for behaviour: `F:\Projects\n8n\twoj_badminton_bot`. Read before porting a feature:
- `CLAUDE.md` there — architecture, DB schema, MCP tool table, LLM config (partly outdated: predates Play/Noshow/HITL).
- `workflows/*.json` — exported n8n workflows; the actual logic lives in Code nodes (JS) and Postgres nodes (SQL) inside them.
- `specs/` — `hitl-confirmation-flow.md` (implemented), `unfinished-features.md` (open bugs/gaps), `bugfix_1.md`.
- `ideas.md` — backlog (scheduled polls, availability notifications).
- `use-cases.md`, `evals.md` — expected conversations and QA eval cases; good test fixtures.
- `database/schema.sql` — **incomplete**: workflows also use `pending_confirmations` and `match_registrations` tables, not in the schema file. Derive their shape from the SQL in the workflow JSON.

### Behaviour to preserve

**Message routing** (`Assistant agent` + `Command Parser` workflows):
1. Voice message → transcribe → treat as text.
2. Text starting with `/` → parse command + args → dispatch.
3. Otherwise LLM text classifier: `command` vs `regular talk`.
   - `command` → LLM NLP parser with structured output `{command, arg1, confidence}` → dispatch.
   - `regular talk` → guardrails → QA agent (tools: Qdrant badminton knowledge base, Tavily search, Wikipedia, calculator; Postgres chat memory).

**Commands**: `start, help, show, book, list, delete, deleteall, register, play, noshow`. In n8n each is a sub-workflow taking `{chat_id, user_id, username, fullname, lang, command, arg1}` and returning `{chat_id, message}` (Telegram HTML). `book` arg1 is a JSON array of `{court, date, time_start, time_end, ...}`.

**HITL confirmation**: state-changing commands (book, delete, deleteall, play, register) don't execute immediately. They store a row in `pending_confirmations`, send an inline keyboard with `callback_data` `confirm:<id>` / `cancel:<id>`; the `Confirmation Handler` executes on callback and must call `answerCallbackQuery`.

**TwojTenis integration (n8n, outdated)**: n8n calls old `twojtenis_mcp` tools (`login`, `blonia_sport`, `sport_id` 84/70) that no longer match the live API. Don't port its auth or ids. The rewrite uses the current API: club UUIDs (Błonia Sport `958662f0-0bd2-4fdc-8bef-bb2d69761adb`), courts as `location_id`/`location_name`, public schedule (no auth), and Auth0 access tokens the user obtains in their own browser (no refresh tokens). See `docs/superpowers/specs/2026-10-06-platform-core-design.md` and `docs/superpowers/research/2026-10-07-twojtenis-auth0.md`. The live site is the source of truth; `twojtenis_mcp` can lag.

**Availability cache**: scheduled job (cron `*/20 7-21 * * *`, Europe/Warsaw) fetches next 7 days (starting tomorrow) and upserts 30-min slots into `club_schedules`. `/show` reads from this cache, not live.

**i18n**: EN/PL/RU. All user-facing text comes from `translations(key, lang, text)` with fallback to `en`. Texts contain real newlines, not `\n` escapes.

**Timezone**: Europe/Warsaw for all date handling.

### Known gaps carried over from n8n
- `users.hash` stores the TwojTenis password in plain text (rewrite stores no password).
- No session-expiry handling (rewrite: the bot asks for a new login when the 24 h token has expired).
- List Bookings player count, the Delete registered-players warning and the Noshow translation keys are done in the rewrite (`/list` shows `👥 N`, `/delete` names the signed-up players).
