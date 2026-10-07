# TwojTenis Auth0 — real state (2026-10-07)

Goal: let a bot user log in in **their own browser** and hand the bot a token. No headless browser in Lambda.
Method: raw HTTP probes with fake credentials (curl), SPA bundle inspection, Chrome check of SPA behaviour. No credentials typed; no token values recorded.

## 1. Tenant facts

| Item | Value | Source |
|---|---|---|
| Domain | `twojtenis.eu.auth0.com` | `/.well-known/openid-configuration` → `issuer` |
| SPA client_id | `86BsGMVf8imqTkuKVkxeW2FalNALsO4y` (public, PKCE, no secret) | `https://app.twojtenis.pl/static/js/main.d6ead3b8.js` |
| Audience | `https://api.twojetenis.pl` (extra `e` is real) | same bundle |
| SPA config | auth0-react 2.2.4, `useRefreshTokens:false`, `cacheLocation:"localstorage"`, `redirect_uri: window.location.origin`, scope `openid profile email` | same bundle |
| Tenant grants | `authorization_code, refresh_token, password, implicit, device_code, token-exchange, …` | openid-configuration `grant_types_supported` (tenant-wide, not per client) |
| Device endpoint | `https://twojtenis.eu.auth0.com/oauth/device/code` exists | openid-configuration |

## 2. Flows allowed for this client

| Probe | Result | Meaning |
|---|---|---|
| `POST /oauth/device/code` (client_id, audience, scope incl. offline_access) | **403** `{"error":"unauthorized_client","error_description":"Grant type 'urn:ietf:params:oauth:grant-type:device_code' not allowed for the client."}` | Device flow **disabled** |
| `POST /oauth/token grant_type=password` (fake user) | **403** `{"error":"unauthorized_client","error_description":"Grant type 'password' not allowed for the client."}` | ROPC **disabled** (not a credentials error) |
| `POST /oauth/token grant_type=refresh_token refresh_token=x` | **403** `{"error":"invalid_grant","error_description":"Unknown or invalid refresh token."}` | Refresh grant **allowed** |
| `POST /oauth/token grant_type=authorization_code code=x` | **403** `{"error":"invalid_grant","error_description":"Invalid authorization code"}` | Code exchange **allowed** from a server (no Origin header needed) |

Allowed `redirect_uri` (`GET /authorize?response_type=code&client_id=…&redirect_uri=…&code_challenge=…&code_challenge_method=S256`):

| redirect_uri | Status |
|---|---|
| `https://app.twojtenis.pl`, `https://app.twojtenis.pl/` | **302** → `/u/login` (allowed) |
| `http://localhost:3000`, `http://localhost:3000/` | **302** → `/u/login` (allowed; leftover dev callback) |
| `https://app.twojtenis.pl/callback`, `/login`, `https://twojtenis.pl`, `https://example.com`, `http://localhost` (other ports 3001/4200/5173/8080), `http://127.0.0.1:3000`, `https://localhost[:3000]`, `capacitor://localhost` | **403** "Callback URL mismatch. … is not in the list of allowed callback URLs" |

## 3. Copy-back code flow

Bot builds its own PKCE URL (`verifier` kept server-side, `state` random) → user logs in → Auth0 redirects with `?code=…&state=…` → user pastes the URL to the bot → bot exchanges `code` + `code_verifier` at `/oauth/token`.

- **redirect_uri=https://app.twojtenis.pl**: loaded `https://app.twojtenis.pl/?code=dummy&state=dummy` in Chrome with network capture. **No request to `twojtenis.eu.auth0.com`** happened, and `?code=` **stayed in the URL**. auth0-react only exchanges a code when it finds its own transaction for that `state`; a foreign state is rejected locally, so the code is **not burned**. The page renders normally (shows "ZALOGUJ"), and the user copies the URL from the address bar.
- **redirect_uri=http://localhost:3000**: the browser shows "site can't be reached", but the address bar holds the full `?code=…` URL. No app JS runs, so nothing can consume the code. It looks broken to users, and the callback may be removed by TwojTenis at any time, because it's a dev leftover.
- Auth codes are single use and short-lived (Auth0 default; exact TTL not measured), so the user must paste promptly. The bot should accept either the whole URL or just the code.

## 4. Token lifetimes

| Item | Value | Evidence |
|---|---|---|
| Access token lifetime | **86400 s (24 h)** | SPA cache entry in a logged-in Chrome: `expires_in: 86400`, JWT `exp - iat = 86400`, `scope: "openid profile email"`, `aud: [api.twojetenis.pl, …/userinfo]` |
| SPA refresh token | **none** (`useRefreshTokens:false`; cache body has no `refresh_token`) | localStorage key `@@auth0spajs@@::86BsGMVf8imqTkuKVkxeW2FalNALsO4y::https://api.twojetenis.pl::openid profile email` |
| SPA renewal | Silent auth through the Auth0 session cookie (an iframe with `prompt=none`); a token issued minutes before the check shows it works | `iat` ≈ page-load time |
| `refresh_token` with `offline_access` | **UNVERIFIED.** Needs one real login. It's issued only if the API has "Allow Offline Access" on; otherwise Auth0 silently omits it. | — |
| Rotation / absolute / idle lifetime | **UNVERIFIED.** Needs a real refresh: compare the old and new `refresh_token`, then reuse the old one (rotation → `invalid_grant`). | — |

Remaining experiment (the user runs it, so the bot never sees their credentials): open a bot-style PKCE URL with `scope=openid profile email offline_access`, log in, paste the redirect URL, exchange it with curl, and note whether `refresh_token` is present. Then refresh twice to check rotation.

## 5. Other findings
- The SPA token sits in `localStorage` under the key above. A user could copy `body.access_token` from devtools, but it's **24 h only** with no refresh token, which is useless for a bot and too hard for phone users.
- The tenant advertises `token-exchange` and `jwt-bearer`, but this client almost certainly doesn't allow them (not probed; this client only allows browser grants).
- Only one redirect target the SPA ignores is usable (`https://app.twojtenis.pl`). The bot can't use its own callback domain, so the code can't be delivered to the bot automatically.

## Recommendation (ranked)

1. **PKCE copy-back via `https://app.twojtenis.pl`.**
   UX: `/register` → bot sends a link → user logs in on the normal TwojTenis login page → lands on the TwojTenis home page → copies the address bar URL (Telegram in-app browser: ⋮ → Copy link) → pastes it into the bot. The bot deletes the message and exchanges the code.
   Robustness: uses the production callback, so it won't disappear. It relies on auth0-react ignoring a foreign `state` (observed).
   Re-login: if `offline_access` yields a refresh token, only when it expires (depends on tenant settings, unverified). If not, **every 24 h**, which would make the bot impractical for bookings. **Verify the refresh token first.**
2. **Same flow via `http://localhost:3000`.** Nothing can consume the code, but there's an error page and the callback can vanish. Keep only as a fallback if TwojTenis' SPA starts consuming foreign codes.
3. **Paste the access token from devtools.** 24 h, desktop only. Not viable.
4. Device flow or ROPC: **disabled** (403 `unauthorized_client`). Ask TwojTenis to enable device flow for this client; that would be the clean bot UX.

If no refresh token is issued, the alternatives are a headless-browser login (rejected) or asking TwojTenis for an API client or device flow.

## Verified 2026-10-07: no refresh token

Real run of the copy-back flow (user already had an Auth0 session):
- `/authorize` with our PKCE challenge and `scope=openid profile email offline_access` redirected silently (no login form) to `https://app.twojtenis.pl/?code=…&state=…`.
- `POST /oauth/token` `grant_type=authorization_code` from the `app.twojtenis.pl` origin → **200**, `access_token`, `id_token`, `scope: "openid profile email offline_access"`, `expires_in: 86400`. **No `refresh_token`**, even though `offline_access` is echoed in the scope (the API has offline access off, or the SPA client has rotation off).

Consequence: the bot can hold a user token for at most 24 h. Re-auth = the same link again; while the user's Auth0 SSO session lives it is one tap (silent redirect) + paste, otherwise a full login. A server cannot renew silently (`prompt=none` needs the browser's Auth0 cookie).
