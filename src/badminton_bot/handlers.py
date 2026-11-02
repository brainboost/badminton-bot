"""Lambda entry points: webhook (Function URL), worker (async invoke), refresh (EventBridge)."""

import asyncio
import hmac
import json
import logging
import os
import urllib.request
from datetime import UTC, datetime

import boto3

from . import cloudflare, config, dates, history, schedule, twojtenis
from .db import Db
from .rag import evals

log = logging.getLogger(__name__)
_mode_logged = False


def webhook(event, context):
    """Check Telegram's secret, hand the update to the worker, ack at once."""
    secret = (event.get("headers") or {}).get("x-telegram-bot-api-secret-token", "")
    if not hmac.compare_digest(secret, config.load().webhook_secret):
        return {"statusCode": 401}
    # Async invoke: AWS queues it for us; Telegram gets its 200 before the LLM even starts.
    boto3.client("lambda").invoke(
        FunctionName=os.environ["WORKER_FUNCTION"],
        InvocationType="Event",
        Payload=event["body"].encode(),
    )
    acknowledge(config.load().bot_token, json.loads(event["body"]))
    return {"statusCode": 200}


ACK_EMOJI = "👀"


def _will_answer(msg: dict, bot_id: int) -> bool:
    """Text the worker will answer: private non-command text, or a reply to the bot.
    ponytail: group @mentions get no ack (the username needs a getMe call)."""
    text = msg.get("text") or ""
    if not text or text.startswith("/"):
        return False
    reply_to = ((msg.get("reply_to_message") or {}).get("from") or {}).get("id")
    return msg.get("chat", {}).get("type") == "private" or reply_to == bot_id


def acknowledge(token: str, update: dict) -> None:
    """React 👀 and show "typing" at once: the worker's cold start takes ~7 s before its own
    typing begins. Best effort: a failure must not cost Telegram its 200 (it would resend)."""
    msg = update.get("message") or {}
    if not _will_answer(msg, int(token.split(":")[0])):
        return
    chat = msg["chat"]["id"]
    calls = [
        (
            "setMessageReaction",
            {
                "chat_id": chat,
                "message_id": msg["message_id"],
                "reaction": [{"type": "emoji", "emoji": ACK_EMOJI}],
            },
        ),
        ("sendChatAction", {"chat_id": chat, "action": "typing"}),
    ]
    for method, body in calls:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=2).close()
        except Exception:
            log.warning("telegram %s failed", method, exc_info=True)


def worker(event, context):
    asyncio.run(_work(event))


async def _work(update: dict) -> None:
    # Imported here: aiogram + Pydantic AI take ~7 s to import, the webhook must not pay that.
    from . import bot, llm

    global _mode_logged
    cfg = config.load()
    if not _mode_logged:  # once per cold start
        _mode_logged = True
        log.info("rag_eval mode", extra={"rag_eval": cfg.rag_eval})
    # A new Bot per invocation: its HTTP session belongs to this invocation's event loop.
    telegram = bot.bot(cfg.bot_token)
    try:
        await bot.dp.feed_raw_update(
            telegram,
            update,
            database_url=cfg.database_url,
            llm_model=llm.model(cfg.openrouter_api_key),
            workers=cloudflare.workers(cfg),
            rag_eval=cfg.rag_eval,
            rag_debug=cfg.rag_debug,
            admin_ids=cfg.admin_ids,
        )
    finally:
        await telegram.session.close()
    log.info("update handled", extra={"update_id": update.get("update_id")})


def refresh(event, context):
    asyncio.run(_refresh())


async def _refresh() -> None:
    db = await Db.connect(config.load().database_url)
    try:
        rows = await schedule.refresh(db, twojtenis.schedule_fetcher(), dates.today())
        log.info("schedule refreshed", extra={"rows": rows})
        now = datetime.now(UTC)
        await db.delete_old_activity(now - history.RETENTION)
        await db.delete_old_rag_evals(now - evals.RETENTION)
    finally:
        await db.close()
