# /play, /noshow and the post-booking poll

Date: 2026-12-06. Status: draft, awaiting the user's approval.

## Intent

Whoever books a court is the organizer; the rest of the group has to say they are coming. Today
that is the weekly poll (counts only) and n8n's `/play` (not ported). The group's actual flow:

1. A member books a court (`/book`).
2. The bot offers: "Post a poll in the group?" On yes, a non-anonymous poll goes to the group with
   the game's details.
3. The poll closes by itself shortly before the TwojTenis cancellation deadline (24 h before the
   game). Everyone who voted yes becomes a registered player, as if they had run `/play`.
4. Anyone else can join with `/play`, naming the game; they confirm first. `/noshow` withdraws.
5. The organizer gets a DM at close: headcount, courts it fills, keep-or-cancel hint, while there is
   still time to cancel a court.

The roster then feeds `/list` (player count) and `/delete` (warning that players are registered),
two gaps n8n never closed.

## Goals

- `/play`, `/noshow`, the offer + poll after `/book`, the close job, roster counts in `/list`,
  registered-players warning in `/delete`.
- Polls close before the cancel deadline so the organizer can still act on the headcount.
- Command logic sits in plain functions that take parsed arguments, so a natural-language layer
  (text and voice, the project's target) can call them later as tools.
- Sport and club are data, not assumptions: every new row and every function carries `club_id` and
  `sport`, defaulted from config, so the bot and the MCP tools can serve other clubs and sports
  later without a schema or signature change.

## Non-goals

- `/deleteall` (own spec, next: it would also cancel the permanent weekly bookings).
- Natural-language parsing, voice transcription, a second club (Fame). Designed for, not built.
- Payments, waitlists, player limits per court.
- A second club or sport actually working. Only the parameters and stored values exist now; the
  defaults are the only values in use.
- Changes to the weekly Saturday poll. It stays as it is.
- Group commands: all commands stay private-chat only; the group only receives the poll.

## Anti-goals

- A poll that closes after the cancel deadline, or never closes.
- A silent loss of votes (the poll is posted but nobody is registered).
- Registering the wrong person or the wrong game from an ambiguous `/play`.
- Duplicate polls for one booking, or duplicate registrations.

## Constraints

- Telegram sends a bot `poll_answer` updates (voter id, name, chosen options) for non-anonymous
  polls it sent, in groups too, but only if the webhook's `allowed_updates` includes it. Today
  `scripts/set_webhook.py` subscribes to `message` and `callback_query` only. `stopPoll` returns
  counts, not voters, so votes have to be stored as they arrive.
- `match_registrations(reservation_id → reservations.id, player_id → users.id, status
  confirmed|cancelled, unique pair)` already exists in `001_init.sql`. `player_id` references `users`,
  so only people who have started the bot can be registered.
- `reservations` mirrors bookings made through the bot (organizer = `user_id`, one row per court).
- TwojTenis closes cancellations 24 h before the game (`cancel_until` on the booking).
- State for confirmations lives in DynamoDB (`state.py`); confirm/cancel buttons use the
  `confirm:`/`cancel:` callback in `reservations.py`. Texts via `i18n.t` in EN/PL/RU.
- Scheduled jobs are EventBridge rules invoking `handlers.py` functions; CDK in `infra/`. The group
  chat id is `poll_chat_id` in SSM.

## Approaches

How the poll closes, which was the real choice:

- **A. Periodic tick (chosen).** Each poll stores `close_at`. A rule runs a Lambda every 20 minutes
  (configurable) that closes every due poll. Same pattern as the schedule refresh, no per-poll AWS
  resources, nothing to clean up when a booking is cancelled. Cost: closing can lag up to one
  period, so `close_at` is set with a margin before the deadline.
- B. One-off EventBridge Scheduler `at()` per poll. Exact, but needs creating and deleting a
  schedule per poll, new IAM, and cleanup on cancellation. Rejected for the precision it buys.
- C. Close on a button from the organizer. Rejected by the user: the close is a fixed time.

The user chose A with a 20-minute period and accepted the precision.

## Design

### Flow after `/book`

After a successful booking, if the game is far enough away (below), the bot sends the organizer a
message with two buttons, "📊 Post poll" / "No thanks". Offered only when
`close_at > now`, where `close_at = cancel_until − margin`. Bookings closer than that
(including everything under 24 h away) get no offer. `/play` still works for them by hand.

**Margin** (my call): `tick period + 10 min`, i.e. 30 min by default, so a tick that fires late still
closes before the deadline. Both numbers are config, not code. The poll text states the close time.

**Poll** (my call on content): question names the game, e.g. `Sat 12.12 19:00–21:00 · Błonia Sport ·
courts 1, 2 (organizer: name)`. Options: `Yes`, `Yes +1`, `No`. `allows_revoting` on, non-anonymous,
description says when it closes. Posted to `poll_chat_id`. One poll per booking request: a bulk
booking of several courts is one poll.

### Club and sport as parameters

`reservations` already stores `club_id` and `sport`. The defaults move from the module constant
`twojtenis.CLUB_ID` and the `'badminton'` literals into config (`default_club_id`,
`default_sport`; an SSM parameter or setting with today's values as defaults), read in one place.
New code never hard-codes either value:
- `booking_polls` stores `club_id` and `sport` (copied from the session's reservation), and the
  poll text names the club.
- `/play` and `/noshow` take optional `club` and `sport` filters; omitted means the configured
  defaults. The session key below includes both, so the same date and time at two clubs are two
  sessions.
- The plain functions behind the commands (find sessions, register, withdraw, close poll, headcount)
  take `club_id` and `sport` as arguments with the config defaults, which is also the shape the
  MCP tools and the natural-language layer will call.
- The club's display name and the club-name aliases a user may type ("Błonia", "Fame") come from a
  small club table or config map keyed by `club_id`; one entry exists now. The builder picks
  config vs table.

### Sessions and the roster (my call)

A **session** is the organizer's reservation rows with the same club, sport, date and start time (a bulk
booking is several rows). A registration attaches to the session's first row (lowest `id`); counts
and listings aggregate over the session. This keeps `match_registrations` as it is. The builder may
choose another shape if it keeps "one person, one session, one registration".

### Tables (new migration `005_booking_polls.sql`)

- `booking_polls(id, telegram_poll_id UNIQUE, reservation_id → reservations.id (session anchor),
  organizer_id, chat_id, message_id, close_at, closed_at, players, created)`. Unique on
  `reservation_id` so a booking never gets two polls.
- `poll_votes(poll_id → booking_polls.id, voter_id, voter_name, option_ids, updated)`, primary key
  `(poll_id, voter_id)`; a revote overwrites, a retracted vote (empty `option_ids`) deletes the row.

### poll_answer handling

The webhook subscribes to `poll_answer`; the worker upserts into `poll_votes` for polls it knows
(by Telegram poll id) and ignores others, including the weekly poll. The webhook allowed-updates
change is a manual `set_webhook.py` run (as for any webhook move); the runbook gets that step.

### Close job (`handlers.booking_polls_close`, rate 20 minutes, configurable)

For each poll with `closed_at IS NULL` and `close_at <= now`:
1. `stopPoll`. If Telegram says the poll is gone or already stopped, log and continue with stored
   votes.
2. Registered players = voters for `Yes` or `Yes +1` who exist in `users`. Insert
   `match_registrations` (`ON CONFLICT` keep, set `confirmed`). Headcount = Σ votes with weights
   (Yes 1, Yes +1 2) plus people who joined with `/play` earlier.
3. DM the organizer: headcount, courts booked × 4 players, verdict (reuse the weekly poll rule and
   thresholds), the deadline, and the names of voters who could not be registered (never started the
   bot), so the organizer can ask them to `/start` and `/play`.
4. Set `closed_at`, `players`. Re-running is harmless (the closed check plus `ON CONFLICT`).

A failed close raises so the existing Lambda-errors alarm fires; a missed close costs the organizer
the deadline. A failed DM to the organizer is logged and also raises: it is the point of the job.

### /play

`/play <date> [time] [club] [court|@organizer]`, any order after the date, in the style of
`/book` (`fri 19:00 @anna`). Candidates are active sessions on that date, in the future, matching
every given filter. Then:
- none: say so and show the nearest dates that have sessions (my call);
- one: ask for confirmation (✅/❌, same single-use 15-minute button as `/book`), then register;
- several: show them as buttons and ask the user to pick, then confirm.
Already registered: say so, change nothing. The organizer can `/play` into their own session. After
registering, the user sees the current headcount and the organizer gets a short DM (a failed DM is
only logged).

### /noshow

`/noshow [date] [time]`. Without arguments, lists the user's upcoming registrations as buttons.
With a match, confirm, then set status to `cancelled`. Cancelling inside the last 24 h of the game
works but the reply says the organizer can no longer cancel a court. The organizer gets a DM.

### /list and /delete

- `/list` adds `👥 N` per booking (confirmed registrations in the session).
- `/delete` confirmation shows the registered players and warns that cancelling removes their
  registrations (rows cascade away with the reservation); it also stops the booking's open poll and,
  if the poll is already closed, does nothing extra. Players are not notified in this version.

### Languages and private data

All new text goes through `i18n.t` with EN/PL/RU keys (real newlines). `/forgetme` also removes the
user's votes and registrations, and any polls they organized stay in the group (Telegram content we
cannot recall); their `booking_polls` rows are deleted so the close job skips them.

## Failure handling

Booking succeeds regardless of the poll: a failed `sendPoll` after a successful booking is reported
to the organizer with a retry button and does not touch the booking. The booking itself is never
retried (`reservations.py` rule). Duplicate taps on "Post poll" are blocked by the unique key.

## Decided with the user

- Poll offered after a successful booking; the user decides per booking.
- Voters are registered when the poll closes, not on each vote.
- Close is a fixed time before the cancel deadline, by a periodic job, period 20 minutes and
  configurable; precision of that order is acceptable.
- Short-notice bookings (closing time already past) get no poll offer.
- Others join by naming date, time, club and username or court number; always with confirmation.

## My calls (please check)

- `club_id` and `sport` stored on polls and passed as parameters everywhere, defaults from config.
- Margin before the deadline = period + 10 min (30 min), configurable.
- Options `Yes`, `Yes +1`, `No`; +1 raises the headcount but adds no roster entry.
- Session = same organizer, club, sport, date and start time; registration on its first row.
- `/play` with several matches shows buttons instead of n8n's "be more specific".
- Organizer is DMed on each `/play` and `/noshow`.
- Voters who never started the bot are named in the organizer's DM, not in the group.
- `/delete` warns about players but does not notify them.
- One spec for `/play`, `/noshow` and the poll; `/deleteall` follows separately.

## Left to the builder

- Exact argument grammar and matching rules for `/play`/`/noshow` (reuse `dates.parse` and the
  `/book` word parser where it fits); how club names are resolved while only Błonia Sport exists.
- Table column types, callback data layout, text wording, the verdict function's home (shared with
  `polls.py`).
- CDK rule for the 20-minute tick and the config surface for period and margin.
- Test shape: session grouping, `/play` matching, close job idempotency and the margin rule, with
  Telegram calls faked. A live check that `poll_answer` arrives after the webhook change.
