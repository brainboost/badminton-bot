# Login on demand: no more /register

Date: 2026-12-24. Status: design approved in conversation; this document awaits review.
Replaces the `/register` and `/unreg` parts of `2026-12-05-reservations-design.md` and
`2026-10-06-platform-core-design.md`.

**Intent.** A TwojTenis token lasts 24 hours and cannot be renewed, so registering is not a one-time
step and should not look like one. Members type the command they want; the bot asks for a login only
when it needs one, then carries on with that command.

```
You: /book fri 18:00-20:00 1 2
Bot: 🔐 Log in to TwojTenis to continue. [Log in]
     1. Tap Log in and sign in
     2. The TwojTenis home page opens. It looks logged out: that's fine.
        Menu → Copy link
     3. Come back and paste it here (15 min)
You: https://app.twojtenis.pl/?code=…     (the bot deletes it)
Bot: ✅ Connected until 25.12 16:20
Bot: Book Badminton 1, 2 …?  [✅] [❌]
```

**Scope.** Remove `/register` and `/unreg`; log in from `/list`, `/book` and `/delete`; resume the
command afterwards. Private chats only, as today.

**Not included.** Automatic redirect back to the bot (see Approaches), changes to `twojtenis_mcp`
(a separate later task), natural-language booking.

## Approaches

- **(a) Login link, address pasted back. Chosen.** The flow used today, started on demand.
- **(b) Telegram Mini App.** TwojTenis's Auth0 redirects only to `https://app.twojtenis.pl`, so our
  page never sees the code. The user would still have to paste, without an address bar to copy from.
- **(c) MCP OAuth / URL elicitation.** Needs Auth0 to accept our callback address. Checked
  2026-12-24: `app.twojtenis.pl` and `http://localhost:3000` are accepted, `example.com` gets a 403,
  the metadata advertises no client registration, and device login is off. `localhost` is the user's
  own device, not our Lambda.

## Behaviour

- **Asking.** Without a valid token, `/list`, `/book` and `/delete` reply with the login message: a
  URL button, the paste instructions and a one-line privacy note (only an access token is stored,
  used for at most 24 hours, never a password; `/forgetme` erases it with everything else).
- **Resuming.** The command's text is saved with the pending login (15 min). After a successful
  paste the bot says until when it is connected, then runs the command as if it had just been sent.
  Arguments are checked at that point, as `/book` does today.
- **Confirmation stays.** A resumed `/book` or `/delete` still ends in ✅/❌. Logging in never books
  or cancels anything.
- **Token rejected by TwojTenis (401).** The token is deleted. Before confirmation, the bot asks for
  a login and resumes the command. After ✅, it asks for a login without saving a command and tells
  the user to send it again: a booking or cancellation is never retried automatically. The same
  applies if the token expired before ✅ was tapped.
- **Several commands waiting.** Only the newest login link and its command count.
- **Failed paste** (wrong or old address, expired or used code): the bot tells the user to send the
  command again, which gives a new link.
- **No logout command.** The token expires by itself within 24 hours. `/forgetme` still deletes the
  token and the pending login, including the saved command.
- **Removed commands.** `/register`, `/unreg` and `/unregister` get no reply, like any unknown
  command.

## On a phone

- **Which browser.** A plain URL button. The user's Telegram settings decide whether it opens in
  Telegram's in-app browser or the phone's own; the Bot API has no option to choose. The
  instructions must therefore work in both and not name one browser's menu only.
- **Why not force the phone's browser.** Only a Mini App can (`WebApp.openLink`), which adds a
  screen and still needs the paste.
- **The TwojTenis phone app.** It is linked to `app.twojtenis.pl`. On iOS it claims only `/club/*`,
  `/booking/*`, `/reservation/*`, `/payment/*` and `/confirm-payment`, so our landing page `/` stays
  in the browser. On Android the claimed paths are in the app itself and unknown: if it takes `/`,
  the user lands in the app and has no address to copy.
- **Checked on an iPhone (2026-12-24, today's `/register`).** The link opens in Telegram's own web
  panel, the full address can be copied, and X closes the panel. `/list` then works. On a second
  `/register` Telegram asks "Open link?", then the TwojTenis home page appears, looking logged out.
- **The home page always looks logged out,** even when the login worked: the site ignores a login it
  did not start. The message must say so, or users will think it failed and tap ZALOGUJ. What counts
  is `?code=` in the address. Not confirmed: whether the second login really skipped the password.
- **Still to check: Android,** with the TwojTenis app installed. If the app opens instead of the
  page, revisit this section.

## Renewing the token

Not possible. Verified 2026-10-07: asking for `offline_access` returned no refresh token
(`research/2026-10-07-twojtenis-auth0.md`). There is nothing longer-lived to store beside the user
name. What helps instead is the user's own browser session at Auth0: while it lives, the login
button goes straight to the TwojTenis page without a password.

## Data

- `login#<user_id>` in DynamoDB gains one field, `command` (the command text, empty when there is
  nothing to resume). Same 15 min expiry.
- `tt#<user_id>` (the token) is unchanged: kept until its own expiry, checked on every read.
- Telegram usernames need no change: `users` is updated on every message, not only on `/start`.
- No new infrastructure or migration.

## What changes

- `reservations.py`: a shared "ask for login" step used by the three commands, the 401 path and the
  ✅ button; resuming in the paste handler; `/register` and `/unreg` removed.
- `state.py`: the `command` field.
- `locales/{en,pl,ru}.toml`: help, login, success and failure texts; the logout text goes.
- `README.md`, `docs/deploy.md`, `CLAUDE.md`: command names and the login description.

## Tests

- Each of the three commands without a token sends the login button and saves its own text.
- A successful paste runs the saved command once; `/book` stops at the confirmation.
- A 401 before confirmation saves the command; a 401 or missing token after ✅ does not, and nothing
  is retried.
- A second command replaces the first login; the first link's address is then refused.
- `/forgetme` removes the token and the pending login.
- Manual, with the owner's account on a phone: log in from `/list` and see it resume.

## Left to the builder

Exact wording of the texts, and how the resumed command reaches its handler.
