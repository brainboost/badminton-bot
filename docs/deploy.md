# Deploy

The stack has six Lambdas:
- `Refresh`: EventBridge, every 30 min 07:00–22:30 Europe/Warsaw, writes the schedule into Neon.
- `Webhook`: public Function URL. Checks Telegram's secret token and async-invokes the worker.
- `Worker`: handles the update (`/show`, free-text LLM chat).
- `PollPost` / `PollClose`: the weekly attendance poll (see [Weekly poll](#weekly-poll)).
- `BookingPollsClose`: every 20 minutes, closes the polls offered after `/book` (see
  [Booking polls](#booking-polls)).

Deploying does **not** move the bot: Telegram keeps sending updates wherever the webhook points
(n8n, for the production bot) until you run `scripts/set_webhook.py`.

## One-time setup
1. **Alarm email:** set it in your user-level CDK settings, `~/.cdk.json` (outside the repo; CDK
   merges it into every app). Keep the same address on every deploy, or SNS re-creates the
   subscription and asks you to confirm it again:
   ```json
   { "context": { "alarm_email": "<email>" } }
   ```
2. **AWS:** working credentials (`aws sts get-caller-identity --profile <profile>`); set
   `AWS_PROFILE=<profile>` so the `cdk` and `aws` commands below use it, then
   `npx aws-cdk@2 bootstrap aws://<account>/eu-central-1`.
3. **Neon:** create project `badminton-bot` in AWS eu-central-1. Apply the schema with the **direct**
   (non-pooled) URL: `uv run scripts/db_init.py "<direct url>"`. It runs every `migrations/*.sql`
   in name order (`003` adds the RAG tables); all are idempotent, so re-run it after pulling a new migration, before
   deploying. Optionally create a branch `test` for `TEST_DATABASE_URL`.
4. **Secrets** (pooled URL for the Lambda). `config.load()` requires the first three;
   `openrouter_api_key` is optional (without it, chat uses only freellmpool's keyless providers):
   ```sh
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/database_url --value "<pooled url>"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/bot_token --value "<token from BotFather>"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/webhook_secret --value "$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/openrouter_api_key --value "<key from openrouter.ai>"
   ```
   RAG parameters (optional; without the Cloudflare pair, knowledge search and the eval judge are
   off, and `scripts/ingest.py` refuses to run):
   ```sh
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/cloudflare_account_id --value "<account id>"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/cloudflare_api_token --value "<Workers AI token>"
   aws ssm put-parameter --region eu-central-1 --type String --name /badminton-bot/rag_eval --value log
   ```
   **Fallback Cloudflare accounts** (optional): the free allowance is 10,000 neurons per account
   per day (resets 00:00 UTC). Add `cloudflare_account_id_1` + `cloudflare_api_token_1` (then `_2`
   ... up to `_5`, same types as above); when the account before runs out (error 4006) the next one
   is used, and the empty one is skipped for the rest of the UTC day. An incomplete pair is
   ignored. Applies on the next cold start or a redeploy. Scripts (`ingest.py`, `rag_recall.py`)
   use the same logic. Mind each account's own plan before relying on it.

   **Reranker** (optional): `aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/liquid_api_key --value "<Liquid AI key>"`.
   Search then reranks the whole fused pool (~30 chunks) with Liquid's `d1.2-ultra` decision model,
   one call per passage (about $0.0007 per search). Queries and public passage text go to Liquid.
   Without the key, or when it fails, search keeps the fused order. Applies on the next cold start
   or a redeploy.

   `rag_eval` is `off`, `log` (default: judge every RAG answer, store scores in `rag_evals`) or
   `feedback` (also rewrite/flag low-confidence answers). Changes apply on the next Lambda cold
   start or a redeploy. Keep `log` until the judge check is done.

   Debugging: `--name /badminton-bot/rag_debug --value on` (String) appends a tagline to every
   answer: triad scores, top relevance, model, latency and the sources used (chunk id, reranker
   score, document › section). In `log` mode it judges before replying, so answers get slower.
   Everyone sees it — set back to `off` when done (same cold-start rule; local: `RAG_DEBUG=on`).

   Admins: `--name /badminton-bot/admin_ids --value "<telegram user id>[,<id>...]"` (String)
   enables `/rag list` (ingested documents: title, chunks, kind, language, date) for those users;
   everyone else gets no reply. Local: `ADMIN_IDS=...`.


## Deploy
`uv run scripts/build_lambda.py && npx aws-cdk@2 deploy`.
Confirm the SNS subscription email once. Alarms: 3+ failed refreshes in an hour; any worker,
webhook or poll-job error. Note the `WebhookUrl` output.

## Court reservations
`/list /book /delete` need the `BotState` DynamoDB table, created by the stack
(the worker gets `TABLE_NAME`). No SSM parameters. In a private chat, a command that needs a
TwojTenis login sends a login button and resumes after the user pastes back the address; the token
lasts 24 h. Local polling needs `TABLE_NAME=<table>` and AWS credentials. Designs:
`docs/superpowers/specs/2026-12-05-reservations-design.md`,
`docs/superpowers/specs/2026-12-24-login-on-demand-design.md`.

## Booking polls
After a successful `/book` the bot offers the organizer a poll in the group (`poll_chat_id`
in SSM, the same group as the weekly poll; without it no offer is made). `BookingPollsClose`
runs every `TICK_MINUTES` (20, in `poll_close.py`; the schedule follows it) and closes polls
whose `close_at` has passed: `close_at` is TwojTenis's cancel deadline minus `CLOSE_MARGIN`
(tick + 10 min = 30 min). Closing stops the poll, signs the yes-voters up for the game and DMs
the organizer the head-count and a keep-or-cancel hint. A game less than 24 h away gets no offer.

- **Migration `005`** adds `booking_polls` and `poll_votes`: re-run `scripts/db_init.py`
  before deploying.
- **Votes missing:** if Telegram counts more voters than are stored, the organizer gets a warning
  instead of a head-count and the job fails once (alarm): check the webhook step below.
- **Webhook:** re-run `scripts/set_webhook.py` once, so Telegram sends `poll_answer` updates
  (see [Point the bot at the webhook](#point-the-bot-at-the-webhook)). Without it votes are
  never stored and nobody is signed up at close.
- **Optional SSM:** `default_club_id` and `default_sport` (default Błonia Sport, badminton)
  are what commands use when none is named.
- **Smoke test:** `/book` a game several days ahead, press 📊, vote in the group, then invoke
  `BookingPollsClose` after temporarily setting that poll's `close_at` in the past
  (`UPDATE booking_polls SET close_at = now() WHERE ...`): the organizer gets the DM and
  `/list` shows `👥 N`.
- A failed close raises, so the Lambda-errors alarm fires; the poll stays open and the next
  tick retries (registrations are idempotent). A DM that keeps failing is dropped after 24 h.

## Weekly poll
`PollPost` (Sunday 20:00 Europe/Warsaw) posts the attendance poll for the coming Saturday;
`PollClose` (Friday 12:00) stops it, adds up the players (a "Yes +1" counts twice) and DMs each
admin a recommendation (enough courts, consider booking one more, or consider cancelling one
before the Friday 19:00 TwojTenis deadline). The bot never books or cancels anything. The
template (slot, courts, texts, thresholds) lives in `src/badminton_bot/polls.py`; spec
`docs/superpowers/specs/2026-11-29-weekly-poll-design.md`.

- **Group chat id:** `aws ssm put-parameter --region eu-central-1 --type String --name /badminton-bot/poll_chat_id --value "<chat id>"`
  (negative for groups). Point it at a test group first; switch to the real group after the
  smoke test below. Changes apply on the next Lambda cold start or a redeploy. Without it
  `PollPost` fails with `poll_chat_id is not set in SSM`.
- **Migration `004`** adds `weekly_polls`: re-run `scripts/db_init.py` before deploying.
- **Admins** are the SSM `admin_ids`. They must have started the bot (`/start`) to receive DMs.
  One admin's failed DM is only logged (`admin DM failed`); if no admin can be reached,
  `PollClose` still closes the row and then fails, so the alarm email fires. `PollClose` also
  alerts the admins and fails when Friday comes and no poll was ever recorded for that week.
- **Pinning** is off by default (many groups don't give bots admin rights). Set `pin=True` on
  the template to pin the poll; the bot then needs the "pin messages" admin right, otherwise the
  poll is still posted and the admins get a "could not pin" DM.
- **Smoke test** (test group, test bot): invoke `PollPost`, check the poll, invoke it again and
  confirm there is no second poll, vote, invoke `PollClose`, confirm the admin DM and the final
  results (`MSYS_NO_PATHCONV=1` in Git Bash):
  ```sh
  aws lambda invoke --profile <aws-profile> --region eu-central-1 --function-name <PollPost function name> \
    --payload '{"poll":"sat-badminton"}' --cli-binary-format raw-in-base64-out out.json
  ```
  Function names are in the CloudFormation stack resources (`PollPost…`, `PollClose…`).
  **Before switching `poll_chat_id` to the real group, delete the test rows**, or the real
  Sunday post sees "already posted" for that week and skips it (and `PollClose` would stop the
  test poll): `DELETE FROM weekly_polls WHERE chat_id = <test chat id>;`.
- **First Friday after a deploy:** if you deploy between Sunday 20:00 and Friday 12:00, there is
  no row for that week. `PollClose` DMs the admins "No poll was recorded" and the
  `PollCloseFailing` alarm fires. That is expected; post that week's poll by hand.
- **Recovery (real group):** if `PollPost` failed after the poll went out, or someone deleted
  the poll, fix the row instead of rerunning blindly: `DELETE FROM weekly_polls WHERE poll_id =
  'sat-badminton' AND slot_date = 'YYYY-MM-DD';` then invoke `PollPost` (a poll that is still in
  the group needs its row inserted by hand instead, or the rerun posts a second one).
- **Which bot posts:** the poll and the admin DMs come from the bot whose token is in SSM
  `bot_token`. While the stack holds the test bot's token, that is the bot the group sees.
- **Another chat later:** add a `TEMPLATES` entry (own id, schedule, admins, language, texts) and a
  per-chat SSM chat id; the CDK creates the schedule pair per template. Only the single
  `poll_chat_id` is wired today.

## Knowledge base (RAG)
The stack has an S3 bucket for the source files of ingested documents (output `KnowledgeBucket`,
retained on stack deletion, private). Ingest from your machine, not a Lambda:
```sh
uv run scripts/ingest.py FILE... --profile <aws-profile>
```
It extracts, chunks, contextualizes and embeds each file, stores chunks in Neon, uploads the
original to `originals/<sha256>/<name>`, then runs `VACUUM ANALYZE chunks` to refresh BM25
statistics. Re-ingesting identical bytes reports `duplicate` (to re-process with new chunking,
delete the `documents` row first). Exit code 1 if any file failed.

Classify / outline / contexts use DeepSeek (`deepseek-v4-pro`, thinking off; a few cents per
document) when `/badminton-bot/deepseek_api_key` (SecureString) exists; the script reads it
directly, so the Lambda never sees it. `--llm deepseek-flash` or `--llm gemma` (Workers AI, free)
for comparison. Documents then go to DeepSeek's API (China) — fine for public rules, decide per
document for anything private. Embeddings always come from Workers AI.
- A new version under a different file name is a second document. Pass
  `--replace <old file name>` (one file per run; the name is in `/rag list`) to drop the old
  one in the same transaction as the write.
- Replacing a document leaves its old original in S3.
- PDF figures are dropped (text and tables only).
- Cloudflare's free allowance (10k neurons/day) is shared with the bot's live judge: run big
  ingests at night.
- `uv run pytest -m integration` RAG tests need a database with the `lakebase_text` extension
  (a Neon branch; local pgserver lacks it).

### Retrieval quality
`uv run scripts/rag_recall.py --profile <aws-profile>` runs the questions in `evals/questions.json`
(`document` = `documents.name`, `section` = expected section path prefix) through `search` and prints
recall@5 and MRR. No LLM calls. Run it after every ingest or model change.
Baseline (2026-11-02, BWF Laws 4.1 v5.0 + Vocabulary 4.1.5 v7.0, 42 questions incl. 2 PL + 2 RU, section packing + rerank blend): contexts by deepseek-v4-pro recall@5 0.95 · MRR 0.93; deepseek-flash 0.93 · 0.92; gemma 0.95 · 0.87 (chunk-per-clause + rerank-only was 0.90 · 0.70).
+ Alternative Laws 4.1.4 v2.0, 45 questions, lead-in lines + edition in titles: recall@5 0.96 ·
MRR 0.86. (2026-11-30: the 5 PL/RU questions are now their English translations, because the model
translates the query before `search_knowledge` and the recall check has no LLM; `document` is a
file-name stem, so a `--replace`d edition still counts; 33 documents in the base: recall@5 0.98 ·
MRR 0.87. 2026-12-01: Liquid `d1.2-ultra` reranker on the whole fused pool instead of bge blended into the top 20: recall@5 1.00 · MRR 0.99, recall@1 0.96.)
MRR fell because Laws questions (29-all, intervals, change of ends) now also match the
Alternative Laws, which sometimes rank first; both reach the model, which must show both.

Before setting `rag_eval=feedback`, hand-label ~30 answers (EN/PL/RU, some deliberately
ungrounded) taken from local runs or chat transcripts, score the same answers with a local Clef
judge run (`evals.judge`), compare per language, and set the thresholds from that. `log` mode
stores scores only, never question or answer text, so it can't supply the answers.

## Point the bot at the webhook
`uv run scripts/set_webhook.py <WebhookUrl> --profile <profile>` sets the webhook for the bot whose token is in SSM
`/badminton-bot/bot_token`, with the secret from `/badminton-bot/webhook_secret`. While n8n is
live, keep a **test bot** token in SSM; for the production bot this command is the cutover
(rollback: run `setWebhook` back to the n8n URL). Polling (`python -m badminton_bot.bot`) stops
working for a bot that has a webhook.

The webhook subscribes to `message`, `callback_query` and `poll_answer`. The booking polls
(`/book` offers a group poll) need `poll_answer`: **re-run `set_webhook.py` once after deploying
the version that introduced them**, or votes never reach the bot and nobody is signed up when a
poll closes. Telegram sends `poll_answer` only for non-anonymous polls the bot itself posted.

## Verify
1. Invoke once: `aws lambda invoke --region eu-central-1 --function-name <Refresh fn> out.json`
   (name: `aws lambda list-functions --region eu-central-1 --query "Functions[?contains(FunctionName,'Refresh')].FunctionName"`).
2. In Neon: `SELECT date, count(*), sum(is_available::int) FROM club_schedules WHERE sport = 'badminton' GROUP BY date ORDER BY date;`
   → 8 days (today..+7), 128 badminton slots each.
3. Chat: message the bot privately (or mention it in a group) → an answer within ~30 s.
   Worker logs: `aws logs tail /aws/lambda/<Worker fn> --region eu-central-1 --follow`.
