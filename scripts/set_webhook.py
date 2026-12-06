"""Point the bot in SSM at a webhook URL:
    uv run scripts/set_webhook.py <WebhookUrl output> [--profile <aws profile>]

Manual on purpose: setWebhook moves the bot's traffic. For the production token that is the
cutover from n8n, so it never runs as part of a deploy. Without --profile, boto3 uses
AWS_PROFILE or the default credentials.
"""

import argparse
import asyncio

import boto3
from aiogram import Bot

SSM_PREFIX = "/badminton-bot"


async def main(url: str, profile: str | None) -> None:
    ssm = boto3.Session(profile_name=profile).client("ssm", region_name="eu-central-1")
    resp = ssm.get_parameters(
        Names=[f"{SSM_PREFIX}/bot_token", f"{SSM_PREFIX}/webhook_secret"], WithDecryption=True
    )
    values = {p["Name"].rsplit("/", 1)[1]: p["Value"] for p in resp["Parameters"]}
    bot = Bot(values["bot_token"])
    try:
        before = (await bot.get_webhook_info()).url
        await bot.set_webhook(
            url,
            secret_token=values["webhook_secret"],
            allowed_updates=["message", "callback_query", "poll_answer"],
        )
        me = await bot.me()
        print(f"@{me.username}: webhook {before or '(none)'} -> {url}")
    finally:
        await bot.session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("--profile")
    args = parser.parse_args()
    asyncio.run(main(args.url, args.profile))
