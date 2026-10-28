# Chat History and User Memory Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** With the user's consent, the bot remembers today's conversation (or the last 5 exchanges), recent commands, and a small profile (preferred name, level 1–5, booking summary), and uses them in every LLM answer.

**Architecture:** Neon gets migration `002` (profile columns on `users`, table `user_activity`). `history.py` is the `user_history` step: `load` builds a `UserContext` before the LLM call, `save_turn`/`save_command` write after the reply; every function is a no-op without consent. `llm.py` turns the context into Pydantic AI `message_history` plus dynamic instructions, and exposes `set_name`/`set_level` tools for consenting users; the freellmpool adapter learns to pass tools. `bot.py` gets one DB connection per update (middleware), the consent onboarding, `/start`, `/help`, `/memory`, `/forgetme`.

**Tech Stack:** Python 3.13+, aiogram 3, Pydantic AI 2.63 (`FallbackModel`, `FunctionModel`), freellmpool 0.13, psycopg 3 async, Neon Postgres, pytest + pytest-asyncio, ruff.

**Spec:** `docs/superpowers/specs/2026-10-28-chat-history-design.md`

## Global Constraints

- One consent (`users.memory_consent is true`) gates **all** storage and loading: activity, profile, booking summary. `NULL` or `false` → store nothing, load nothing.
- History context: `kind='chat'` rows for `(user_id, chat_id)` created today in Europe/Warsaw (`dates.WARSAW`); if none, the last 5. Oldest first.
- Command context: last 5 `kind='command'` rows for `(user_id, chat_id)`, oldest first.
- Each `content`/`reply` cut to 1 000 characters when loaded.
- Timestamps shown to the model: `[YYYY-MM-DD HH:MM]` in Europe/Warsaw local time (`history.stamp`), on past questions, command lines and the current question; never on bot replies.
- Level is an integer 1–5 (1 = total beginner, 5 = pro). DB `CHECK (level BETWEEN 1 AND 5)`.
- Consent and onboarding prompts only in private chats (`message.chat.type == "private"`).
- Commands: `/start`, `/help`, `/memory`, `/forgetme`. No `/name`, no `/level`.
- `user_activity` rows older than 30 days are deleted by the refresh job.
- All user-facing text via `i18n.t(key, lang, ...)`, keys in `en.toml`, `pl.toml`, `ru.toml` with identical placeholders (enforced by `tests/test_i18n.py`); real newlines, no `\n`.
- Replies use Telegram HTML (bot default); anything user-typed shown back (names) goes through `html.escape`.
- Gate before every commit: `uv run ruff check && uv run ruff format --check && uv run pytest`.

## Review Focus

1. User sends a command (`/show tomorrow`) while the bot waits for their name → the command runs normally; it does not become their name and onboarding keeps waiting.
2. Name with HTML characters or very long (`<b>Kasia & co</b>`, 500 chars) → stored cut to 64 chars, always shown escaped; Telegram never rejects the reply.
3. Stale or repeated button press (`consent:yes` twice, `level:3` after `/forgetme`) → no error, no duplicate prompts; `level:N` without consent is ignored with the `memory_off` text.
4. A group member who never consented mentions the bot → answered, nothing stored, no consent prompt in the group.
5. Warsaw day boundary: an exchange at 23:30 Warsaw yesterday (22:30 UTC) is not "today" at 00:30 Warsaw → the "last 5" fallback applies.

---

## File Structure

| File | Responsibility |
|---|---|
| `migrations/002_history.sql` (create) | `users` columns `memory_consent`, `preferred_name`, `level`, `onboarding`; table `user_activity` + index |
| `scripts/db_init.py` (modify) | apply all `migrations/*.sql` in name order |
| `src/badminton_bot/db.py` (modify) | SQL for profile, activity, booking summary, forget, cleanup |
| `src/badminton_bot/history.py` (create) | `UserContext`, `load`, `save_turn`, `save_command`, `forget`, `memory_summary` |
| `src/badminton_bot/llm.py` (modify) | deps, instructions from context, history → messages, tools, freellmpool tool passthrough |
| `src/badminton_bot/bot.py` (modify) | DB middleware, command logging, onboarding, `/start` `/help` `/memory` `/forgetme`, chat with history |
| `src/badminton_bot/handlers.py` (modify) | refresh job deletes old activity |
| `src/badminton_bot/locales/{en,pl,ru}.toml` (modify) | new texts |
| `docs/deploy.md`, `CLAUDE.md` (modify) | migration step, status |

---

### Task 1: Schema and DB access

**Files:**
- Create: `migrations/002_history.sql`
- Modify: `scripts/db_init.py`, `src/badminton_bot/db.py`
- Test: `tests/test_db.py` (integration, needs `TEST_DATABASE_URL`)

**Interfaces:**
- Produces (all `async`, methods on `Db`):
  - `update_user(user_id: int, **fields) -> dict` — `fields` ⊆ `{"memory_consent", "preferred_name", "level", "onboarding"}`; `ValueError` for any other key; sets `updated = now()`; returns the row.
  - `add_activity(user_id: int, chat_id: int, kind: str, content: str, reply: str | None = None) -> None`
  - `activity(user_id: int, chat_id: int, kind: str, *, since: datetime | None = None, limit: int = 5) -> list[dict]` — newest first; `since` filters `created >= since`; with `since` the limit is ignored (`limit` applies only without `since`).
  - `activity_count(user_id: int) -> int`
  - `booking_summary(user_id: int) -> dict | None` — `{"count": int, "date": date, "court": str, "sport": str, "time_start": time}` from `reservations` (status ≠ `cancelled`, latest by `date, time_start`), `None` when there are none.
  - `forget_user(user_id: int) -> None` — deletes the user's `user_activity`, sets `memory_consent=false`, `preferred_name/level/onboarding = NULL`.
  - `delete_old_activity(before: datetime) -> None`

- [ ] **Step 1: Write the failing integration tests** in `tests/test_db.py`; change the `db` fixture to execute every `migrations/*.sql` in sorted order.

```python
async def test_activity_newest_first_and_since(db):
    await db.upsert_user(id=1, chat_id=1, user_name="ola", full_name="Ola", lang="pl")
    for i in range(7):
        await db.add_activity(1, 1, "chat", f"q{i}", f"a{i}")
    await db.add_activity(1, 1, "command", "/show jutro")
    await db.add_activity(1, 99, "chat", "other chat", "x")
    rows = await db.activity(1, 1, "chat")
    assert [r["content"] for r in rows] == ["q6", "q5", "q4", "q3", "q2"]
    future = datetime.now(UTC) + timedelta(minutes=1)
    assert await db.activity(1, 1, "chat", since=future) == []
    assert len(await db.activity(1, 1, "chat", since=datetime(2000, 1, 1, tzinfo=UTC))) == 7
    assert await db.activity_count(1) == 9

async def test_update_user_profile_and_level_check(db):
    await db.upsert_user(id=2, chat_id=2, user_name="k", full_name="Kasia", lang="pl")
    row = await db.update_user(2, memory_consent=True, preferred_name="Kasia", level=3)
    assert (row["memory_consent"], row["preferred_name"], row["level"]) == (True, "Kasia", 3)
    with pytest.raises(psycopg.errors.CheckViolation):
        await db.update_user(2, level=6)
    with pytest.raises(ValueError):
        await db.update_user(2, lang="en")

async def test_forget_user_wipes_activity_and_profile(db):
    await db.upsert_user(id=3, chat_id=3, user_name="m", full_name="M", lang="en")
    await db.update_user(3, memory_consent=True, preferred_name="Max", level=4)
    await db.add_activity(3, 3, "chat", "q", "a")
    await db.forget_user(3)
    row = await db.update_user(3)  # no fields: just returns the row
    assert (row["memory_consent"], row["preferred_name"], row["level"]) == (False, None, None)
    assert await db.activity_count(3) == 0

async def test_booking_summary(db):
    await db.upsert_user(id=4, chat_id=4, user_name="b", full_name="B", lang="en")
    assert await db.booking_summary(4) is None
    # insert two reservations (one cancelled) directly with conn.execute, then:
    summary = await db.booking_summary(4)
    assert summary["count"] == 1 and summary["court"] == "Badminton 2"

async def test_delete_old_activity(db):
    await db.upsert_user(id=5, chat_id=5, user_name="o", full_name="O", lang="en")
    await db.add_activity(5, 5, "chat", "old", "a")
    await db.conn.execute("UPDATE user_activity SET created = now() - interval '31 days'")
    await db.add_activity(5, 5, "chat", "new", "a")
    await db.delete_old_activity(datetime.now(UTC) - timedelta(days=30))
    assert [r["content"] for r in await db.activity(5, 5, "chat")] == ["new"]
```

- [ ] **Step 2: Run, expect failures:** `uv run pytest -m integration tests/test_db.py -v` → FAIL (`user_activity` missing / `AttributeError`). Without `TEST_DATABASE_URL` the tests skip; then use a Neon branch URL.

- [ ] **Step 3: Write `migrations/002_history.sql`** exactly per spec §4.1 (`ALTER TABLE users ADD COLUMN IF NOT EXISTS …` ×4, `CREATE TABLE IF NOT EXISTS user_activity …` with `ON DELETE CASCADE` and `CHECK (kind IN ('chat','command'))`, `CREATE INDEX IF NOT EXISTS user_activity_user_chat_idx ON user_activity (user_id, chat_id, created DESC)`). Make `scripts/db_init.py` run `sorted(Path("migrations").glob("*.sql"))`.

- [ ] **Step 4: Implement the `Db` methods** listed in Interfaces. `update_user` builds `SET col = %(col)s` only from the whitelist (column names never come from input).

- [ ] **Step 5: Run** `uv run pytest -m integration tests/test_db.py -v` → PASS; then the full gate.

- [ ] **Step 6: Commit** `git commit -m "History schema: profile columns, user_activity, Db access"`

---

### Task 2: `history.py` — the user_history step

**Files:**
- Create: `src/badminton_bot/history.py`
- Test: `tests/test_history.py` (unit, fake db)

**Interfaces:**
- Consumes: Task 1 `Db` methods; `dates.WARSAW`.
- Produces:
  - `@dataclass UserContext: consent: bool; name: str | None; level: int | None; bookings: str | None; commands: list[str]; turns: list[tuple[str, str, str]]` with `UserContext.empty()` → `consent=False`, everything else empty/None. `turns` items are `(stamp, question, reply)`; `commands` items are `"{stamp} {line}"`.
  - `stamp(dt: datetime) -> str` → `"[2026-10-28 14:05]"` (Warsaw local).
  - `async load(db, user: dict, chat_id: int, now: datetime) -> UserContext` — `user` is the `users` row.
  - `async save_turn(db, user: dict, chat_id: int, question: str, reply: str) -> None`
  - `async save_command(db, user: dict, chat_id: int, line: str) -> None`
  - `async forget(db, user_id: int) -> None` (wraps `db.forget_user`)
  - `MAX_CHARS = 1000`, `NAME_MAX = 64`, `RETENTION = timedelta(days=30)`

- [ ] **Step 1: Write failing tests** (a `FakeDb` that records `add_activity` calls and serves `activity` rows from a list):

```python
async def test_no_consent_loads_and_saves_nothing(): ...
    # user {"id": 1, "memory_consent": None}: load → UserContext.empty(); save_turn/save_command → no add_activity calls
async def test_today_turns_oldest_first(): ...
    # rows created today in Warsaw → turns == [("[2026-10-28 09:00]","q1","a1"), ("[2026-10-28 09:05]","q2","a2")]
async def test_no_turns_today_falls_back_to_last_five(): ...
    # 'since' query returns []; the limit=5 query is used
async def test_warsaw_day_boundary(): ...
    # now = 2026-10-28 00:30 Warsaw; `since` passed to db.activity == 2026-10-27 23:00 UTC (midnight Warsaw, CET)
def test_stamp_is_warsaw_local_and_sortable():
    assert history.stamp(datetime(2026, 10, 28, 13, 5, tzinfo=UTC)) == "[2026-10-28 14:05]"  # CET
    assert history.stamp(datetime(2026, 7, 1, 12, 0, tzinfo=UTC)) == "[2026-07-01 14:00]"   # CEST
async def test_commands_carry_stamps(): ...
    # command row "/show jutro" created 2026-10-28 12:50 UTC → commands == ["[2026-10-28 13:50] /show jutro"]
async def test_long_rows_are_cut(): ...
    # 3000-char reply → len == MAX_CHARS
async def test_profile_and_bookings_line(): ...
    # preferred_name "Ola", level 2, booking_summary {...} → name "Ola", level 2,
    # bookings == "3 bookings via the bot, last: 2026-10-25 Badminton 2 18:00"
```

- [ ] **Step 2: Run** `uv run pytest tests/test_history.py -v` → FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement** per Interfaces. Midnight Warsaw = `datetime.combine(now.astimezone(WARSAW).date(), time(), WARSAW)`. Bookings line is English (it goes to the model, not the user).
- [ ] **Step 4: Run** → PASS; full gate.
- [ ] **Step 5: Commit** `git commit -m "history.py: user_history load/save, consent-gated"`

---

### Task 3: freellmpool adapter passes tools

**Files:**
- Modify: `src/badminton_bot/llm.py` (`_freellmpool`)
- Test: `tests/test_llm.py`

**Interfaces:**
- Consumes: Pydantic AI `AgentInfo.function_tools: list[ToolDefinition]` (`name`, `description`, `parameters_json_schema`); parts `ToolCallPart(tool_name, args, tool_call_id)`, `ToolReturnPart(tool_name, content, tool_call_id)`; freellmpool `achat(..., tools=[...])` → `Reply.message` (raw OpenAI assistant message, may hold `tool_calls`).
- Produces: `_freellmpool` maps
  - tool definitions → `[{"type": "function", "function": {"name", "description", "parameters"}}]`, passed only when non-empty;
  - history `ToolCallPart`s → assistant message `{"role": "assistant", "content": None, "tool_calls": [{"id", "type": "function", "function": {"name", "arguments": <json str>}}]}`; `ToolReturnPart` → `{"role": "tool", "tool_call_id", "content": <str>}`;
  - reply `message["tool_calls"]` → `ToolCallPart(name, arguments_json_str, id)` parts (text part only if `reply.text`).

- [ ] **Step 1: Write failing tests** with the existing `FakePool` (extend `achat` to record `kwargs` and to return a scripted sequence of replies):

```python
async def test_freellmpool_runs_a_tool_round_trip(fake_pool):
    # 1st reply: message={"tool_calls":[{"id":"c1","type":"function",
    #   "function":{"name":"echo","arguments":'{"x": 2}'}}]}, text=""
    # 2nd reply: text "done"
    # agent with @agent.tool_plain def echo(x: int) -> int: return x * 10
    # assert output == "done"
    # assert first call kwargs["tools"][0]["function"]["name"] == "echo"
    # assert second chat contains {"role": "tool", "tool_call_id": "c1", "content": "20"}
async def test_freellmpool_without_tools_sends_no_tools_key(fake_pool): ...
```

- [ ] **Step 2: Run** `uv run pytest tests/test_llm.py -v` → FAIL.
- [ ] **Step 3: Implement** the mapping in `_freellmpool`.
- [ ] **Step 4: Run** → PASS; full gate.
- [ ] **Step 5: Commit** `git commit -m "freellmpool adapter: pass tools and tool results"`

---

### Task 4: LLM uses the context; profile tools

**Files:**
- Modify: `src/badminton_bot/llm.py`
- Test: `tests/test_llm.py`

**Interfaces:**
- Consumes: Task 2 `UserContext`; Task 1 `Db.update_user`.
- Produces:
  - `@dataclass ChatDeps: ctx: history.UserContext; db: Any; user_id: int`
  - `agent = Agent(..., deps_type=ChatDeps)`; dynamic `@agent.instructions` → `profile_instructions(ctx: UserContext) -> str` (pure function, tested directly), empty string when `ctx.consent` is false.
  - Tools (`@agent.tool`, hidden unless `ctx.consent` via the tool's `prepare`): `set_name(name: str) -> str` (strip, cut to `history.NAME_MAX`, `db.update_user(preferred_name=…)`, also updates `ctx.name`), `set_level(level: int) -> str` (1–5 else return an error string the model can relay; `db.update_user(level=…)`).
  - `async answer(text: str, model: Model, deps: ChatDeps, now: datetime) -> str` — passes `message_history` built from `deps.ctx.turns` (`ModelRequest([UserPromptPart(f"{stamp} {q}")])`, `ModelResponse([TextPart(a)])` per turn); the current question is sent as `f"{history.stamp(now)} {text}"`.

`profile_instructions` copy (exact, English, joined with spaces, parts omitted when empty):
`"The user prefers to be called {name}; address them by name, politely."` · `"Their playing level is {level} of 5 (1 = total beginner, 5 = pro); pitch advice to it."` · `"Their bookings: {bookings}."` · `"Their recent commands: {', '.join(commands)}."` · always (also without consent, since the current question is stamped): `"Messages start with their time [YYYY-MM-DD HH:MM, Warsaw]; don't write timestamps in your reply."` · and, with consent, always: `"If they ask to be called differently or say their level changed, use set_name or set_level."`

- [ ] **Step 1: Write failing tests:**

```python
def test_profile_instructions():
    ctx = UserContext(consent=True, name="Ola", level=2, bookings=None, commands=["/show jutro"], turns=[])
    text = llm.profile_instructions(ctx)
    assert "called Ola" in text and "level is 2 of 5" in text and "/show jutro" in text
    assert "don't write timestamps" in llm.profile_instructions(UserContext.empty())
    assert "called" not in llm.profile_instructions(UserContext.empty())

async def test_history_turns_reach_the_model():
    # FunctionModel that records `messages`; ctx.turns=[("[2026-10-28 09:00]","q1","a1")], now=2026-10-28 08:30 UTC
    # assert the model saw UserPromptPart "[2026-10-28 09:00] q1", TextPart "a1" (no stamp),
    # then UserPromptPart "[2026-10-28 09:30] <question>"

async def test_set_level_tool_updates_db():
    # FunctionModel: 1st call returns ToolCallPart("set_level", {"level": 4}), 2nd returns text
    # FakeDb records update_user(7, level=4); output is the text
async def test_tools_hidden_without_consent():
    # FunctionModel asserts info.function_tools == [] when ctx.consent is False
```

- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; full gate.
- [ ] **Step 5: Commit** `git commit -m "LLM: history as messages, profile instructions, set_name/set_level tools"`

---

### Task 5: Bot wiring — DB per update, history in chat, command log, refresh cleanup

**Files:**
- Modify: `src/badminton_bot/bot.py`, `src/badminton_bot/handlers.py`
- Test: `tests/test_bot.py`, `tests/test_handlers.py`

**Interfaces:**
- Consumes: Tasks 1, 2, 4.
- Produces:
  - Outer middleware on `dp.update` (`DbMiddleware`): opens `Db.connect(database_url)`, upserts the user from `event_from_user` (`lang_of`, `chat_id` only for private chats), puts `db` and `user` (the row) into handler data, closes the connection in `finally`. Handlers take `db: Db, user: dict`; `show_command` stops connecting itself.
  - Command logging: middleware on `router.message` for text starting with `/`: after the handler, `history.save_command(db, user, chat.id, message.text)`.
  - `chat`: `ctx = await history.load(...)` (on exception: log warning, `UserContext.empty()`), `llm.answer(text, llm_model, ChatDeps(ctx, db, user["id"]), now)`, reply, then `history.save_turn(...)` (on exception: log). Nothing saved when the LLM fails.
  - `handlers._refresh` also calls `db.delete_old_activity(now - history.RETENTION)`.

- [ ] **Step 1: Write failing tests:** chat saves the turn after the reply (fake db, fake llm); chat with failing `history.load` still answers; LLM failure saves nothing; refresh calls `delete_old_activity` (extend `FakeDb` in `tests/test_handlers.py`).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; full gate.
- [ ] **Step 5: Commit** `git commit -m "Bot: one DB connection per update, chat history, command log, 30-day cleanup"`

---

### Task 6: Consent onboarding, /start, /help, /memory, /forgetme

**Files:**
- Modify: `src/badminton_bot/bot.py`, `src/badminton_bot/locales/{en,pl,ru}.toml`
- Test: `tests/test_bot.py`

**Interfaces:**
- Consumes: Tasks 1, 2, 5 (`db`, `user` in handler data).
- Produces: handlers and callback data
  - `consent:yes` / `consent:no`, `name:keep`, `level:1` … `level:5` (`F.data` filters; every callback ends with `callback.answer()`).
  - `/start` → `start` text + consent question if `memory_consent is None`.
  - First private non-command message with `memory_consent is None` → answered as usual, then the consent question.
  - `onboarding == "name"`: next private **non-command** text → `preferred_name` (cut to `NAME_MAX`), `onboarding=None`, then level question. Checked before `chat`; commands bypass it (Review Focus 1).
  - `level:N` without consent → `memory_off` text, nothing stored (Review Focus 3).
  - `/memory` → `memory_show` (name, level, bookings, count) with consent, else `memory_off` + consent question.
  - `/forgetme` → `history.forget` → `forgot` text.
  - `/help` → `help` text (updated).
- Locale keys (en shown; pl/ru translated, same placeholders):

```toml
consent_ask = """🧠 Shall I keep your conversation memory?
With it I remember today's chat (or our last 5 messages), your recent commands, how you like to be called, your level and your bookings, so I can help you better.
You can see it with /memory and erase it any time with /forgetme."""
consent_yes = "✅ Yes, remember"
consent_no = "🙅 No, thanks"
consent_off = "👌 OK, I won't remember anything. Each message stands on its own."
ask_name = "How should I call you?"
name_keep = "Call me {name}"
ask_level = "Nice to meet you, {name}! What's your level, from 1 (total beginner) to 5 (pro)?"
level_saved = "👍 Got it, {name}: level {level}. Tell me any time if your level or name changes."
memory_show = """<b>🧠 What I remember</b>
Name: {name}
Level: {level}
Bookings: {bookings}
Saved messages and commands: {count}
/forgetme erases all of it."""
memory_off = "🧠 I don't keep any memory for you."
forgot = "🗑 Done: your history, name and level are erased and memory is off."
```

`help` gains: `/memory — what I remember about you` and `/forgetme — erase it`.

- [ ] **Step 1: Write failing tests** (fake messages/callbacks as in `tests/test_bot.py`): `/start` shows consent buttons when NULL and not when answered; consent yes → name question with `name:keep` labelled with Telegram first name; typed name `<b>Kasia & co</b>` stored and echoed escaped (Review Focus 2); `/show` while waiting for name does not set the name (RF 1); `consent:yes` twice → one name prompt each, no error; `level:3` without consent → `memory_off` (RF 3); group message from NULL-consent user → no consent prompt (RF 4); `/forgetme` calls `forget_user`; `/memory` lists the stored values.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement** handlers and locale keys. **Step 4: Run** → PASS; full gate (includes `tests/test_i18n.py`).
- [ ] **Step 5: Commit** `git commit -m "Consent onboarding, /start, /help, /memory, /forgetme"`

---

### Task 7: Docs, migration on Neon, live check

**Files:**
- Modify: `docs/deploy.md`, `CLAUDE.md`, spec status line

- [ ] **Step 1:** `docs/deploy.md`: "Neon" step says `db_init.py` applies all migrations; add an upgrade note "after pulling a new migration: `uv run scripts/db_init.py "<direct url>"` (idempotent)". `CLAUDE.md` status: chat history and memory shipped. Spec status → "implemented".
- [ ] **Step 2:** Apply migration 002 to Neon with the direct URL (ask the user for it or for permission to read it); verify `\d user_activity`.
- [ ] **Step 3:** Local polling run with the test bot (`uv run python -m badminton_bot.bot`): `/start` → yes → name → level; ask two questions, then "what did I ask first?"; "call me Ola"; `/memory`; `/forgetme`; `/memory`.
- [ ] **Step 4:** Full gate; commit `git commit -m "Docs: migration 002, history shipped"`; push branch, open PR.
