# Weekly Attendance Poll Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The bot posts and pins a weekly attendance poll in the group chat, stops it at the deadline, and DMs the admins a headcount with a court recommendation.

**Architecture:** A `polls.py` module holds the template (frozen dataclasses in a dict keyed by poll id) and the pure logic (slot date, poll body, tally, verdict, admin text). Two new Lambda handlers, `poll_post` and `poll_close`, are fired by two EventBridge Scheduler rules per template (Warsaw time) with `{"poll": "<id>"}` as input. State is one Neon table, `weekly_polls`. Telegram is called with plain `urllib` (no aiogram import).

**Tech Stack:** Python 3.13, psycopg 3 (async), AWS CDK (`aws_scheduler`), pytest + moto, ruff.

**Spec:** `docs/superpowers/specs/2026-11-29-weekly-poll-design.md`

## Global Constraints

- Time zone `Europe/Warsaw` for every date and schedule (`dates.WARSAW`, `TimeZone.EUROPE_WARSAW`).
- No LLM, no new dependency, no aiogram import in the poll path.
- The poll is non-anonymous (`is_anonymous: false`); the bot stops it itself with `stopPoll` (no `close_date`).
- Pinning is optional, off by default (`PollTemplate.pin = False`): many groups do not give bots admin rights. When enabled and the bot lacks the right, the poll still posts and the admins get a warning DM.
- The bot never books or cancels; it only sends the admin DM. A failed admin DM is logged, never raised and never posted to the group.
- Chat id comes from SSM `/badminton-bot/poll_chat_id`.
- Telegram limits: question 1-300 chars, 1-12 options.
- Style: ruff clean (`uv run ruff check && uv run ruff format --check`), tests next to existing ones in `tests/`.
- Admin ids: the template's `admin_ids` if set, else SSM `admin_ids` (`Config.admin_ids`). (Deviation from the spec's "per config": a template override that defaults to the SSM value, so the single chat needs no duplicate list.)

## Review Focus

1. Scheduler fires `poll_post` twice for the same week: exactly one poll, no second `sendPoll` (Task 4).
2. `poll_close` fires with no open poll (never posted, or already closed): logs and returns, no error, no DM (Task 4).
3. `stopPoll` fails because an admin already stopped the poll: row marked closed, admins told "no tally", no exception (Task 4).
4. Pinning enabled but the bot lacks the pin right: poll is still stored and the admins get a warning DM; with pinning off (default) no `pinChatMessage` call is made (Task 4).
5. One admin's DM fails (never pressed `/start`): the others are still notified, no exception (Task 4).
6. Zero votes and "Yes +1" weighting: 0 players gives the cancel verdict; weights count 2 (Task 1).

---

### Task 1: Template and pure poll logic

**Files:**
- Create: `src/badminton_bot/polls.py`
- Test: `tests/test_polls.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) PollTemplate` with fields and defaults: `id: str`, `lang: str = "en"`, `game_weekday: int = 5` (Mon=0), `start: time = time(19, 0)`, `end: time = time(21, 0)`, `post_weekday: int = 6`, `post_time: time = time(20, 0)`, `close_weekday: int = 4`, `close_time: time = time(12, 0)`, `courts_booked: int = 2`, `players_per_court: int = 4`, `borderline_extra: int = 3`, `book_extra: int = 4`, `min_players: int = 5`, `pin: bool = False`, `admin_ids: frozenset[int] | None = None`, `question: str` (format string with `{date}`, `{start}`, `{end}`), `options: tuple[tuple[str, int], ...]` (label, players the option counts for), `texts: dict[str, str]` (admin message per verdict key `ok|borderline|book|cancel`, format fields `{date}`, `{players}`, `{courts}`, `{capacity}`, `{extra}`).
  - `TEMPLATES: dict[str, PollTemplate]` with one entry `"sat-badminton"`: question `"Błonia Sport, two courts\n\n{date} {start}-{end}"`, options `(("Yes ✅", 1), ("Yes +1 ✅✅", 2), ("No 😢", 0))`, English admin texts.
  - `CRON_DAYS: tuple[str, ...] = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")`.
  - `slot_date(t: PollTemplate, now: datetime) -> date`: the next `game_weekday` on or after today's Warsaw date.
  - `build_poll(t: PollTemplate, slot: date, chat_id: int) -> dict`: the `sendPoll` JSON body (`chat_id`, `question`, `options: [{"text": label}]`, `is_anonymous: False`, `allows_multiple_answers: False`).
  - `players(t: PollTemplate, counts: list[int]) -> int`: sum of `voter_count × weight`, option by index.
  - `verdict(t: PollTemplate, players: int) -> str`: one of `"cancel" | "book" | "borderline" | "ok"`, checked in that order: `players < min_players` → cancel; `extra = players − capacity` with `extra >= book_extra` → book; `extra >= borderline_extra` → borderline; else ok.
  - `admin_text(t: PollTemplate, slot: date, players: int) -> str`: the `texts[verdict]` formatted.

- [ ] **Step 1: Write the failing tests** in `tests/test_polls.py` (import `from badminton_bot import polls` and `TEMPLATES["sat-badminton"]` as `T`):
  - `test_slot_date_from_sunday_evening`: `now = datetime(2026, 11, 29, 19, 0, tzinfo=UTC)` (Sunday 20:00 Warsaw) → `date(2026, 12, 5)`. Same for summer: `datetime(2026, 7, 5, 18, 0, tzinfo=UTC)` → `date(2026, 7, 11)`.
  - `test_slot_date_on_game_day_is_today`: Saturday noon → that Saturday.
  - `test_build_poll`: for slot `date(2026, 11, 28)` the body has `question == "Błonia Sport, two courts\n\n28.11 19:00-21:00"`, three option texts in order, `is_anonymous is False`, `chat_id` passed through, question ≤ 300 chars.
  - `test_players_weights`: `players(T, [7, 1, 3]) == 9`; `players(T, [0, 0, 0]) == 0`.
  - `test_verdict_thresholds`: with 2 courts (capacity 8): 4 → `cancel`, 5 → `ok`, 8 → `ok`, 10 → `ok`, 11 → `borderline`, 12 → `book`, 0 → `cancel`.
  - `test_admin_text_example`: `admin_text(T, date(2026, 11, 28), 9)` contains `"28.11"`, `"9"` and the capacity `"8"`, and equals `T.texts["ok"].format(...)`.

- [ ] **Step 2: Run** `uv run pytest tests/test_polls.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement `polls.py`** per the Interfaces block. `slot_date` uses `dates.today(now)` and `(game_weekday - today.weekday()) % 7`. Admin texts are plain English strings (no HTML), one sentence each, stating players, capacity and the action (`book` and `cancel` texts mention the Friday 19:00 deadline).
- [ ] **Step 4: Run** `uv run pytest tests/test_polls.py -v` and `uv run ruff check && uv run ruff format --check`. Expected: PASS, clean.
- [ ] **Step 5: Commit** `git add src/badminton_bot/polls.py tests/test_polls.py && git commit -m "Add weekly poll template and pure logic"`

### Task 2: Telegram helper

**Files:**
- Create: `src/badminton_bot/telegram.py`
- Test: `tests/test_telegram.py`

**Interfaces:**
- Produces:
  - `class TelegramError(Exception)` with `.description: str`.
  - `def call(token: str, method: str, body: dict) -> dict`: POSTs JSON to `https://api.telegram.org/bot{token}/{method}` with `urllib.request`, timeout 10 s, returns the `result` value. On an HTTP error or `ok: false`, raises `TelegramError(description)` using the `description` field of the JSON body (HTTP errors carry the body; fall back to the exception text).

- [ ] **Step 1: Write the failing tests**, monkeypatching `badminton_bot.telegram.urllib.request.urlopen`:
  - `test_call_returns_result`: fake response body `{"ok": true, "result": {"message_id": 7}}` → `call("1:a", "sendPoll", {"x": 1}) == {"message_id": 7}`; the request URL ends with `/bot1:a/sendPoll` and the sent JSON equals the body.
  - `test_call_raises_with_description`: `HTTPError` (code 400) whose body is `{"ok": false, "description": "Bad Request: poll has already been closed"}` → `pytest.raises(TelegramError)` and `.description` is that text.
- [ ] **Step 2: Run** `uv run pytest tests/test_telegram.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement `telegram.py`** per Interfaces.
- [ ] **Step 4: Run** the tests and ruff. Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Add small urllib Telegram client for scheduled jobs"` (add both files).

### Task 3: Table, Db methods, SSM chat id

**Files:**
- Create: `migrations/004_weekly_polls.sql`
- Modify: `src/badminton_bot/db.py` (add methods to `Db`), `src/badminton_bot/config.py` (add `poll_chat_id`)
- Test: `tests/test_db.py` (integration, existing `db` fixture), `tests/test_config.py`

**Interfaces:**
- Produces:
  - Table `weekly_polls(id BIGSERIAL PK, poll_id TEXT NOT NULL, slot_date DATE NOT NULL, chat_id BIGINT NOT NULL, message_id BIGINT NOT NULL, players INT, closed_at TIMESTAMPTZ, created TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE (poll_id, slot_date))`, written with `CREATE TABLE IF NOT EXISTS` like the other migrations.
  - `Db.weekly_poll_exists(poll_id: str, slot: date) -> bool`
  - `Db.add_weekly_poll(poll_id: str, slot: date, chat_id: int, message_id: int) -> None` (`ON CONFLICT DO NOTHING`)
  - `Db.open_weekly_poll(poll_id: str) -> dict | None`: the row with `closed_at IS NULL` and the latest `slot_date`
  - `Db.close_weekly_poll(row_id: int, players: int | None) -> None`: sets `closed_at = now()` and `players`
  - `Config.poll_chat_id: int = 0`, read from optional SSM param `poll_chat_id` (`int(...)` of the value; absent → 0). Add `"poll_chat_id"` to `_OPTIONAL`.

- [ ] **Step 1: Write the failing tests.**
  - `tests/test_config.py::test_poll_chat_id`: `_load_with(monkeypatch, {}).poll_chat_id == 0`; `_load_with(monkeypatch, {"poll_chat_id": "-100123"}).poll_chat_id == -100123`.
  - `tests/test_db.py::test_weekly_poll_lifecycle`: `weekly_poll_exists("p", DAY)` is False; after `add_weekly_poll("p", DAY, -1, 10)` it is True; a second `add_weekly_poll` with another `message_id` does not raise and does not change the row; `open_weekly_poll("p")["message_id"] == 10`; after `close_weekly_poll(row["id"], 9)`, `open_weekly_poll("p") is None`; adding a newer slot gives `open_weekly_poll` that newer row.
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py -v` (FAIL) and, if `TEST_DATABASE_URL` is set, `uv run pytest -m integration tests/test_db.py -k weekly -v` (FAIL).
- [ ] **Step 3: Implement** the migration, the `Db` methods (SQL as module-level constants where it matches the file's style) and the config field.
- [ ] **Step 4: Run** the same commands plus ruff. Expected: PASS (the integration test skips without `TEST_DATABASE_URL`; run it against the Neon `test` branch before finishing, per `docs/deploy.md`).
- [ ] **Step 5: Commit** `git commit -m "Add weekly_polls table, Db methods and poll_chat_id"`.

### Task 4: Handlers `poll_post` and `poll_close`

**Files:**
- Modify: `src/badminton_bot/handlers.py` (imports `polls`, `telegram`, adds handlers)
- Test: `tests/test_handlers.py` (extend `FakeDb`; fixture `fake_db` already patches `Db.connect` and `config.load`, so give its `Config` a `poll_chat_id=-100` and `admin_ids=frozenset({1, 2})` as needed)

**Interfaces:**
- Consumes: Task 1 (`polls.TEMPLATES`, `slot_date`, `build_poll`, `players`, `admin_text`), Task 2 (`telegram.call`, `telegram.TelegramError`), Task 3 (`Db` methods, `Config.poll_chat_id`).
- Produces:
  - `poll_post(event, context)` and `poll_close(event, context)`: Lambda entry points reading `event["poll"]` (template id; unknown id raises `KeyError`).
  - `poll_post` flow: connect Db; `slot = polls.slot_date(t, datetime.now(UTC))`; if `weekly_poll_exists` → log and return; `telegram.call(token, "sendPoll", build_poll(...))` → `message_id`; only if `t.pin`: `pinChatMessage` (`disable_notification: false`) inside try/except `TelegramError` → on failure log a warning and DM every admin "could not pin the poll"; then `add_weekly_poll`. Always close Db.
  - `poll_close` flow: `open_weekly_poll(t.id)`; none → log and return; `stopPoll(chat_id, message_id)` → `result["options"][i]["voter_count"]`; on `TelegramError` whose description contains "already been closed" → DM admins "poll for DD.MM was already closed, no tally", `close_weekly_poll(row_id, None)`, return; any other `TelegramError` is re-raised (alarm). Otherwise `n = polls.players(...)`, DM `polls.admin_text(...)` to each admin, then `close_weekly_poll(row_id, n)`.
  - Private helper `_dm_admins(token: str, admins: frozenset[int], text: str) -> None`: `sendMessage` per admin, catching `TelegramError` per admin and logging an error (admin id and description). Admins = `t.admin_ids` if not None else `cfg.admin_ids`.

- [ ] **Step 1: Write the failing tests** (monkeypatch `handlers.telegram.call` with a recorder returning canned results; extend `FakeDb` with `weekly_poll_exists`, `add_weekly_poll`, `open_weekly_poll`, `close_weekly_poll`; freeze time by monkeypatching `handlers.polls.slot_date` to return `date(2026, 12, 5)`):
  - `test_poll_post_sends_and_stores_without_pin`: default template → only `sendPoll`; the stored row has the chat id, message id and slot; Db closed.
  - `test_poll_post_pins_when_enabled`: template swapped via `dataclasses.replace(T, pin=True)` in `handlers.polls.TEMPLATES` → calls in order `sendPoll`, `pinChatMessage`.
  - `test_poll_post_twice_posts_once` (Review Focus 1): second run with the row already existing makes no Telegram call.
  - `test_poll_post_pin_failure_still_stores_and_warns_admins` (4): with `pin=True`, `pinChatMessage` raises `TelegramError`; the row is stored; every admin got a `sendMessage`.
  - `test_poll_close_tallies_and_notifies`: open row, `stopPoll` returns options with `voter_count` `[7, 1, 3]` → each admin gets one `sendMessage` whose text contains `"9"`; row closed with players 9.
  - `test_poll_close_without_open_poll_is_noop` (2): no Telegram call, no exception.
  - `test_poll_close_already_closed_poll` (3): `stopPoll` raises `TelegramError("Bad Request: poll has already been closed")` → admins told, row closed with `None`, no exception.
  - `test_poll_close_other_telegram_error_raises`: any other `TelegramError` propagates.
  - `test_failed_dm_does_not_stop_other_admins` (5): `sendMessage` to admin 1 raises, admin 2 still gets the message, no exception, row still closed.
  - `test_unknown_poll_id_raises`: `event={"poll": "nope"}` → `KeyError`.
- [ ] **Step 2: Run** `uv run pytest tests/test_handlers.py -v`. Expected: FAIL on the new tests.
- [ ] **Step 3: Implement** the two handlers following the `refresh` pattern (sync entry point → `asyncio.run(async impl)`, `try/finally` closing Db, JSON-friendly `log.info(..., extra={...})`). Blocking `urllib` calls inside the coroutine are fine: nothing else runs concurrently. Add `# ponytail: one SSM poll_chat_id; per-chat ids when a second chat is added`.
- [ ] **Step 4: Run** `uv run pytest tests/test_handlers.py -v` then the whole `uv run pytest` and ruff. Expected: PASS, clean.
- [ ] **Step 5: Commit** `git commit -m "Add poll_post and poll_close Lambda handlers"`.

### Task 5: CDK schedules and Lambdas

**Files:**
- Modify: `infra/stack.py`
- Test: `tests/test_infra.py`

**Interfaces:**
- Consumes: `polls.TEMPLATES`, `polls.CRON_DAYS`, `handlers.poll_post|poll_close` names.
- Produces: per template, two `scheduler.Schedule`s (post and close). Both use `ScheduleExpression.cron(minute, hour, week_day=<CRON_DAYS[...]>, time_zone=TimeZone.EUROPE_WARSAW)` from the template's `post_*` / `close_*` fields and a target `targets.LambdaInvoke(fn, input=scheduler.ScheduleTargetInput.from_object({"poll": t.id}))`. Two functions, `PollPost` and `PollClose` (`function(name, handler, 60, memory=256)`, `configure_async_invoke(retry_attempts=0)`), both in the error-alarm loop with the worker and webhook.

- [ ] **Step 1: Update the failing test** in `tests/test_infra.py`: Lambda count 3 → 5; `EventInvokeConfig` with `MaximumRetryAttempts: 0` count 2 → 4; add `has_resource_properties("AWS::Scheduler::Schedule", {"ScheduleExpression": "cron(0 20 ? * SUN *)", "ScheduleExpressionTimezone": "Europe/Warsaw"})` and the same for `"cron(0 12 ? * FRI *)"`; add handler assertions for `badminton_bot.handlers.poll_post` and `poll_close`. (If the synthesized expression differs in spelling, copy the exact synthesized value and keep the meaning: Sunday 20:00 and Friday 12:00.)
- [ ] **Step 2: Run** `uv run pytest tests/test_infra.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** in `stack.py`: a loop over `polls.TEMPLATES.values()` creating the schedules (construct ids include `t.id`, e.g. `f"PollPost-{t.id}"`). Keep the existing alarms; extend the `for fn in (worker, webhook)` tuple.
- [ ] **Step 4: Run** `uv run pytest tests/test_infra.py -v`, the full suite and ruff. Expected: PASS.
- [ ] **Step 5: Commit** `git commit -m "Schedule weekly poll post and close"`.

### Task 6: Docs and rollout

**Files:**
- Modify: `docs/deploy.md`, `CLAUDE.md` (Status paragraph)

- [ ] **Step 1: Document in `docs/deploy.md`:** the two new Lambdas (`PollPost` Sunday 20:00, `PollClose` Friday 12:00, Warsaw); SSM `poll_chat_id` (String, the group's chat id, negative for groups) with the `put-parameter` command in the style of the existing ones; migration `004` (re-run `scripts/db_init.py` before deploying); that pinning is optional (`pin=True` in the template; the bot then needs the "pin messages" admin right, otherwise the admins get a warning DM); that admins must have started the bot to receive DMs (failed DMs are only logged); how to add another chat later (new `TEMPLATES` entry, per-chat SSM id).
- [ ] **Step 2: Update `CLAUDE.md` Status:** one sentence on the weekly poll (post Sunday, stop Friday, admin DM, template in `polls.py`, spec link).
- [ ] **Step 3: Verify gate:** `uv run ruff check && uv run ruff format --check && uv run pytest`. Expected: all green.
- [ ] **Step 4: Manual smoke (after deploy, with the test bot and a test group):** set SSM `poll_chat_id` to the test group's chat id (switch to the real group only after this passes), invoke `aws lambda invoke --function-name <PollPost> --payload '{"poll":"sat-badminton"}' --cli-binary-format raw-in-base64-out out.json --profile <aws-profile>` (`MSYS_NO_PATHCONV=1` in Git Bash), check the poll is posted and pinned; invoke it again and confirm no second poll; vote, invoke `PollClose`, confirm the admin DM and the "Final results" poll.
- [ ] **Step 5: Commit** `git commit -m "Document weekly poll deploy and rollout"`.
