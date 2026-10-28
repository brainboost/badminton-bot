# Badminton Bot — Python Rewrite: Architecture & Platform Core Design

Date: 2026-10-06
Status: Approved 2026-10-07 (TwojTenis auth revised the same day after research)

## 1. Goal

Replace the n8n Telegram bot (`F:\Projects\n8n\twoj_badminton_bot`, 15 workflows on a LAN server)
with a Python bot running serverless on AWS, preserving existing behaviour.

Drivers (in priority order):
1. **Reliability** — the bot must run without home/LAN infrastructure.
2. **Maintainability** — real code with tests and evals instead of exported n8n JSON.
3. **Extensibility** - it could be extended with new features even if they are not yet implemented in n8n

Success criteria:
- All existing commands behave as in n8n (see `use-cases.md` in the n8n project), plus the fixes listed in §9.
- Runs at ~$0/month on AWS always-free tier + free third-party tiers.
- Works when the LAN server is down.
- Production cutover is reversible by re-pointing the Telegram webhook.

## 2. Decomposition

The rewrite is split into sub-projects, each with its own spec → plan → implementation cycle.
This document fixes the cross-cutting decisions for all of them and details sub-project 1.

| # | Sub-project | Scope |
|---|---|---|
| 1 | **Platform core** (this spec) | CDK stack, webhook → async-invoked worker, storage, i18n, slash routing, `/start /help /register /unreg /show`, schedule cache refresh, data migration, cutover |
| 2 | Reservations | `/book /list /delete /deleteall /play /noshow`, HITL confirmations |
| 3 | NLU | voice transcription, text classifier (command vs talk), NLP command parser, NLU evals |
| 4 | QA agent | RAG ingestion (contextual/semantic chunking), pgvector retrieval, web/wiki tools, chat memory, guardrails, QA evals |
| 5 | Later | scheduled polls, availability notifications (`ideas.md`), post-play BLIK settlements |

## 3. Cross-cutting decisions

| Area | Decision | Rationale |
|---|---|---|
| Runtime topology | Webhook Lambda → async invoke (`InvocationType=Event`) → worker Lambda; EventBridge Scheduler → refresh Lambda | Fast webhook ack; no queue to pay for or poll (an SQS trigger long-polls even when idle and eats the 1M free requests); no per-chat ordering (accepted, 2026-10-28) |
| IaC | AWS CDK (Python), single stage `prod` (`dev` added later for experiments) | Same as reference repo `brainboost/chatgpt-telegram-bot` |
| Lambda | Python 3.13 runtime, one zip asset (dependencies + package; boto3 comes from the runtime), three handlers | Code stays 3.13-compatible (local dev on 3.14) |
| Secrets | SSM Parameter Store SecureString | Free (Secrets Manager costs $0.40/secret/month) |
| Telegram | aiogram 3 used as typed Bot API client only (no dispatcher/polling) | Typed models, no framework magic |
| Agent/LLM framework | Pydantic AI; `pydantic-evals` for evals | Provider-agnostic, structured output, built-in fallback |
| LLM providers | `FallbackModel` chain: free OpenRouter models → `openrouter/free` → freellmpool keyless providers (Pollinations, LLM7, OVH, …) (2026-10-28) | Free; Bedrock dropped: not allowed on the account |
| Embeddings | Pinned to **one** provider/model, no fallback | Vectors from different models are not interchangeable |
| Relational store | Neon Postgres (free tier) + pgvector | Always-free, SQL from n8n ports nearly 1:1, one store for vectors |
| Hot/ephemeral store | DynamoDB single table with TTL | Zero cold start, native TTL, always-free |
| TwojTenis API | Import `twojtenis_mcp` (`F:\Projects\mcp\twojtenis_pl`) as a library for API calls only, not its Playwright login | No MCP process inside Lambda. The live site is the source of truth; the library can lag behind, so fix it upstream |
| TwojTenis auth | The user logs in in their own browser: the bot sends a PKCE `/authorize` link (`redirect_uri=https://app.twojtenis.pl`), the user pastes back the URL they land on, and the bot exchanges the code. Auth0 issues **no refresh token** (verified), so the access token (24 h) lives in DynamoDB only. No password or long-lived credential is stored | No headless browser in Lambda. See `docs/superpowers/research/2026-10-07-twojtenis-auth0.md` |
| Rejected | OpenHands SDK, Qdrant, Secrets Manager, RDS, swappable storage backends | Don't serve reliability/maintainability, or cost money |

## 4. Runtime architecture

```
Telegram ──POST──▶ webhook Lambda (Function URL)
                     │ verify X-Telegram-Bot-Api-Secret-Token (else 401)
                     │ callback_query → answerCallbackQuery immediately
                     ▼
                   async invoke (Lambda's internal queue; 0 retries)
                     │ worker errors → CloudWatch alarm → SNS email
                     ▼
                   worker Lambda (timeout 5 min)
                     ├─ Neon Postgres
                     ├─ DynamoDB bot-state
                     ├─ TwojTenis (library) + Auth0 /oauth/token (code exchange)
                     └─ LLM providers (sub-projects 3/4)

EventBridge Scheduler (*/20 07-21 Europe/Warsaw) ──▶ refresh Lambda ──▶ TwojTenis public schedule → club_schedules
```

Settings:
- Worker timeout 5 min.
- Each LLM call has its own timeout (~90 s) so a hung provider falls through to the next one.
- Worker sends the `typing` chat action every 4 s while processing.
- Memory 512 MB. At an average of 30 s per message, the 400k GB-s free tier covers ~26k messages/month.
- Cold start of 3–5 s after idle is accepted; no SnapStart/provisioned concurrency.
- No per-chat ordering: two quick messages may be handled in parallel. Confirm/cancel stays safe because pending items are single-use (`DeleteItem` with `ReturnValues=ALL_OLD`).

## 5. Code layout

```
src/badminton_bot/
  handlers.py      # Lambda entrypoints: webhook(), worker(), refresh()
  router.py        # Update → slash command | callback | text (NLU, sp3) | voice (sp3)
  commands/        # one module per command: async run(ctx, arg) -> Reply
  context.py       # Ctx and Reply dataclasses
  confirm.py       # HITL confirm/cancel execution (sp2)
  telegram.py      # aiogram Bot wrapper: send/edit, typing loop, answer_callback, message split
  i18n.py          # t(key, lang, **fmt), fallback to en
  locales/{en,pl,ru}.toml
  db.py            # psycopg3 async → Neon pooled endpoint, plain parametrised SQL
  state.py         # DynamoDB: dedup, pending confirmations, TwojTenis tokens, pending logins, chat memory
  twojtenis.py     # wraps twojtenis_mcp client; Auth0 PKCE link + code exchange; token lookup
  schedule.py      # cache refresh: fetch 7 days → upsert club_schedules
  dates.py         # date parsing for /show and others, Europe/Warsaw
  config.py        # env + SSM params, loaded once per container
migrations/001_init.sql
scripts/migrate_from_n8n.py
infra/             # CDK app
tests/
```

Contracts:
- `Ctx`: `chat_id, user_id, username, fullname, lang, user` (DB row) — same inputs as n8n sub-workflows.
- `Reply`: `text` (Telegram HTML), optional inline `keyboard`. Texts > 4096 chars are split.
- Commands depend only on `Ctx` plus injected `db`, `state`, `twojtenis` — unit-testable with fakes.

## 6. Data model

### 6.1 Neon Postgres (`migrations/001_init.sql`)

Applied by a small script; no Alembic until a second migration is needed.

| Table | Columns | Notes |
|---|---|---|
| `users` | `id BIGINT PK` (Telegram user id), `chat_id BIGINT UNIQUE`, `user_name`, `full_name`, `phone NULL`, `lang DEFAULT 'en'`, `created`, `updated` | Row created on first contact. No TwojTenis credentials (the token lives in DynamoDB). `phone` kept for future BLIK settlements. |
| `club_schedules` | `club_id TEXT`, `sport TEXT`, `date`, `court TEXT`, `location_id TEXT`, `time_slot TIME`, `is_available`, `updated`; UNIQUE(`club_id, date, location_id, time_slot`) | New API shape: `club_id` = Błonia Sport UUID `958662f0-0bd2-4fdc-8bef-bb2d69761adb`; `sport` = `badminton`/`tennis`/… (from the API); `court` = `location_name` (e.g. `Badminton 1`); `location_id` is needed for booking. |
| `reservations` | `id PK`, `reservation_id UNIQUE` (TwojTenis id), `user_id FK users`, `club_id`, `sport`, `location_id`, `date`, `time_start`, `time_end`, `court`, `status`, `created`, `updated` | Used from sp2. |
| `match_registrations` | `id PK`, `reservation_id FK reservations(id) ON DELETE CASCADE`, `player_id FK users`, `status` (`confirmed`/`cancelled`), `registered_at`; UNIQUE(`reservation_id, player_id`) | Shape derived from Play/Noshow SQL. Used from sp2. |
| `kb_chunks` | `id`, `source`, `chunk`, `context`, `embedding vector(N)`, HNSW index | Created in sp4 migration. |

The n8n `translations` table is replaced by TOML files in the repo.
The live n8n schema differs from `database/schema.sql`; the migration script reads the real LAN columns.

### 6.2 DynamoDB table `bot-state`

Keys `pk` (S), `sk` (S); TTL attribute `expires_at` (epoch seconds); provisioned 5 RCU / 5 WCU (inside the always-free 25/25).

| Item | pk / sk | TTL | Purpose |
|---|---|---|---|
| Update dedup | `upd#<update_id>` / `-` | 24 h | Conditional put; skip if it exists |
| Pending confirmation | `conf#<uuid>` / `-`; attrs `chat_id, user_id, lang, command, payload, message_id` | 15 min | HITL and `/show` disambiguation |
| TwojTenis token | `tt#<user_id>` / `-`; attrs `access_token` | JWT `exp` | Bot calls on the user's behalf; at most 24 h |
| Pending login | `login#<user_id>` / `-`; attrs `verifier, state, chat_id, resume` (command to rerun after login, sp2) | 15 min | PKCE copy-back flow |
| Chat memory | `mem#<chat_id>` / `<iso ts>`; attrs `role, content` | 7 days | QA agent, last N turns (sp4) |

- TTL deletion is lazy (up to ~48 h), so reads also check `expires_at > now`.
- Confirm/cancel uses `DeleteItem` with `ReturnValues=ALL_OLD`: atomic and single-use, so a double tap cannot execute twice. The callback must come from the same `user_id` that created the item.

## 7. Flows (sub-project 1)

### 7.1 Worker
1. Conditional put of the dedup item. If it already exists, ack and stop.
2. Upsert the `users` row (id, chat_id, names). Lang = `users.lang`, else Telegram `language_code` if in {en, pl, ru}, else `en`.
3. Start the typing loop.
4. Route:
   - `/cmd args` → `commands[cmd].run(ctx, args)`; unknown → `unknown_command` + `/help` hint.
   - callback `confirm:<id>` / `cancel:<id>` / `show:<id>:<choice>` → `confirm.py`.
   - text containing `code=` and `state=` (the pasted `app.twojtenis.pl` URL) while a `login#<user_id>` item exists → complete login (§7.2).
   - free text / voice → until sp3: short hint pointing to `/help`.
5. Send the reply.

### 7.2 Commands in scope
- `/start` — welcome text.
- `/help` — command list in user's language.
- `/register` — connect TwojTenis:
  1. Generate PKCE `verifier`/`challenge` and random `state`; store `login#<user_id>` (15 min).
  2. Reply with a RODO (GDPR) notice (what is stored: a TwojTenis access token for at most 24 h, used only for court bookings; erase with `/unreg`) and the `/authorize` link (`client_id=86BsGMVf8imqTkuKVkxeW2FalNALsO4y`, `audience=https://api.twojetenis.pl`, `scope=openid profile email offline_access`, `redirect_uri=https://app.twojtenis.pl`, S256). Instructions: log in, then copy the address of the page you land on and paste it here.
  3. On the pasted URL: delete the user's message, check `state`, `POST https://twojtenis.eu.auth0.com/oauth/token` (`authorization_code`, `code_verifier`, same `redirect_uri`). On 200: store `tt#<user_id>` with TTL = JWT `exp`, delete the login item, reply `register_ok` with the expiry time. Otherwise: reply `register_failed` and keep the login item so the user can retry the link.
- `/unreg` (alias `/unregister`) — delete `tt#<user_id>` and `login#<user_id>`; reply confirmation.
- `/show [date]` — reads `club_schedules` only (never live). Accepts `DD.MM`, `DD.MM.YYYY`, today/tomorrow words in EN/PL/RU, weekday names; Europe/Warsaw. Ambiguous input → inline keyboard backed by a pending item. Footer shows the last cache update time.
- Registration is optional. Only `book, list, delete, deleteall` (sp2) need a token; without a valid one they start the `/register` flow and rerun the command after login (`resume`).

### 7.3 Schedule refresh
- The schedule API is public: no account, no token.
- Fetches today..+7 days (8 days; n8n skipped today, which left `/show` for today a day stale) for Błonia Sport, 3 s pause between days (as in n8n). Stores every court the API returns (badminton, tennis, padel, …). Upserts per day with `INSERT ... ON CONFLICT DO UPDATE`. Deletes rows with `date < today`.
- Schedule: every 20 min, 07:00–21:00 Europe/Warsaw (as in n8n).

### 7.4 TwojTenis token handling
Every authenticated TwojTenis call goes through `twojtenis.py`, which reads `tt#<user_id>` (checking `expires_at > now`). No token, an expired one, or a 401 from the API → delete the token and start the `/register` flow. There is no silent renewal: Auth0 issues no refresh token, and `prompt=none` needs the user's browser cookie.

## 8. Error handling

| Failure | Behaviour |
|---|---|
| Exception in worker | Structured JSON log with `update_id`, `chat_id`; reply `generic_error` in user language; **ack** the message (no retry, so side effects are never repeated) |
| Crash outside the update handlers | Lambda error → CloudWatch alarm → SNS email; the update is dropped (no retries) |
| Duplicate delivery | Dedup item skips it |
| TwojTenis token missing/expired/401 | Start the `/register` flow (§7.4) |
| TwojTenis down / 5xx | `twojtenis_unavailable` reply; bulk operations report per-slot results |
| LLM error/timeout | Next provider in `FallbackModel`; all failed → `llm_unavailable`; slash commands keep working |
| Refresh failure | Lambda async retry ×2; stale cache acceptable, visible via footer timestamp |
| Telegram 429 | Honour `retry_after` once |
| Worker/webhook Lambda errors | CloudWatch alarm → SNS email |

Rule: a side-effecting step never retries automatically. Idempotency comes only from dedup and single-use confirmations.

## 9. Fixes over n8n included in this rewrite
- SQL injection: n8n interpolated user input into SQL (`'{{ $json.arg1 }}'`). All SQL is parametrised.
- Plaintext TwojTenis password → no password stored at all; only a ≤24 h access token in DynamoDB.
- Token expiry handled (§7.4).
- The pasted login URL (contains a one-time code) is deleted from the chat.
- Background refresh uses the public schedule; no member credentials.
- Missing translation keys caught by a test (all keys in all languages, same placeholders).
- Right to erasure via `/unreg`.

## 10. Testing and evals

Tooling: `pytest`, `pytest-asyncio`, `ruff`, `ty`.

- **Unit (default run):** commands with `FakeDb`/`FakeState`/`FakeTwojTenis`; router parsing; table-driven date parsing (EN/PL/RU words, DST edges); i18n key and placeholder parity; confirmation single-use/expiry/wrong-user; schedule transform from a captured real `get_club_schedule` response.
- **Integration (`-m integration`, opt-in):** Postgres via `TEST_DATABASE_URL` (a Neon branch; each run creates and drops its own schema) with real migrations; DynamoDB via `moto`; end-to-end handler test: Telegram update JSON → `worker()` → captured Bot API calls.
- **Live TwojTenis:** `tests/fixtures/` holds a captured real `get_club_schedule` response; manual smoke test of `/register` with the owner's account.
- **Evals (sp3/sp4):** `pydantic-evals` datasets ported from n8n `evals.md` and `use-cases.md`, run per provider in the fallback chain; manual, not in CI.

## 11. Deployment and cutover

- GitHub Actions: on PR → ruff + unit tests; on tag `v*` → deploy `prod`. AWS access via OIDC role.
- One stage (`prod`), one bot (the existing one). A `dev` stage with its own bot is added later, when needed for experiments.
- Pre-cutover verification is unit/integration tests plus a deployed stack with the webhook still on n8n; the switch itself is the `setWebhook` call.
- `setWebhook` (with secret token) runs as a post-deploy step.
- Migration script `scripts/migrate_from_n8n.py`: LAN Postgres → Neon for `users` (no credentials: `email`/`hash`/`session` are dropped; old-API sessions are useless), `reservations`, `match_registrations`; exports `translations` to `scripts/n8n_translations.json` for porting texts in sp2+. Has `--dry-run`, prints row counts. Old reservations get the new club UUID and `sport='badminton'`; `location_id` stays NULL. Every user runs `/register` once after cutover.
- Cutover: migrate, deploy prod, `setWebhook` to the prod Function URL, disable the n8n Telegram trigger. Rollback: `setWebhook` back to n8n.

## 12. Out of scope for sub-project 1
Booking commands and HITL execution beyond `/register` (sp2), NLU and voice (sp3), QA agent and RAG (sp4), polls, notifications and BLIK (sp5).
