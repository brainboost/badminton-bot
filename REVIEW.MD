# Review notes: PR #7 — Weekly attendance poll (`feat/weekly-poll`)

Reviewed 2026-11-29 at `2dae6ea` against `main` (`714ca76`): 17 files, +980/−7, plus the spec
(`docs/superpowers/specs/2026-11-29-weekly-poll-design.md`) and the plan
(`docs/superpowers/plans/2026-11-29-weekly-poll.md`). External claims were checked against
primary sources (Telegram Bot API 10.5 docs, AWS Lambda docs, the installed CDK source) — see §1.
What was run is in §4.

**Verdict: approve with changes.** The shape is right: pure logic isolated and tested, a loud
Friday close, honest PR notes. No P1. The two P2s are orderings inside `handlers.py` (state is
written *after* best-effort side effects), and both are prescribed by the plan (Task 4), so they
are design choices to revisit, not implementation slips. Land them before the first real-group
Sunday.

---

## 1. Load-bearing claims — verification results

| Claim (spec / PR / code comment) | Status | Note |
|---|---|---|
| Telegram Bot API "current 10.5" | ✅ | Bot API 10.5 released 2026-11-22 (`core.telegram.org/bots/api`, "Recent changes") |
| `sendPoll`: question 1–300 chars, 1–12 options | ✅ | Verbatim; option text is 1–100 chars |
| `stopPoll` returns final per-option voter counts | ✅ ⚠️ | "On success, the stopped Poll is returned." But `PollOption.voter_count` is "Number of users who voted for this option; **may be 0 if unknown**" (P3-3) |
| Bots get a `poll` update only for polls they stopped manually | ⚠️ wording | Docs: "Bots receive only updates about manually stopped polls and polls which are sent by the bot"; `poll_answer`: "…only in polls that were sent by the bot itself". Conclusion unaffected: `scripts/set_webhook.py` subscribes to `message` and `callback_query` only, so no vote update reaches this stack |
| Options keep their order and their number until Friday | ✅ | `allow_adding_options` and `shuffle_options` are opt-in ("Pass True if…"), so the index-based weights in `polls.players` are safe as configured |
| Stopping a stopped poll fails with "Bad Request: poll has already been closed" | ✅ | Two independent library docs quote it; it is a human-readable string, not an API guarantee (P3-4) |
| Pinning needs the "pin messages" admin right | ✅ | "the bot must be an administrator with the 'can_pin_messages' right … in groups" |
| A DM works only if the admin started the bot | not re-verified | Well-known rule and the code handles `bot can't initiate conversation`; I did not get the FAQ page text in this pass |
| "A failed run is not retried" (`stack.py:67`) | ✅ with a caveat | Scheduler invokes Lambda asynchronously, so function errors are retried by Lambda only, and that is off (`MaximumRetryAttempts=0`). Scheduler's *own* delivery retry stays at the CDK default, 185 attempts / 24 h (P3-5) |
| TwojTenis closes cancellations 24 h before the event | ⚠️ Unverified | Not found by grep in the n8n reference (`CLAUDE.md`, `specs/`, `ideas.md`). The arithmetic holds: Friday 12:00 is 7 h before Friday 19:00 |
| PR: "240 passed, ruff clean" | ✅ | Reproduced locally; CI green |
| PR: integration test `test_weekly_poll_lifecycle` has never run | ✅ now run | Passes on an embedded Postgres 16.2 (see §4). Still worth one run on the Neon test branch |

---

## 2. Findings

### P2-1 — `poll_post` records the poll only after the pin and the admin DMs

`src/badminton_bot/handlers.py:150-170`: `sendPoll` → (pin → on failure DM every admin) →
`add_weekly_poll`. Anything that fails between the send and the insert leaves a poll in the group
with no row. The next run (manual or a redelivered schedule) passes the `weekly_poll_exists`
check and posts a **second poll**, splitting the votes; Friday then reports "No poll was
recorded" and alarms. That is the spec's first anti-goal.

Three ways in, all reproduced:

- **Network error while pinning.** The `except` at `handlers.py:163` catches only
  `TelegramError`, but `telegram.call` raises `URLError` / `TimeoutError` (both `OSError`) on
  network trouble. `_dm_admins` (`handlers.py:134`) already catches `OSError`; the pin path
  forgot it. With `pin=True` and a timed-out `pinChatMessage`: `poll_post` raises, 0 rows stored,
  and a rerun calls `sendPoll` again.
- **The DM loop inside the pin-warning path runs out of time.** 10 s per Telegram call: with five
  or more admins all timing out, send + pin + DMs exceed the 60 s Lambda timeout before the insert.
- **The insert itself fails** right after a successful `sendPoll` (Neon hiccup).

**Fix (small):** store the row directly after `sendPoll`, before anything best-effort, and catch
`OSError` on the pin:

```python
sent = telegram.call(cfg.bot_token, "sendPoll", polls.build_poll(t, slot, cfg.poll_chat_id))
message_id = sent["message_id"]
await db.add_weekly_poll(t.id, slot, cfg.poll_chat_id, message_id)  # pin and DMs may fail later
log.info("poll posted", extra={"poll": t.id, "slot": str(slot), "message_id": message_id})
if t.pin:
    try:
        ...
    except (telegram.TelegramError, OSError) as e:  # network errors are OSError, not TelegramError
```

Tests to add: pin raising `URLError` → row stored, nothing raised; `sendPoll` raising → nothing
stored, exception propagates.

**Residual:** an insert that fails after a successful send still leaves an unrecorded poll (the
window shrinks to one DB write). Closing it completely means claiming the slot *before* sending
(`INSERT … ON CONFLICT DO NOTHING RETURNING id`, a nullable `message_id`, and a close that treats
`message_id IS NULL` as "never posted"). Fine to defer; until then the runbook should say that
after a failed `PollPost` that did post, the fix is to insert the row by hand, not to rerun.

### P2-2 — `poll_close` saves the tally last, and most `stopPoll` failures never reach the admins

`src/badminton_bot/handlers.py:197-215`: `stopPoll` → DM every admin → `close_weekly_poll`.

- **The count can be lost.** If anything interrupts the DM loop (timeout: 10 s for `stopPoll` plus
  10 s per admin exceeds 60 s from five admins; or an unexpected exception), the poll is already
  stopped on Telegram, the row is still open and no tally was written anywhere (the `log.info` is
  after too). A rerun gets "already been closed" and tells the admins "no tally".
- **Only the benign case notifies.** A deleted poll message ("Bad Request: message to stop not
  found"), the bot removed from the group, or a network error on `stopPoll` re-raise before any DM.
  Reproduced: 0 admin DMs. The admins get no Friday message at all, only the alarm email, and with
  retries off that is the end of it. The spec asks for "still notify if counts are obtainable".
- When nobody can be reached, the raised `RuntimeError` (`handlers.py:215`) does not carry the
  tally, so the error line in CloudWatch does not say how many players there were.

**Fix (small):** close the row as soon as the poll is stopped, then DM; on any other `stopPoll`
failure, DM first and raise after (the row stays open, so a manual rerun can still succeed when
the cause was transient):

```python
except telegram.TelegramError as e:
    if "already been closed" not in e.description.lower():
        _dm_admins(cfg.bot_token, admins, f"Could not tally the {slot:%d.%m} poll ({e.description}). "
                   "Count the votes in the group by hand; the deadline is Friday 19:00.")
        raise
    players, text = None, f"The poll for {slot:%d.%m} was already closed: no tally."
    await db.close_weekly_poll(row["id"], None)
else:
    players = polls.players(t, [o["voter_count"] for o in result["options"]])
    text = polls.admin_text(t, slot, players)
    await db.close_weekly_poll(row["id"], players)  # the poll is stopped: keep the count first
delivered = _dm_admins(cfg.bot_token, admins, text)
if not delivered:
    raise RuntimeError(f"no admin could be notified about the {slot:%d.%m} poll: {text}")
```

Test to add: `stopPoll` → "message to stop not found" → both admins DM'd, then the error raised.

### P3-3 — A zero tally could be "unknown", not zero

`src/badminton_bot/handlers.py:209`. Bot API 10.5 says `voter_count` "may be 0 if unknown" without
saying when. If it ever applies here, the DM reads "only 0 players … Consider cancelling a court":
the most damaging wrong recommendation available. Cheap guard: if every option count is 0 but
`result["total_voter_count"]` is above 0, treat the tally as unavailable (DM + raise). And make the
smoke test assert the three per-option counts, not only that a DM arrives.

### P3-4 — The "already closed" branch matches Telegram's prose

`src/badminton_bot/handlers.py:204`. The wording is right today, but descriptions are not part of
the contract. A mismatch would fall into the raise path (acceptable once P2-2 adds the DM). Lowercase
the description and accept `"already been closed"` or `"already closed"`; keep the exact string
pinned in `test_poll_close_already_closed_poll`.

### P3-5 — Scheduler's delivery retry is not what the stack comment says

`infra/stack.py:66-89`. `configure_async_invoke(retry_attempts=0)` disables *Lambda's* retries of
function errors. Scheduler's own `RetryPolicy` is independent and left at the CDK default
(`aws_scheduler_targets.ScheduleTargetBaseProps`: "retry_attempts … Default: 185", "max_event_age
… Default: Duration.hours(24)"); it applies only when the invoke itself fails (throttle, 5xx).
That default is actually useful here (a redelivered post is skipped by the row, a redelivered
close is a no-op), so leave it, but say so in the comment. Also worth knowing: a throttled async
event is re-queued by Lambda itself for up to 6 h regardless of `MaximumRetryAttempts` (AWS docs),
which delays a run but does not duplicate it. The pre-existing `RefreshSchedule` comment has the
same imprecision; out of this PR's scope.

### P3-6 — `poll_close` closes "whatever row is open", not this week's

`src/badminton_bot/db.py:298-305` returns the newest open row for the template regardless of slot,
and `handlers.py:184-195` computes this week's slot only when no row is found. Two consequences:

- A row left open by a failed close is picked up the next Friday if that week's poll was never
  posted: last week's poll gets stopped and reported (reproduced: returned normally), and the
  missing poll for the current week is never raised.
- A late or manual run after Saturday midnight Warsaw computes *next* Saturday's slot and sends a
  false "No poll was recorded".

**Fix:** compute `slot = polls.slot_date(t, datetime.now(UTC))` once and select
`WHERE poll_id = %s AND slot_date = %s`; the "no poll recorded" path stays as it is.

### P3-7 — Runbook gaps (`docs/deploy.md`)

- **First Friday after a deploy** between Sunday 20:00 and Friday 12:00: no row for the week, so
  the admins get "No poll was recorded" and `PollCloseFailing` alarms. Expected; say so, and say
  to post that week by hand.
- **Recovery for the real group:** the delete is documented only for switching from the test
  group. Add the general form (`DELETE FROM weekly_polls WHERE poll_id = 'sat-badminton' AND
  slot_date = 'YYYY-MM-DD'`, then invoke `PollPost`) for a poll someone deleted.
- **Which bot posts:** DMs come from the bot whose token is in SSM `bot_token`. While the stack
  holds the test bot token (as "Point the bot at the webhook" recommends), that is the bot the
  real group will see.
- `docs/deploy.md:57-58` still reads "any worker or webhook error"; the poll jobs are in the
  alarm loop now.

### Nits

- `handlers.py:1` docstring does not list `poll_post` / `poll_close`.
- `polls.py:58`: "only 1 players", "only 0 players" (reproduced). `{players} player(s)`.
- `polls.py:97`: 8 players gives "Fine, rotation covers 0 extra." Fold it into the "fits" text.
- `polls.py:22`: `PollTemplate` is `frozen=True` with a `dict` field, so `hash(template)` raises
  `TypeError` (reproduced). Harmless today; `field(hash=False)` if a template is ever cached.
- `config.py:143`: a malformed `poll_chat_id` (`@mygroup`) surfaces as "poll_chat_id is not set in
  SSM". Say "not an integer".
- Plan line 45 says `("No 😠", 0)`; the code has 😢 since `2dae6ea`.
- Latent, not a defect as deployed: a `poll_answer` update fed to the worker runs
  `DbMiddleware.upsert_user` for the voter and then finds no handler (reproduced with the
  dispatcher). Unreachable today because of `allowed_updates`; worth a one-line comment there so
  nobody widens the subscription without a filter.

### Questions for the author

1. A cancelled Saturday (holiday) has no skip: the close will DM and alarm for a week with no
   session. Live with it, or add a `skipped_slots` table / a one-line SSM list?
2. P2-1: is "insert right after `sendPoll`" enough, or do you want the claim-first insert?

---

## 3. Decisions that hold up (no change)

- **Approach A**: two fixed schedules and a small handler. Right-sized for one recurring poll;
  the generic DB-driven tick can wait for a second one.
- **Pure core.** `polls.py` is data and arithmetic with no I/O, so dates, weights and verdicts are
  tested without Telegram or a database. Checking `cancel` before the capacity rules is the safe
  order.
- **`urllib` client** instead of importing aiogram (~7 s) in a weekly job. Small, and the error
  description is surfaced properly.
- **Idempotent post** on `(poll_id, slot_date)` with `ON CONFLICT DO NOTHING`; a duplicate close
  fire is a no-op. Verified on a real Postgres (§4).
- **Loud Friday.** Raising on "no poll recorded" and on "nobody reached", with per-admin DM
  isolation and a `delivered` count, is exactly what the anti-goal asks for. The pin-warning DM is
  best-effort, as it should be.
- **The row stores `chat_id`**, so Friday does not depend on the current SSM value.
- **One source for the times.** The CDK imports `polls.py`, so the cron and the slot arithmetic
  cannot drift; the Scheduler carries the Warsaw time zone.
- **Pinning off by default**, with a warning DM instead of a failure.
- The PR description states what was not tested. Keep doing that.

---

## 4. What was run

| Check | Result |
|---|---|
| `uv run ruff check`, `uv run ruff format --check` | clean |
| `uv run pytest -q` | 240 passed, 22 deselected (matches the PR) |
| `gh pr checks 7` | pass |
| `test_weekly_poll_lifecycle`, same statements, on an embedded Postgres 16.2 (throwaway data dir; pgserver under Python 3.12 because it has no cp314 wheels) | **pass**: migrations `001`, `002`, `004` applied (`003` skipped, needs `lakebase_text`); row closed with `players = 9`; a second insert for the slot raises `UniqueViolation` on `weekly_polls_poll_id_slot_date_key`; `slot_date` comes back as `date`, `id` as `int` |
| Dispatcher, `poll_answer` update in the 10.5 shape | `upsert_user` called for the voter (id, username, full name, language), result `UNHANDLED`; not reachable through the webhook |
| Reproductions with the unit tests' fakes | pin `URLError` → raises, 0 rows, rerun posts again; insert failure after `sendPoll` → raises, 0 rows; `stopPoll` "message to stop not found" → raises, 0 DMs; stale open row → old poll closed, no alert; `hash(template)` → `TypeError` |

Not run: the live Telegram smoke test (needs the test group), and the integration test on the
Neon test branch.

---

## 5. Sources

- Telegram Bot API (10.5): <https://core.telegram.org/bots/api> — `Update.poll` / `poll_answer`,
  `sendPoll`, `stopPoll`, `pinChatMessage`, `PollOption.voter_count`
- Telegram Bot API changelog: <https://core.telegram.org/bots/api-changelog> — poll parameters
  (`allows_revoting`, `shuffle_options`, `allow_adding_options`, …)
- "Bad Request: poll has already been closed": <https://telegrambots.github.io/book/2/send-msg/native-polls-msg.html>,
  <https://gramio.dev/telegram/methods/stoppoll>
- Lambda asynchronous errors and retries: <https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html>
- Scheduler invokes Lambda asynchronously: <https://docs.aws.amazon.com/lambda/latest/dg/with-eventbridge-scheduler.html>
- Scheduler vs Lambda retry layers: <https://theburningmonk.com/2023/02/the-biggest-problem-with-eventbridge-scheduler-and-how-to-fix-it>,
  <https://stackoverflow.com/questions/67821070/aws-event-bridge-lambda-invocation>
- CDK `LambdaInvoke` defaults: `aws_cdk.aws_scheduler_targets` in the repo's venv (v2.278.0 source)
