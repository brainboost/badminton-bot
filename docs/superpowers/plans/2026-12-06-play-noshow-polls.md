# /play, /noshow and the post-booking poll: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Members sign up for a booked game with `/play` or by voting in a per-booking group poll that closes before the TwojTenis cancel deadline; `/noshow` withdraws; the organizer sees the headcount in time to cancel a court.

**Architecture:** A new `play.py` router owns `/play`, `/noshow` and session matching. A new `booking_polls.py` owns the poll offer, `poll_answer` storage and the close job (EventBridge tick every 20 min, new Lambda `booking_polls_close`). Confirmations reuse the existing single-use DynamoDB pending items and the `confirm:`/`cancel:` callback in `reservations.py`, which gets a small dispatch table. `club_id` and `sport` become config defaults passed as parameters.

**Tech Stack:** Python 3.14, aiogram 3, psycopg3 on Neon, DynamoDB (`State`), AWS CDK + EventBridge Scheduler, pytest (fakes, no network), ruff.

**Spec:** `docs/superpowers/specs/2026-12-06-play-noshow-polls-design.md`

## Global Constraints

- Run `uv run ruff check && uv run ruff format --check && uv run pytest` before every commit; all three clean.
- Texts: every new key goes into `locales/en.toml`, `pl.toml` and `ru.toml` together (`tests/test_i18n.py` checks identical keys and placeholders); real newlines, Telegram HTML (escape user text with `html.escape`).
- Private chats only for commands (`router.message.filter(F.chat.type == "private")`); the group only receives polls.
- Dates and times Europe/Warsaw (`dates.WARSAW`, `reservations.now()`).
- A TwojTenis booking or cancellation is never retried; booking never depends on the poll succeeding.
- `club_id` and `sport` are parameters with config defaults; no new code hard-codes the Błonia id or `'badminton'`.
- Poll constants (single place, `booking_polls.py`): `TICK_MINUTES = 20`, `CLOSE_MARGIN = timedelta(minutes=TICK_MINUTES + 10)`; CDK reads `TICK_MINUTES`. Vote weights: `Yes` 1, `Yes +1` 2, `No` 0.
- Pending confirmations live 15 minutes (`State.PENDING_TTL`), single use, same user.
- Migrations are idempotent (`CREATE TABLE IF NOT EXISTS`), applied by `scripts/db_init.py`.

## Review Focus

- Two-court bulk booking: one poll, one session, one registration per player (not one per court).
- Voter revotes `No` or retracts: their `poll_votes` row must not register them at close.
- Close job runs twice (Scheduler redelivery): no duplicate DMs or registrations.
- `poll_answer` for the weekly poll or an unknown poll: ignored without error.
- `/play` for a session already registered, or the organizer's own session: no duplicate row, clear reply.
- Booking made less than `24 h + margin` ahead: no poll offer; `/play` still works.
- Registered user who ran `/forgetme`: votes, registrations and their organized polls are gone.
- Booking cancelled by `/delete` while its poll is open: poll stopped, no later DM at close.

---

### Task 1: Club and sport as parameters

**Files:**
- Create: `src/badminton_bot/clubs.py`
- Modify: `src/badminton_bot/config.py`, `src/badminton_bot/twojtenis.py` (drop `CLUB_ID`, `schedule_fetcher(club_id)`), `src/badminton_bot/show.py`, `src/badminton_bot/reservations.py`, `src/badminton_bot/handlers.py` (pass defaults into the dispatcher; refresh uses config), `src/badminton_bot/db.py` (`_ADD_RESERVATION` includes `sport`), `docs/deploy.md` (two optional SSM params)
- Test: `tests/test_clubs.py`; update `tests/test_config.py`, `tests/test_reservations.py`, `tests/test_handlers.py`, `tests/test_show.py` for the new parameters

**Interfaces:**
- Produces: `clubs.Club(id: str, name: str, aliases: tuple[str, ...])`; `clubs.CLUBS: dict[str, Club]` with one entry, Błonia Sport `958662f0-0bd2-4fdc-8bef-bb2d69761adb`, aliases `("blonia", "błonia", "blonia sport")`; `clubs.club_name(club_id: str) -> str` (falls back to the id); `clubs.resolve_club(word: str) -> str | None` (case-insensitive alias match); `Config.default_club_id: str`, `Config.default_sport: str` (SSM `default_club_id` / `default_sport`, defaults the Błonia id and `"badminton"`); aiogram workflow data `club_id`, `sport` available to every handler; `twojtenis.schedule_fetcher(club_id: str)`.

- [ ] **Step 1: Write the failing tests** in `tests/test_clubs.py`: `resolve_club("Błonia") == BLONIA_ID`, `resolve_club("fame") is None`, `club_name(BLONIA_ID) == "Błonia Sport"`, `club_name("x") == "x"`; in `tests/test_config.py`: absent SSM values give the Błonia id and `"badminton"`, set values override.
- [ ] **Step 2: Run** `uv run pytest tests/test_clubs.py tests/test_config.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `clubs.py` and the two `Config` fields (add both names to `_OPTIONAL`).
- [ ] **Step 4: Replace the hard-coded values.** `twojtenis.schedule_fetcher(club_id)`; `reservations` handlers (`book`, `_do_book`) and `show.show_command` receive `club_id`/`sport` as handler arguments (aiogram workflow data, set in `handlers._work`'s `feed_raw_update(..., club_id=cfg.default_club_id, sport=cfg.default_sport)` and in `bot.py`'s local polling start); `handlers._refresh` passes `cfg.default_club_id`; `_do_book` stores `sport` on `add_reservation`. Update the existing tests that monkeypatch `schedule_fetcher` to `lambda club_id: fetch` and that import `twojtenis.CLUB_ID`.
- [ ] **Step 5: Run** `uv run ruff check && uv run ruff format --check && uv run pytest`. Expected: all pass.
- [ ] **Step 6: Commit** `refactor: club_id and sport come from config, not constants`.

---

### Task 2: Migration and Db methods for polls, votes and the roster

**Files:**
- Create: `migrations/005_booking_polls.sql`
- Modify: `src/badminton_bot/db.py`
- Test: `tests/test_db.py` (integration, `@pytest.mark.integration`, same style as the existing weekly-poll tests)

**Interfaces:**
- Produces (all `async` methods on `Db`; `session` = dict with `id` (anchor reservation id), `organizer_id`, `organizer_name`, `club_id`, `sport`, `date`, `time_start`, `time_end`, `courts: list[str]`, `players: int` (confirmed registrations)):
  - `add_booking_poll(*, telegram_poll_id: str, reservation_id: int, organizer_id: int, chat_id: int, message_id: int, club_id: str, sport: str, close_at: datetime) -> bool` (False if the reservation already has a poll)
  - `booking_poll_by_telegram_id(telegram_poll_id: str) -> dict | None`
  - `booking_poll_for_reservation(reservation_id: int) -> dict | None`
  - `upsert_poll_vote(poll_id: int, voter_id: int, voter_name: str, option_ids: list[int]) -> None` (empty `option_ids` deletes the row)
  - `due_booking_polls(now: datetime) -> list[dict]` (`closed_at IS NULL AND close_at <= now`)
  - `poll_votes(poll_id: int) -> list[dict]` (`voter_id`, `voter_name`, `option_ids`)
  - `close_booking_poll(poll_id: int, players: int) -> bool` (sets `closed_at` only if still NULL; False if another run did it)
  - `sessions(*, club_id: str, sport: str, day: date | None = None, start: time | None = None, organizer_id: int | None = None, court: str | None = None, from_day: date) -> list[dict]` active sessions on or after `from_day`, grouped by organizer + club + sport + date + time_start, ordered by date/time
  - `session_of(reservation_id: int) -> dict | None`
  - `register_player(reservation_id: int, player_id: int) -> bool` (insert or re-confirm; False if already confirmed)
  - `withdraw_player(reservation_id: int, player_id: int) -> bool` (status `cancelled`; False if none confirmed)
  - `registrations_of(player_id: int, from_day: date) -> list[dict]` (session fields plus `reservation_id` for the anchor)
  - `session_players(reservation_id: int) -> list[dict]` (`id`, `full_name`, `user_name` of confirmed players of the session)
  - `delete_player_data(user_id: int) -> None` (votes, registrations, polls the user organized)
- Table `booking_polls(id BIGSERIAL PK, telegram_poll_id TEXT UNIQUE NOT NULL, reservation_id BIGINT UNIQUE NOT NULL REFERENCES reservations(id) ON DELETE CASCADE, organizer_id BIGINT NOT NULL, chat_id BIGINT NOT NULL, message_id BIGINT NOT NULL, club_id TEXT NOT NULL, sport TEXT NOT NULL, close_at TIMESTAMPTZ NOT NULL, closed_at TIMESTAMPTZ, players INT, created TIMESTAMPTZ NOT NULL DEFAULT now())`; table `poll_votes(poll_id BIGINT REFERENCES booking_polls(id) ON DELETE CASCADE, voter_id BIGINT, voter_name TEXT NOT NULL, option_ids INT[] NOT NULL, updated TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (poll_id, voter_id))`.

- [ ] **Step 1: Write failing integration tests** (skipped without `TEST_DATABASE_URL`): two court rows of one organizer at the same date/time give one `sessions()` result with `courts` of length 2 and `players == 0`; `register_player` twice returns True then False; `withdraw_player` then `register_player` returns True again; `upsert_poll_vote(..., [])` removes the vote; `add_booking_poll` twice for one reservation returns True then False; `close_booking_poll` twice returns True then False; `delete_player_data` removes the user's votes, registrations and organized polls.
- [ ] **Step 2: Run** `uv run pytest -m integration tests/test_db.py -k "session or poll or register" -v`. Expected: FAIL.
- [ ] **Step 3: Write the migration and the methods.** Session grouping is a SQL `GROUP BY` on the five columns with `min(id)` as the anchor and `array_agg(court)`; `players` counts `match_registrations` over all rows of the session. Skip rows where `reservations.status <> 'active'`.
- [ ] **Step 4: Run** the same command; then the full verify gate. Expected: pass.
- [ ] **Step 5: Commit** `feat: tables and queries for booking polls and the roster`.

---

### Task 3: Confirmation dispatch table

**Files:**
- Modify: `src/badminton_bot/reservations.py`
- Test: `tests/test_reservations.py`

**Interfaces:**
- Produces: `reservations.ACTIONS: dict[str, Callable]` mapping a pending item's `command` to `async (message, db, user_id, payload, lang) -> None`; `reservations.NEEDS_TOKEN = frozenset({"book", "delete"})`; `reservations.ask(message, store, user_id, command, payload, text) -> None` (the existing `_ask`, renamed). Existing book/delete behaviour is unchanged.
- The confirmation callback checks the TwojTenis token only for commands in `NEEDS_TOKEN`, then calls `ACTIONS[command]`.

- [ ] **Step 1: Write failing tests**: a pending item with command `"ping"` registered via `ACTIONS["ping"]` runs without a token and with the user's id and payload; a pending `book` without a token still answers `not_registered`; an unknown command answers `expired` (the item is already consumed).
- [ ] **Step 2: Run** `uv run pytest tests/test_reservations.py -k "dispatch or ping or unknown" -v`. Expected: FAIL.
- [ ] **Step 3: Refactor** `confirmation()` to look up `ACTIONS[command]`. Actions for commands in `NEEDS_TOKEN` are called with the token as an extra keyword `token`; the others are not. Move `_do_book` and `_do_delete` into the table unchanged otherwise. Rename `_ask` to `ask` and update its callers.
- [ ] **Step 4: Run** the full gate. Expected: all pass, existing book/delete tests untouched.
- [ ] **Step 5: Commit** `refactor: confirmation callback dispatches through a table`.

---

### Task 4: /play

**Files:**
- Create: `src/badminton_bot/play.py`
- Modify: `src/badminton_bot/bot.py` (include the router before the chat router), `src/badminton_bot/locales/{en,pl,ru}.toml`
- Test: `tests/test_play.py`

**Interfaces:**
- Consumes: `Db.sessions`, `Db.register_player`, `Db.session_players`, `reservations.ACTIONS`, `reservations.ask`, `clubs.resolve_club`, `dates.parse`.
- Produces: `play.parse_args(arg: str, at: datetime, default_club: str, default_sport: str) -> PlayFilter | None` where `PlayFilter` is a frozen dataclass `(day: date | None, start: time | None, club_id: str, sport: str, court: str | None, organizer: str | None)`; words are matched by kind: a date word via `dates.parse`, `H:MM` or `H` time, `@name` organizer, a number or `#n` court, a club alias via `clubs.resolve_club`, a sport word (`badminton`); `None` if nothing usable. `async def register_session(db, club_id, sport, reservation_id, user_id) -> str` returns `"registered" | "already"`; the router `play.router` and command handlers `play_cmd`, `pick_cb` (callback data `play:<reservation_id>`), `ACTIONS["play"]`. Pure helper `play.session_line(session: dict, lang: str) -> str` (date, time, club name via `clubs.club_name`, courts, organizer) reused by `/noshow`.
- Behaviour: no matches replies `play_none` plus the next three dates that have sessions; one match asks for confirmation (payload `{"reservation_id", "club_id", "sport"}`); several matches reply with one button per session (up to 8, `callback_data=f"play:{reservation_id}"`) and picking one goes to the same confirmation; already registered replies `play_already`; success replies with the headcount and DMs the organizer `play_notify` (a failed DM is logged only).

- [ ] **Step 1: Write failing tests** with the fake `Msg`/`Callback`/`Db` style of `tests/test_reservations.py`: `parse_args("fri 19:00 @anna", NOW, BLONIA, "badminton")` gives the right filter; `parse_args("", ...)` is `None`; one matching session yields a confirmation keyboard and no registration yet; confirming registers and answers with the count; two matches answer with two buttons; `play:<id>` creates the confirmation; a second confirm of the same pending item answers `expired` and registers once; already registered answers `play_already` and does not call `register_player` twice; organizer DM failure does not raise; a group chat message is ignored (private filter).
- [ ] **Step 2: Run** `uv run pytest tests/test_play.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `play.py` to satisfy the interfaces; add the keys `play_usage, play_none, play_pick, confirm_play, play_ok, play_already, play_notify` to all three locale files (EN text first, then PL and RU translations).
- [ ] **Step 4: Run** the full gate. Expected: all pass.
- [ ] **Step 5: Commit** `feat: /play registers you for a booked game`.

---

### Task 5: /noshow

**Files:**
- Modify: `src/badminton_bot/play.py`, `src/badminton_bot/locales/{en,pl,ru}.toml`
- Test: `tests/test_play.py`

**Interfaces:**
- Consumes: `Db.registrations_of`, `Db.withdraw_player`, `play.session_line`, `play.parse_args`.
- Produces: `/noshow [date] [time]` handler `noshow_cmd`; callback data `noshow:<reservation_id>`; `ACTIONS["noshow"]`. No arguments lists the user's upcoming registrations as buttons (`play_none`-style reply `noshow_none` when empty); one match asks for confirmation; several (with filters) show buttons. Withdrawing inside the last 24 h of the game works and the reply adds `noshow_late` (the organizer can no longer cancel a court). The organizer is DMed `noshow_notify`.

- [ ] **Step 1: Write failing tests**: no registrations replies `noshow_none`; one registration confirms and withdraws; withdrawing twice answers `noshow_none` the second time; a game under 24 h away adds the late notice; filters narrow by date; the organizer DM is sent once.
- [ ] **Step 2: Run** `uv run pytest tests/test_play.py -k noshow -v`. Expected: FAIL.
- [ ] **Step 3: Implement**; add keys `noshow_usage, noshow_none, confirm_noshow, noshow_ok, noshow_late, noshow_notify` in all locales.
- [ ] **Step 4: Run** the full gate. Expected: pass.
- [ ] **Step 5: Commit** `feat: /noshow withdraws your sign-up`.

---

### Task 6: Poll offer after /book

**Files:**
- Create: `src/badminton_bot/booking_polls.py`
- Modify: `src/badminton_bot/reservations.py` (after `book_ok`, call the offer), `src/badminton_bot/locales/{en,pl,ru}.toml`
- Test: `tests/test_booking_polls.py`, `tests/test_reservations.py`

**Interfaces:**
- Produces in `booking_polls.py`: `TICK_MINUTES`, `CLOSE_MARGIN` (see Global Constraints); `cancel_deadline(booking: dict, start: datetime) -> datetime` (the booking's `cancel_until` as aware Warsaw time, naive values treated as Warsaw; `start - 24h` if absent), also used by `/delete`'s existing parsing; `close_at(deadline: datetime) -> datetime` = `deadline - CLOSE_MARGIN`; `poll_options() -> list[dict]` (`Yes`, `Yes +1`, `No` per language is not needed: one fixed English set is allowed, labels from `i18n` keyed `poll_yes, poll_yes_plus, poll_no` using the organizer's language); `build_poll(session: dict, organizer_name: str, closes: datetime, lang: str, chat_id: int) -> dict` (sendPoll body: question names the game, club, courts, organizer, non-anonymous, `allows_revoting` true, `description` says the close time); `async offer(message, store, db, user_id, made: list[dict], club_id, sport, lang) -> None` sends the question with the pending `poll` item only when `close_at(deadline) > reservations.now()` for the earliest deadline among `made`; `ACTIONS["poll"]` posts the poll to `poll_chat_id`, stores it with `Db.add_booking_poll` (anchor = lowest-id reservation row of the booking, found via `Db.session_of`), and confirms to the organizer, or replies `poll_failed` with the same buttons on a Telegram error.
- `handlers._work` passes `poll_chat_id=cfg.poll_chat_id` into the dispatcher; with `0` the offer is skipped.

- [ ] **Step 1: Write failing tests**: a booking 3 days away offers the poll; a booking 20 h away offers nothing; `poll_chat_id == 0` offers nothing; confirming posts exactly one poll with options `["Yes", "Yes +1", "No"]`, non-anonymous, and stores it; confirming twice posts once (`add_booking_poll` returns False); a `sendPoll` error answers `poll_failed` and leaves the booking message intact; `close_at` is deadline minus 30 min.
- [ ] **Step 2: Run** `uv run pytest tests/test_booking_polls.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement**; add keys `poll_offer, poll_posted, poll_failed, poll_yes, poll_yes_plus, poll_no, poll_question, poll_description` in all locales. `reservations._do_book` calls `booking_polls.offer` after `book_ok` and wraps it so any exception is logged and never disturbs the booking result.
- [ ] **Step 4: Run** the full gate. Expected: pass.
- [ ] **Step 5: Commit** `feat: offer a group poll after a booking`.

---

### Task 7: Collect votes (poll_answer)

**Files:**
- Modify: `src/badminton_bot/booking_polls.py`, `src/badminton_bot/bot.py`, `scripts/set_webhook.py` (`allowed_updates` adds `"poll_answer"`), `docs/deploy.md`
- Test: `tests/test_booking_polls.py`

**Interfaces:**
- Produces: aiogram `@router.poll_answer()` handler `on_vote(answer: PollAnswer, db: Db) -> None` in a `booking_polls.router` included in `bot.dp`; looks up `Db.booking_poll_by_telegram_id(answer.poll_id)`; unknown or closed polls (including the weekly poll) return silently; otherwise `Db.upsert_poll_vote(poll["id"], answer.user.id, answer.user.full_name, answer.option_ids)`. The worker dispatcher already receives raw updates, so no `handlers.py` change is needed beyond the webhook subscription.

- [ ] **Step 1: Write failing tests**: a vote for a known poll is upserted with the voter's name; an empty `option_ids` (retracted) removes it; an unknown `poll_id` does nothing; a vote on a closed poll does nothing.
- [ ] **Step 2: Run** `uv run pytest tests/test_booking_polls.py -k vote -v`. Expected: FAIL.
- [ ] **Step 3: Implement**; update `set_webhook.py` and the runbook step "re-run `set_webhook.py` after deploy so Telegram sends `poll_answer`" (it moves the bot's traffic, so keep it manual).
- [ ] **Step 4: Run** the full gate. Expected: pass.
- [ ] **Step 5: Commit** `feat: store poll votes`.

---

### Task 8: Close job and schedule

**Files:**
- Modify: `src/badminton_bot/booking_polls.py`, `src/badminton_bot/handlers.py`, `infra/stack.py`, `tests/test_infra.py`, `docs/deploy.md`, `src/badminton_bot/locales/{en,pl,ru}.toml`
- Test: `tests/test_booking_polls.py`, `tests/test_handlers.py`

**Interfaces:**
- Produces: `booking_polls.tally(votes: list[dict], joined: int) -> int` (weights Yes 1, Yes +1 2; `joined` = people already registered through `/play`, excluding anyone who also voted); `async close_due(db, token: str, now: datetime) -> int` closes every due poll and returns how many; `handlers.booking_polls_close(event, context)` (sync wrapper like `refresh`); `booking_polls.verdict_text(courts: int, players: int, lang: str) -> str` reusing the weekly poll thresholds (`polls.TEMPLATES` entry's `min_players`, `book_extra`, `borderline_extra`, `players_per_court` 4).
- Per poll: `stopPoll` (an "already closed" Telegram answer is tolerated, `handlers._already_closed`); registered players = voters with option `0` or `1` who exist in `users`; `Db.register_player` for each on the session anchor; unregistered voters collected by name; then DM the organizer `poll_closed` (headcount, `courts × 4`, verdict, deadline, names of voters who could not be registered). The poll is marked closed (`Db.close_booking_poll`) only after the organizer DM succeeded, so a failed DM is retried on the next tick; registrations are idempotent (`register_player` returns False for existing ones). Two overlapping runs are not expected (one 20-minute schedule, Lambda does not retry), so no extra lock is added. An error in one poll is logged, the remaining polls still run, and the function raises at the end so the existing Lambda-errors alarm fires.
- CDK: Lambda `BookingPollsClose` (handler `badminton_bot.handlers.booking_polls_close`, 60 s, 256 MB, same env and permissions as `PollClose`), Scheduler `rate(TICK_MINUTES minutes)`, added to the shared-permissions loop; the Lambda count in `test_stack` becomes 6.

- [ ] **Step 1: Write failing tests**: `tally` weights; `close_due` with two yes-voters, one `+1` voter, one retracted voter and one voter missing from `users`: three registrations, a DM naming the missing voter, the poll closed; a second `close_due` DMs nothing; a failed DM leaves the poll open and the next run retries; `stopPoll` "already closed" is tolerated; one failing poll does not stop the others and the call raises at the end; CDK: a Scheduler schedule with `rate(20 minutes)` targeting the new function.
- [ ] **Step 2: Run** `uv run pytest tests/test_booking_polls.py tests/test_infra.py tests/test_handlers.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement**; add keys `poll_closed, poll_closed_unregistered, verdict_cancel, verdict_book, verdict_borderline, verdict_ok, verdict_fits` in all locales.
- [ ] **Step 4: Run** the full gate. Expected: pass.
- [ ] **Step 5: Commit** `feat: close booking polls before the cancel deadline`.

---

### Task 9: Roster in /list, /delete and /forgetme

**Files:**
- Modify: `src/badminton_bot/reservations.py`, `src/badminton_bot/bot.py` (`forgetme`), `src/badminton_bot/locales/{en,pl,ru}.toml`
- Test: `tests/test_reservations.py`, `tests/test_bot.py`

**Interfaces:**
- Consumes: `Db.session_of`, `Db.session_players`, `Db.booking_poll_for_reservation`, `Db.delete_player_data`.
- Behaviour: `/list` appends `👥 N` to a booking line when its session has registrations (`list_players` key); `/delete`'s confirmation lists the registered players and adds `delete_players_warning`; `_do_delete` stops the booking's open poll (best effort, logged) and marks it closed so the tick skips it; `/forgetme` calls `Db.delete_player_data(user["id"])` before `delete_reservations`.

- [ ] **Step 1: Write failing tests**: `/list` shows `👥 3` for a session with three players and nothing for zero; `/delete` of a session with players shows their names and the warning; after confirming, the poll is stopped and closed; `/forgetme` calls `delete_player_data`.
- [ ] **Step 2: Run** `uv run pytest tests/test_reservations.py tests/test_bot.py -k "players or forgetme" -v`. Expected: FAIL.
- [ ] **Step 3: Implement**; add keys `list_players, delete_players_warning` in all locales.
- [ ] **Step 4: Run** the full gate. Expected: pass.
- [ ] **Step 5: Commit** `feat: show the roster in /list and warn in /delete`.

---

### Task 10: Docs and status

**Files:**
- Modify: `CLAUDE.md` (Status: shipped list gains `/play /noshow` and the booking poll; "Not yet" loses them), `docs/deploy.md` (migration `005`, new Lambda, `set_webhook.py` re-run for `poll_answer`, optional SSM `default_club_id` / `default_sport`), `README.md` if it lists commands or SSM params, the help text keys `help` in all locales (add `/play`, `/noshow`).
- Test: `tests/test_i18n.py` (existing parity checks)

- [ ] **Step 1: Update** the files above.
- [ ] **Step 2: Run** the full gate. Expected: pass.
- [ ] **Step 3: Commit** `docs: document /play, /noshow and booking polls`.

---

## Self-review

- **Spec coverage:** offer + poll (6), vote storage (7), fixed-time close with margin and tick (8, constants in Global Constraints), registration at close (8), `/play` incl. buttons and confirmation (4), `/noshow` (5), `/list` count and `/delete` warning (9), `/forgetme` (9), club and sport parameters (1, 2, stored on polls in 2 and 6), short-notice skip (6), organizer DMs (4, 5, 8), failure handling: poll never blocks booking (6), failed close alarms (8), duplicate polls blocked by unique key (2, 6). `/deleteall` is deliberately out (next spec).
- **Types:** `session` dict fields and the `Db` method names above are used identically in Tasks 4 to 9; `ACTIONS` and `ask` come from Task 3; `parse_args`/`session_line` from Task 4 are reused in Task 5.
- **Proportion:** plan is signatures, test lists and values; bodies are left to the implementer.
