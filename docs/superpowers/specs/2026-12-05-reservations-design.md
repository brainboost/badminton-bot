# Court reservations: /register, /list, /book, /delete

Date: 2026-12-05. Narrows sub-project 2 of the platform core design.

**Intent.** Members manage their own Błonia Sport bookings from Telegram, through the
`twojtenis_mcp` library. Verified 2026-12-05: the browser-login token lists the owner's real
bookings (two courts every Saturday).

**Scope.** `/register`, `/unreg`, `/list`, `/book`, `/delete`, confirm/cancel buttons. Private chats
only. Not included: `/deleteall` (it would also cancel the permanent weekly bookings), `/play`,
`/noshow`, natural-language booking, resuming a command after login.

**Approaches.** (a) Import the library's endpoint classes in the worker: no extra process, same code
as the MCP tools. Chosen, as in the platform core spec. (b) Run the MCP server and speak MCP to it:
a second process inside Lambda for nothing. (c) Call the HTTP API directly: duplicates the library.

**Behaviour, following n8n unless noted.**
- Book and cancel run only after ✅ on a confirmation (15 min, single use, same user).
- `/delete <id>` takes the id shown by `/list`, one booking at a time.
- `/book <date> <from>-<to> <court>...`, e.g. `/book fri 18:00-20:00 1 2`. n8n took JSON here and
  relied on its NLP parser for humans. Courts are badminton courts; several go in one bulk request.
- The booking's description is the text after the courts (`6p` means "6 players"); without it,
  "4 players" per court (n8n's default). The library takes no description, so the bot's client
  sets it on the outgoing request. Not yet checked that TwojTenis keeps it.
- Payment is out of scope: the team pays at reception after the game. Prices are shown after
  booking and in `/list`.
- No cancel button once `cancel_until` has passed; `/book` warns inside the last 24 h.
- `/list` marks bookings cancelled elsewhere as cancelled in `reservations`.
- `/forgetme` deletes the token, pending login and `reservations` rows, not the bookings.
- Availability is checked live before asking for confirmation.
- `/list` and `/delete` cover the next 90 days (library limit for cancelling).
- A booking or cancellation is never retried. After a network error the user is told to check
  `/list`.
- A rejected or expired token is deleted and the user is told to `/register` again.
- Bookings made or cancelled here are mirrored in `reservations` (drives 🏸 in `/show`).

**Infra.** DynamoDB table `bot-state` (TTL `expires_at`) for tokens, pending logins and
confirmations; the worker gets read/write and `TABLE_NAME`.
