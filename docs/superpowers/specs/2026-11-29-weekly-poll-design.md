# Weekly attendance poll — design

Date: 2026-11-29. Status: approved by the user, 2026-11-29.

## Intent

The group plays badminton every Saturday 19:00–21:00 at Błonia Sport on two permanently
booked courts. Today the admin posts an attendance poll by hand. The bot should post it
weekly and, when it closes, tell the admin whether the courts fit the turnout, so the admin
can act before the TwojTenis cancellation/booking deadline.

The poll shows who is coming. The bot never books or cancels anything; a human admin decides.

## Goals

- Post the poll in the group chat every Sunday 20:00 (Europe/Warsaw), for the coming
  Saturday. Pinning is optional and off by default (many groups don't give bots admin rights).
- Stop it automatically Friday 12:00 and DM each admin the headcount, courts needed and
  a recommendation, leaving ~7 h before the Friday 19:00 deadline (TwojTenis closes
  cancellations 24 h before the event).
- Dates and times are computed at runtime from a template kept in the repo.
- Config-driven, so more chats (own schedule, admins, language, template) can be added
  later without rewriting handlers.

## Non-goals

- No LLM, no tool, no free-text poll generation. Date arithmetic is deterministic.
- No booking, cancelling or payment actions. No posting the result into the group.
- No admin UI or bot commands to edit templates (change = PR + deploy).
- No `poll_answer` listener (the tally comes from `stopPoll`).
- Only one poll config is shipped now. Multi-chat is designed for, not built.

## Anti-goals (failure even if it "works")

- A wrong date or a duplicate poll in the group (re-run of a schedule must not double-post).
- Silent failure on the Friday close: a missed notification costs the admin the deadline.
- Hard-coding one chat, one language or one weekday in handler code.

## Constraints

- Telegram Bot API (current 10.5). `sendPoll`: question 1–300 chars, 1–12 options,
  `is_anonymous=false`, `allows_revoting`, `description` (9.6+). Bots get a `poll` update
  only for polls they stopped manually, so the bot stops the poll itself (`stopPoll`
  returns final per-option voter counts). Voters' identities are not needed.
- Bot needs the "pin messages" admin right in the group.
- Existing stack: EventBridge Scheduler (Warsaw time zone, handles DST) + Lambda handlers in
  `handlers.py`, config/secrets in SSM, Neon Postgres, `admin_ids` already in SSM.
- A DM to an admin works only if that admin has started the bot.

## Approaches considered

- **A. Two fixed schedules + small handler (chosen).** Scheduler rules invoke `poll_post`
  and `poll_close`; template in repo; state in a Neon table. Simplest, matches existing
  patterns.
- B. One generic tick reading templates from the DB, admin-editable. Flexible but needs an
  editing UI, validation and more state. Build when a second recurring poll exists.
- C. LLM tool. Still needs a scheduler, adds nondeterminism to dates. Rejected.

## Design (approach A)

**Template** (a data structure in the repo, e.g. `polls.py`, a dict of id → config; one
entry now, e.g. `"sat-badminton"`). Per config:
`chat_id` (from SSM or config), `admin_ids`, `lang`, game weekday + start/end, post
weekday/time, close weekday/time, `courts_booked`, options with a weight each
(Yes = 1, Yes +1 = 2, No = 0), `players_per_court = 4`, thresholds, and texts per language
(question line, option labels, admin message). Texts live in the template, not hard-coded
in handlers (the existing `i18n` module may be reused; builder's call).

**Schedules.** Two Scheduler rules (CDK), Warsaw time zone, each passing
`{"poll": "<config id>"}` as the Lambda input. Adding a chat later = new config entry + two
rules (a loop over the configs in CDK; the CDK reads the same template so times are not
duplicated).

**`poll_post`.** Compute the slot date (the next game weekday after "now"), build the
question (title, `28.11 19:00-21:00`) and options, `sendPoll` (non-anonymous), then
`pinChatMessage`, then store a row. Idempotent: unique `(poll_id, slot_date)`; if a row exists,
do nothing. A pin failure must not fail the post; log it and DM the admin.

**`poll_close`.** Find the open row for the config, `stopPoll(chat_id, message_id)`,
`players = Σ voter_count × weight`, compare with `courts_booked × 4`, DM each admin,
mark the row closed. If the poll was already stopped or is missing: log and skip, still
notify if counts are obtainable.

**Table** `weekly_polls(poll_id, slot_date, chat_id, message_id, closed_at, players)`,
unique `(poll_id, slot_date)`. Added through the existing migrations runner.

**Recommendation rule** (`extra = players − 4 × courts_booked`; thresholds in the config):
- `extra` 0–2: "fine, rotation covers it"
- `extra` 3: borderline, consider booking one more court
- `extra` ≥ 4: book one more court before Fri 19:00
- under-capacity (default: fewer than 5 players on 2 courts): consider cancelling a court
  before Fri 19:00

Example from the 28.11 poll: 7 Yes + 1 "+1" → 9 players, 2 courts, extra 1 → "fine".

**Failure handling.** Both handlers log JSON and raise on real errors so the existing
Lambda-errors alarm (SNS email) fires; a failed close must be visible. Scheduler retries are
off or idempotent (post is idempotent by the unique key; close checks `closed_at`).

## Left to the builder

- Whether the date line goes in the question text (`title\n\ndate`) or in `description`;
  check how clients render it.
- Exact Scheduler cron/retry settings, table column types, text wording, message format.
- Whether to reuse `i18n` or keep per-config texts inline.
- Test shape: unit tests for date computation, tally/recommendation rule and idempotency;
  Telegram calls faked.

## Decided with the user

- The group chat id is stored in SSM (not in the config entry).
- A failed admin DM (admin never pressed /start) is only logged; no notice in the group.
