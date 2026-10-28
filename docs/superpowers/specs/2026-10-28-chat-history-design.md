# Chat history and user memory — design

Date: 2026-10-28. Status: implemented (branch `history`).

## 1. Intent

The bot is a thematic assistant for one badminton group (Błonia Sport, Kraków). Coming back to
it should feel like talking to a club assistant who knows you, not a fresh chatbot:

- it calls you by the name you prefer, politely;
- it knows whether you have booked courts through it before;
- it knows your playing level (1–5), which is also the basis for grouping players for future games;
- it remembers what you talked about today, and the commands you ran recently, so "repeat my
  reservation" or "check my favourite club's schedule" can be answered from facts.

## 2. Goals, non-goals, anti-goals

Goals
- **One consent covers all memory** ("keep my conversation memory?"). Without it the bot stores
  nothing about the user's messages and each message is answered on its own.
- With consent:
  - Short conversation memory: today's exchanges (Europe/Warsaw day); if none today, the last 5.
  - Command history: recent commands with their arguments.
  - A small user profile: preferred name, level 1–5, booking summary.
- One pre-processing step, `user_history`, that loads all of this into the LLM context, and saves
  each exchange after the reply is sent.
- Same Neon database.

Non-goals (now)
- Semantic or vector search over history, summaries of old conversations.
- Executing commands from chat ("repeat my reservation" is *answered* from the command history;
  turning it into a `/book` is the NLU sub-project).
- Grouping players by level (the level is stored now, used later).

Anti-goals
- Personal data stored without consent, or that can't be erased.
- A bot that nags: the consent question is asked once, not on every message.
- Spamming the group chat with onboarding.

## 3. Decided with the user

- History scope: today's conversations, or the last 5 if there were none today.
- Profile: name, booking activity, level.
- Consent: asked once on start, "keep or not keep your conversation memory". Yes = consent for
  everything above (history, commands, profile). No = nothing is stored.
- Level: the user picks once, 1–5 (1 = total beginner, 5 = pro).
- Consent asked on `/start` and on first contact.
- Context is loaded by a pre-processing step before the LLM answers; the same component saves the
  exchange once the reply is sent.
- Storage: Neon.

## 4. Design

### 4.1 Data (`migrations/002_history.sql`)

`users` gets four columns:

| Column | Type | Meaning |
|---|---|---|
| `memory_consent` | `BOOLEAN NULL` | `NULL` = not asked yet, `true`/`false` = answered |
| `preferred_name` | `TEXT NULL` | how to address the user; consent only |
| `level` | `SMALLINT NULL CHECK (level BETWEEN 1 AND 5)` | consent only |
| `onboarding` | `TEXT NULL` | `'name'` while the bot waits for the user to type a name |

New table `user_activity`:

| Column | Type | Notes |
|---|---|---|
| `id` | `BIGSERIAL PK` | |
| `user_id` | `BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE` | |
| `chat_id` | `BIGINT NOT NULL` | private chat or group |
| `kind` | `TEXT NOT NULL CHECK (kind IN ('chat', 'command'))` | |
| `content` | `TEXT NOT NULL` | the question, or the command line (`/show tomorrow tennis`) |
| `reply` | `TEXT NULL` | the bot's answer (`chat` only) |
| `created` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | |

Index `(user_id, chat_id, created DESC)`.

Booking activity is **not** copied: it is read from `reservations` (count, last booking: date,
court, sport). The table fills from the bookings sub-project; until then the summary is empty.

`scripts/db_init.py` applies every `migrations/*.sql` in name order (all are idempotent:
`IF NOT EXISTS`).

### 4.2 `history.py` — the `user_history` step

```python
@dataclass
class UserContext:
    name: str | None          # preferred_name if consent, else None
    level: int | None
    bookings: str | None      # one line, e.g. "3 bookings via the bot, last: 2026-10-25 Badminton 2 18:00"
    commands: list[str]       # last 5 command lines, oldest first: "[2026-10-28 13:50] /show jutro"
    turns: list[tuple[str, str, str]]  # (stamp, question, reply), oldest first

async def load(db, user: dict, chat_id: int, today: date) -> UserContext
async def save_turn(db, user_id: int, chat_id: int, question: str, reply: str) -> None
async def save_command(db, user_id: int, chat_id: int, line: str) -> None
async def forget(db, user_id: int) -> None
```

- `turns`: rows of `kind='chat'` for `(user_id, chat_id)` created today (Warsaw); if none, the
  last 5. Per user **and** per chat: in a group, the bot sees only that user's own exchanges there.
- Without `memory_consent is true`, `load` returns an empty context and the `save_*` functions
  do nothing (the check lives in `history.py`, so callers can't forget it).
- Loading is a deterministic step, not a tool the model decides to call: the free models are weak
  at tool calling and the freellmpool fallback (`FunctionModel`) doesn't pass tools at all. The
  model gets tools only for the rare profile updates (§4.5 step 6).

### 4.3 Using it in the LLM call (`llm.py`)

- **Timestamps** let the model reconstruct the order of events. Format `[YYYY-MM-DD HH:MM]`,
  Europe/Warsaw local time (sortable as text), from `user_activity.created`. They go in front of
  every past question, every command line and the current question; never on the bot's replies
  (so the model doesn't start writing them). Instruction: "Messages start with their time
  [YYYY-MM-DD HH:MM, Warsaw]; don't write timestamps in your reply."

- `turns` become Pydantic AI `message_history` (`ModelRequest(UserPromptPart)` /
  `ModelResponse(TextPart)` pairs), so every model in the fallback chain sees them as real turns.
- `name`, `level`, `bookings`, `commands` go into a dynamic instructions block
  (`@agent.instructions` with `deps=UserContext`), e.g.
  "The user prefers to be called Ola. Level 2 of 5 (1 beginner, 5 pro). Recent commands: …".
  Instruction to the model: address the user by name, politely; pitch answers to the level.
- `llm.answer(text, model, ctx)`; the freellmpool adapter already forwards instructions and
  history turns, and is extended to pass tool definitions and tool calls/results (freellmpool's
  `achat(tools=...)`), so the profile tools, and later agentic RAG tools, work on the last fallback
  too (best-effort: keyless models vary in tool-calling quality).

### 4.4 Where it hooks in (`bot.py`)

- Every update upserts the `users` row (existing `Db.upsert_user`) and opens one Neon connection
  for the update (passed to handlers as `db`), replacing the per-command connect in `/show`.
- Commands: an outer middleware on message commands calls `save_command` after the handler ran.
- Chat: `load` → `llm.answer` → reply sent → `save_turn`. If the LLM fails, nothing is saved.

### 4.5 Consent and onboarding

Only in **private** chats. In a group, a user with `memory_consent IS NULL` gets no prompt (no
group spam) and is treated as "no consent" (nothing stored) until they answer privately. Once they
have consented, their memory works in groups too.

1. `/start`, or the first private message of a user with `memory_consent IS NULL`: the welcome
   text (for `/start`) plus the consent question, inline keyboard
   `consent:yes` / `consent:no`. Text (all three languages): "keep your conversation memory?",
   what that means (recent messages and commands, name, level, booking summary), why, and that
   `/forgetme` erases it. The first message itself is still answered (without memory).
2. `consent:no` → `memory_consent=false`; short acknowledgement.
3. `consent:yes` → `memory_consent=true`, `onboarding='name'`; ask "How should I call you?" with a
   button `name:keep` labelled with the Telegram first name.
4. Next private text message while `onboarding='name'` (or `name:keep`) → `preferred_name`, clear
   `onboarding`; then the level question with buttons `level:1` … `level:5`
   (1 total beginner … 5 pro).
5. `level:N` → store; short thanks using the name.
6. Later changes in plain text ("call me Kasia", "I'm level 3 now"): the model updates the profile
   through two agent tools, `set_name(name)` and `set_level(level: 1..5)`, registered only for
   users with consent. Tools write straight to `users` and the reply confirms the change.
   If the answer comes from a model without tool support (freellmpool fallback), the change
   simply doesn't happen that time; the user can repeat it.
7. `/memory`: shows what is stored (name, level, booking summary, number of saved messages and
   commands). Without consent it says nothing is stored and shows the consent question again.
8. `/forgetme`: delete all `user_activity` rows of the user, clear `preferred_name`, `level`,
   `onboarding`, set `memory_consent=false`. Reply with confirmation.
9. `/unreg` (TwojTenis disconnect, when built) calls the same `history.forget`, so unregistering
   also wipes the user's history and profile.

Callback queries are answered (`answerCallbackQuery`) and must come from the same user the prompt
was for (callback `from.id` = message's target user; in private chats that is automatic).

### 4.6 Retention

`user_activity` rows older than 30 days are deleted by the refresh job (it already runs every
30 min). 30 days keeps the "last 5" fallback useful after a break; the context itself only ever uses
today or the last 5.

## 5. Errors

- Loading history fails (Neon down): answer without history, log a warning. Saving fails: log;
  the user already has the reply.
- A row is too long for the context: each `content`/`reply` is cut to 1 000 characters when loaded.

## 6. Testing

- Unit: `history.load` selection (today vs last 5, per user and chat, consent gating) with a fake
  db; instructions text from a `UserContext`; onboarding transitions (consent yes/no, name, level,
  `/forgetme`, `/memory`, the `set_name`/`set_level` tools) with fake messages/callbacks, as in `tests/test_bot.py`.
- Integration (`-m integration`, Neon branch): migration 002, `user_activity` queries, cascade on
  user delete, 30-day cleanup.
- i18n test covers the new keys in en/pl/ru.

## 7. Calls made by the designer (check these)

- Profile lives in `users` columns, history in one `user_activity` table (no separate profile
  table).
- History is per user per chat.
- Consent is asked only in private chats.
- 30-day retention.
- Commands: `/memory` (show) and `/forgetme` (erase); `/unreg` erases too. Profile changes in
  plain text via two model tools (`set_name`, `set_level`), best-effort on models without tools.
