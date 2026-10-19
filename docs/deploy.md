# Deploy

Stage 1 deploys only the schedule refresh job (Lambda + EventBridge schedule, every 30 min
07:00–22:30 Europe/Warsaw) writing into Neon. The Telegram bot comes later.

## One-time setup
1. **AWS:** working credentials (`aws sts get-caller-identity`), then
   `npx aws-cdk@2 bootstrap aws://<account>/eu-central-1 -c alarm_email=<email>`.
2. **Neon:** create project `badminton-bot` in AWS eu-central-1. Apply the schema with the **direct**
   (non-pooled) URL: `uv run scripts/db_init.py "<direct url>"`. Optionally create a branch `test`
   for `TEST_DATABASE_URL`.
3. **Secrets** (pooled URL for the Lambda). `config.load()` requires all three; until the bot ships,
   `bot_token` and `webhook_secret` may hold any value:
   ```sh
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/database_url --value "<pooled url>"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/bot_token --value "<token from BotFather>"
   aws ssm put-parameter --region eu-central-1 --type SecureString --name /badminton-bot/webhook_secret --value "$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
   ```

## Deploy
`uv run scripts/build_lambda.py && npx aws-cdk@2 deploy -c alarm_email=<email>`.
Confirm the SNS subscription email once (alarm: 3+ failed refreshes in an hour).

## Verify
1. Invoke once: `aws lambda invoke --region eu-central-1 --function-name <Refresh fn> out.json`
   (name: `aws lambda list-functions --region eu-central-1 --query "Functions[?contains(FunctionName,'Refresh')].FunctionName"`).
2. In Neon: `SELECT date, count(*), sum(is_available::int) FROM club_schedules WHERE sport = 'badminton' GROUP BY date ORDER BY date;`
   → 8 days (today..+7), 128 badminton slots each. Free counts should match n8n's `club_schedules`.
3. Keep the n8n workflow "Reservation status update" active: it fills n8n's own Postgres, which the
   live n8n bot's `/show` reads. Deactivate it only at webhook cutover (stage 2). Polling twice per
   20 min is harmless.
