# Deploy

The stack has three Lambdas:
- `Refresh`: EventBridge, every 30 min 07:00–22:30 Europe/Warsaw, writes the schedule into Neon.
- `Webhook`: public Function URL. Checks Telegram's secret token and async-invokes the worker.
- `Worker`: handles the update (`/show`, free-text LLM chat).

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
   in name order; all are idempotent, so re-run it after pulling a new migration, before
   deploying. Optionally create a branch `test` for `TEST_DATABASE_URL`.
4. **Secrets** (pooled URL for the Lambda). `config.load()` requires the first three;
   `openrouter_api_key` is optional (without it, chat uses only freellmpool's keyless providers):
   ```sh
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/database_url --value "<pooled url>"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/bot_token --value "<token from BotFather>"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/webhook_secret --value "$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/openrouter_api_key --value "<key from openrouter.ai>"
   ```


## Deploy
`uv run scripts/build_lambda.py && npx aws-cdk@2 deploy`.
Confirm the SNS subscription email once. Alarms: 3+ failed refreshes in an hour; any worker or
webhook error. Note the `WebhookUrl` output.

## Point the bot at the webhook
`uv run scripts/set_webhook.py <WebhookUrl> --profile <profile>` sets the webhook for the bot whose token is in SSM
`/badminton-bot/bot_token`, with the secret from `/badminton-bot/webhook_secret`. While n8n is
live, keep a **test bot** token in SSM; for the production bot this command is the cutover
(rollback: run `setWebhook` back to the n8n URL). Polling (`python -m badminton_bot.bot`) stops
working for a bot that has a webhook.

## Verify
1. Invoke once: `aws lambda invoke --region eu-central-1 --function-name <Refresh fn> out.json`
   (name: `aws lambda list-functions --region eu-central-1 --query "Functions[?contains(FunctionName,'Refresh')].FunctionName"`).
2. In Neon: `SELECT date, count(*), sum(is_available::int) FROM club_schedules WHERE sport = 'badminton' GROUP BY date ORDER BY date;`
   → 8 days (today..+7), 128 badminton slots each.
3. Chat: message the bot privately (or mention it in a group) → an answer within ~30 s.
   Worker logs: `aws logs tail /aws/lambda/<Worker fn> --region eu-central-1 --follow`.
