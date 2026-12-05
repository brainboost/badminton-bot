# Review notes: Court reservations — /register, /list, /book, /delete (`feat/booking`)

Reviewed 2026-12-05 at `af7d1ab` against `main` (`a967c3a`): 16 files, +934/−13, including the
spec (`docs/superpowers/specs/2026-12-05-reservations-design.md`). Also read: the Auth0 research
(`docs/superpowers/research/2026-10-07-twojtenis-auth0.md`), the pinned `twojtenis_mcp` source and
n8n's `use-cases.md`. I first read the change as an uncommitted working tree; it was committed
while I was verifying, and two parts of P2-1 were fixed in that commit. Everything below is
checked against `af7d1ab`. External claims were checked against primary sources and, wherever a
human login was not needed, live (§1). What was run is in §4.

**Verdict: approve with changes.** On the three focus areas:

- **Auth0 flow — holds up.** PKCE copy-back with the verifier kept server-side and `state` checked
  against the stored one. Verified live where possible. The notes are about wording (P3-7).
- **Token persistency — holds up.** Expiry in epoch seconds, checked again on read, deleted on a
  rejected token, re-read when ✅ is pressed. One wording fix (P3-6).
- **User interaction — this is where the P2s are.** The confirmation itself does what the spec
  says: one press, one request, never retried, and a 5xx or an empty answer is reported honestly
  now. What is still wrong is how the bot reports the rest: a partial answer reads as full
  success, some failures leave the user with no answer at all, and one message talks the user
  into a second booking. Fix those before real bookings go through the bot.

---

## 1. Load-bearing claims — verification results

| Claim (spec / code comment / research) | Status | Note |
|---|---|---|
| `/authorize` accepts `redirect_uri=https://app.twojtenis.pl` | ✅ live | The bot's own `login_link()` gets `302 /u/login`. Control with an unregistered callback: `403` "mismatch … not in the list" |
| PKCE: S256, `BASE64URL(SHA-256(verifier))`, verifier 43 chars | ✅ | The RFC 7636 appendix B vector reproduces with the code's formula; Auth0 docs: S256; 43 is the RFC minimum |
| Token request = `grant_type, client_id, code, code_verifier, redirect_uri` | ✅ | Wire capture shows exactly these five, no client secret; the same five in the Auth0 docs |
| Auth0 requires PKCE for this client | ❌ it does not | The same link without `code_challenge` also gets `302 /u/login`. The bot sends it anyway, and that is what makes a leaked pasted code useless |
| Token lasts 24 h, no refresh token | ⚠️ not re-run | Research doc, real login 2026-10-07: `expires_in` 86400, no `refresh_token` even with `offline_access`. Needs a person |
| The SPA does not spend a code it did not ask for | ⚠️ not re-run | Research doc §3 (Chrome capture): auth0-react ignores a foreign `state`. The copy-back flow rests on this |
| The bot may delete the pasted link | ✅ | Bot API 10.5 `deleteMessage`: "Bots can delete incoming messages in private chats" |
| `callback_data` fits | ✅ | `confirm:` + 32 hex = 40 of 1–64 bytes |
| "A booking or cancellation is never retried" | ✅ for the request | `ApiClient._send` makes one attempt; the library's only retries are on public GETs, before the booking request; Lambda async retries are off (`stack.py:98`). How the outcome is *reported* is P2-1 |
| "A rejected or expired token is deleted" | ⚠️ half | Rejected (HTTP 401): deleted. Expired: ignored on read, but the item stays in the table for up to a few days (P3-6) |
| TTL attribute `expires_at` | ✅ | AWS: "Number data type in Unix epoch time format at the seconds granularity"; `exchange_code` returns epoch seconds |
| Expired items must be checked on read | ✅ and needed | AWS: expired items are deleted "typically within a few days" and stay readable until then. `State._get` checks (`state.py:24-27`) |
| "5/5 is inside the free tier" (`stack.py:109`) | ✅ | 25 WCUs and 25 RCUs always free, provisioned capacity, Standard table class |
| Live availability check; slot shape | ✅ | Keys match the capture (`start: '07:00'`, `available`). The public schedule answered for +1 … +89 days: 14 courts, 4 badminton, 32 slots each |
| "`/list` and `/delete` cover the next 90 days (library limit)" | ✅ | The library lists −30 / +90 days before cancelling |
| An account that never booked anything → empty list | ✅ in the library | `_user_tech_url` raises `NO_TECH_GROUP`; no test covers it here |
| Spec: "No player count or notes: the current API has no field for them" | ⚠️ wording | No structured field, but the captured request carries `description` and `comment.text` (question 3) |
| Spec: "Verified 2026-12-05: the browser-login token lists the owner's real bookings" | author's check | Not reproducible without a login |

---

## 2. Findings

Focus areas are marked **[auth]**, **[interaction]**, **[token]**.

### P2-1 — [interaction] After the request: a partial answer reads as full success, and some failures get no answer

Two of the three ways I found in the working tree are gone in `af7d1ab`: a 5xx now gets the
"check /list" wording (`reservations.py:85-87`), and an empty answer is no longer "Booked"
(`reservations.py:256-258`). Two remain, both reproduced through the real dispatcher:

- **A 2xx with fewer items than requested is reported as full success.** `_do_book`
  (`reservations.py:273-274`) lists what came back and says nothing about the rest. One of two
  courts → `'✅ <b>Booked</b>'` with one line. Whether TwojTenis ever answers like that is
  unverified; the guard is a few lines.
- **An unexpected exception, or a reply that cannot be sent, leaves a button press unanswered.**
  `confirmation` catches `ApiErrorException` only (`reservations.py:309-315`). Anything else goes
  to `on_error` (`bot.py:385-390`), which replies only when `update.message` exists — never for
  ✅/❌. Two cases:
  - a `KeyError` from the library after the booking request: the Telegram methods sent were
    `AnswerCallbackQuery` and `EditMessageReplyMarkup`, no reply;
  - the booking succeeds, the mirror row is written, and Telegram times out on the "Booked"
    message: the same two methods, no reply. `test_booking_is_saved_even_if_the_reply_fails` pins
    the row, not what the user is told.

  For `/list`, the same class of error (a `ValidationError` on an unusual booking) gets the
  generic "Something went wrong. Please try again in a minute." — merely unhelpful on a read.

**Fix (small):** in `confirmation`, after the `ApiErrorException` clause:

```python
    except Exception:
        log.exception("%s: outcome unknown", pending["command"])
        await message.answer(t("twojtenis_unavailable", lang))  # never "try again"
        raise  # on_error keeps the ERROR log; for a button press it sends nothing
```

It also covers a reply that failed, as long as the second send gets through. And in `_do_book`,
name the requested courts that are missing from `made` (match on `location_name`, `date`,
`start_time`).

Tests to add: `KeyError` after ✅ → one reply, "check /list"; a reply that raises → a second
reply is sent; a partial `reservations` list.

### P2-2 — [interaction] A second tap on ✅ says "run the command again", and that sends a second booking

Nothing visible happens between the tap and the result. `confirmation` removes the keyboard only
once the worker runs (`reservations.py:300`), after a cold start the code itself puts at ~7 s
(`handlers.py:86`), and then makes 6–8 round trips before replying. A user who taps again gets
`expired` (`en.toml:18`): "⌛ This button has expired. Please run the command again."

Reproduced with a 0.3 s booking: `t+0.07s '⌛ This button has expired. Please run the command
again.'`, then `t+0.31s '✅ <b>Booked</b>'`. The second press books nothing — the pending item is
gone, the mechanism is right. But if the user obeys before the first booking lands, `/book` asks
the live schedule, which a booking still in flight has not reached yet, so the question is asked
again and ✅ sends a **second bulk request for the same court and time**. Reproduced end to end:
2 requests.

**Fix (small):** say what is true. `expired` → "⌛ This confirmation has expired or was already
used. If you just pressed ✅, the result is on its way; check /list if nothing arrives." (three
locales). Optionally `callback.answer(text="Booking…")`: it shows as a toast, so the wait is
visible.

**Fix (robust):** mark the item instead of deleting it — `UpdateItem SET used_at = :now` with
`ConditionExpression user_id = :u AND attribute_not_exists(used_at)` — so a second press can be
told "already confirmed" instead of "expired".

### P2-3 — [interaction] The price and the unpaid status are never shown

The captured real booking (`tests/fixtures/booking_blonia_2026-10-10.json`) is created with
`payment.status: "awaiting"` and `amountToPay: 110`, and the library sends the same `awaiting` block
for every booking it makes. The user is asked "Book these courts?" with no amount
(`reservations.py:223-225`), the receipt has none either (`reservations.py:273-274`), and `/list`
does not mark unpaid bookings — although the API returns `price` and `payment` in the booking
response and in `/list`'s data, and the library passes both through (`price`, `payment`,
`amount_to_pay`). n8n did not show them either, so this is carried over, not a regression. It is
still the one part of a booking that costs money.

**Fix (small):** show `price` in `_line` when present, and a "to pay: 220 zł" line in `book_ok`
and `/list` for unpaid bookings. Showing the amount *before* ✅ needs `calculate-price`, which the
library keeps private (`_calculate_price`): an upstream request, fine to defer.

### P3-4 — [interaction] `/delete` offers ✅ after the cancellation deadline; `/book` doesn't warn

`reservations.py:245-247` prints `cancel_until` but never compares it with now. For a booking
whose deadline passed, at 18:00: "Cancel this booking? … TwojTenis allows cancelling until 05.12
10:00." with both buttons — ✅ then ends in "TwojTenis refused". In the capture the deadline is
exactly 24 h before the start, so a booking made inside those 24 h can never be cancelled, and
`/book` does not say so. Fix: no buttons when `when <= now()`; one warning line in the `/book`
confirmation when `start − 24 h` is already past. While there, convert `when` to Warsaw time if
the API ever sends an offset (today it sends naive local time).

### P3-5 — [interaction] Raw error bodies as user text

For every 4xx, `_failed` puts `details["body"][:200]` into the message (`reservations.py:88-90`).
A 409 arrives as `'TwojTenis refused: {"type":"https://tools.ietf.org/html/rfc9110#section-15.5.10",
"title":"Conflict",…}'`. Parse JSON for `detail` / `title`, strip tags otherwise, fall back to
the status code. A 409 on ✅ would mean the slot was taken meanwhile; that case could reuse
`book_taken`.

### P3-6 — [token] "Stored for at most 24 hours" is not what the table does

The privacy note in `register_link` (`en.toml:31`) and the comment at `state.py:25` ("up to ~48 h")
understate it. 16 minutes after a token that was given 60 s: `get_token` returns `None`, the item
is still in the table, and AWS deletes it "typically within a few days". The token is past its own
expiry by then, so it is useless — but say so: "I stop using it after 24 hours; the stored copy is
removed automatically within a few days." Optionally delete on read in `_get` once `expires_at`
has passed.

### P3-7 — [auth] What the pasting user sees

- The research doc notes that the landing page still shows "ZALOGUJ"; `register_link` does not say
  to ignore it. One sentence.
- The filter is the exact host plus `code=` (`reservations.py:132`). A link on a look-alike host,
  or the bare code that the research doc says the bot "should accept", is handled as chat: it
  reaches the chat model (reproduced through the dispatcher) and, with consent, the saved history.
  Harmless — a code without the verifier is worthless — but the user gets small talk instead of
  `register_failed`. Match on `twojtenis` and `code=`, and add "paste the whole address, not just
  the code" to `register_failed`.
- `exchange_code` keeps only `HTTP 403` (`twojtenis.py:60-61`), so the log cannot tell an expired
  code (`invalid_grant`) from a client problem. Log the response's `error` and
  `error_description`; never the success body.

### P3-8 — [token] Bookings cancelled elsewhere stay 🏸 in `/show`

The mirror is write-only from the bot's side (`db.py:40-51`). Cancel on the website and the row
stays `active`, so `/show` keeps 🏸 over a free slot until the date passes. Cheap reconcile: where
`list_bookings` already has the live list (`reservations.py:170-174`), mark the user's `active`
rows whose id is not in it as cancelled.

### Questions for the author

1. P2-3: what does the club do with an `awaiting` booking — pay at the desk, pay online, or is it
   released after some time? That decides whether this is P3 or P2.
2. Should `/forgetme` cover TwojTenis too? Today it leaves the token (at most 24 h; `/unreg`
   removes it), pending logins and confirmations, and the `reservations` rows (verified: 2 rows
   left). The texts are accurate, so this is a product call.
3. The spec says the API has "no field" for player count or notes. The captured request has
   `description` and `comment.text`, and n8n's `/book` took `players`. Worth writing "4 players"
   into the description?
4. Can TwojTenis create two overlapping bookings for the same player? The damage in P2-2 depends
   on it; I did not try.

### Nits

- `reservations.py:54`: `c.isdigit()` is true for `²`, and `int("²")` then raises: `/book fri 18-19
  ²` ends in the generic error. `isdecimal()`.
- `_failed` is shared with the read paths (`/list`, the `/delete` lookup, `/book`'s schedule
  fetch). A 5xx on those now says "Check /list before trying again: the change may have gone
  through", although nothing was attempted. A flag with a plainer text would do.
- The receipt now waits for the mirror writes to Neon (`reservations.py:259-272`). An error there
  costs nothing; a hang would delay the answer.
- `_day` formats `%a` from the C locale: "Sat 12.12.2026" in all three languages.
- Later pages of `/list` start with a booking: no title, no "2/4" (120 bookings → 4 messages).
- A day.month that reads two ways takes DD.MM first, like `/show` (`05.03` said in December → 5
  March 2027). Fine, the confirmation shows the date; pin it with a test.
- `State.first_seen` is still unused. Telegram's docs say `update_id` "allows you to ignore
  repeated updates". Harmless today: delete it or wire it.
- `main()` passes `store=None` without `TABLE_NAME` (`bot.py:419`), and the worker builds
  `Table("")` (`handlers.py:108`). Both end in the generic error instead of a log line that says
  why.
- `grant_read_write_data` is broader than Get/Put/Delete on one table. Fine at this size.
- `State` calls are synchronous boto3 inside async handlers. One update per invocation, so it only
  blocks that update.
- `InlineKeyboardButton.style` exists in Bot API 10.5 and in aiogram 3.31: `success` and `danger`
  for ✅ and ❌.
- `history.forget`'s docstring still lists `/unreg`, which now only removes the token.
- Tests worth adding: `/list` in a group stays silent (pins the private-chat filter,
  `reservations.py:25`); a second ✅ gets the new wording; `NO_TECH_GROUP` → "No bookings";
  `success: False` on delete.

---

## 3. Decisions that hold up (no change)

**Auth0 flow**

- PKCE copy-back: the verifier stays server-side and `state` is checked against the stored one
  (`reservations.py:143`). Auth0 does not force PKCE on this client; the bot's codes are bound to
  its verifier anyway. So the pasted link, which passes through Telegram's cloud, is worthless on
  its own.
- The pasted message is deleted before anything else, whatever happens next, and a failed delete
  is logged rather than raised.
- A second `/register` replaces the pending login, so the first link can no longer be completed.
- The code is exchanged server-side, from no origin, with exactly the documented five fields.

**Token persistence**

- One item per user, `expires_at` = the token's own expiry in epoch seconds, checked again on read.
- Re-read when ✅ is pressed (`reservations.py:306`), so `/unreg` or an expired token between the
  question and the answer is caught.
- HTTP 401 deletes the token and points at `/register`. Everything user-facing is in Warsaw time.
- I found no path that logs the token: the library does not log, `_failed` logs the status and the
  error body, and the bot never puts it in a message.

**Interaction**

- Private chats only, on the router (`reservations.py:25`). A group `/list` sends nothing
  (reproduced).
- The confirmation is a conditional delete on `user_id`: one press, one request, another user is
  refused. The double tap books once; only its wording is wrong (P2-2).
- A 15-minute lifetime on the pending item; `callback.answer()` first; ids in `<code>`; "Keep as
  is" on the cancel button.
- Live availability before the question, with the same slot keys as the capture; the half-hour grid
  is enforced in the parser.
- A 5xx and an empty answer from TwojTenis are reported as unknown, not as a refusal.
- The mirror in `reservations` is written before the receipt, and each row is best effort, so a
  booking is mirrored even if the reply fails. Verified on Postgres 16.2 (§4).
- Leaving out `/deleteall`: it would cancel the standing weekly bookings.
- Spec, `/help`, `/start`, `CLAUDE.md` and `docs/deploy.md` say the same thing, and the three
  locales have the same keys and placeholders (the suite checks it).

---

## 4. What was run

All at `af7d1ab`.

| Check | Result |
|---|---|
| `ruff check`, `ruff format --check` | clean |
| `pytest -q` | 296 passed, 24 deselected; 26 of them in `tests/test_reservations.py` |
| `tests/test_infra.py` (in the suite) | the table's TTL and the worker's `TABLE_NAME` are asserted in the template |
| Reproductions with the suite's fakes and the real dispatcher | as quoted in §2: a partial result; `KeyError` after ✅ and a reply that cannot be sent (both: no reply); `ValidationError` on `/list` (generic text); second tap and the chain to a second request; past deadline; `²`; a raw 409 body; later pages; group `/list` silent; look-alike link reaches the chat model. Confirmed fixed: a 5xx and an empty answer get the "check /list" wording |
| `login_link()` / `exchange_code()` on a mocked transport | challenge matches the RFC 7636 test vector; the form has the five fields; a 403 keeps only `HTTP 403` |
| Live, read-only | Auth0 `/authorize` ×3 (no redirects followed) and `/.well-known/openid-configuration`; the public schedule for +1, +7, +14, +30, +60 and +89 days |
| `add_reservation` / `cancel_reservation` on an embedded Postgres 16.2 (throwaway data dir) | 🏸 on 18:00–19:30 for an 18–20 booking, 20:00 excluded; the same id twice → 1 row; cancel → grid clear and the `/memory` count gone; `HH:MM` and `HH:MM:SS` both accepted; unknown `user_id` → `ForeignKeyViolation`. The same statements as `test_reservation_add_is_idempotent_and_cancel`, which is deselected without `TEST_DATABASE_URL` |

Not run: a real `/register` and booking against TwojTenis (needs a person, and it would create and
cancel real bookings), a deployed stack, the Telegram smoke test.

---

## 5. Sources

- Auth0: Authorization Code Flow with PKCE, token request and response:
  <https://auth0.com/docs/get-started/authentication-and-authorization-flow/authorization-code-flow-with-pkce/call-your-api-using-the-authorization-code-flow-with-pkce>
- Auth0 tenant, live: `https://twojtenis.eu.auth0.com/.well-known/openid-configuration` (`S256`
  offered; `none` among the token endpoint's auth methods)
- RFC 7636 (PKCE), appendix B: <https://www.rfc-editor.org/rfc/rfc7636>
- Telegram Bot API 10.5 (2026-11-22): <https://core.telegram.org/bots/api> — `deleteMessage`,
  `InlineKeyboardButton.callback_data`, `answerCallbackQuery`, `editMessageReplyMarkup`,
  `sendMessage`, `Update.update_id`
- DynamoDB TTL: <https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html>
- DynamoDB free tier: <https://aws.amazon.com/dynamodb/pricing/>
- `twojtenis_mcp` at the pinned revision `1bbea0a`, installed source: `client.py`, `router.py`,
  `tech_group.py`, `endpoints/reservations.py`
- n8n reference: `use-cases.md`, UC-05, UC-06, E-01 … E-04
