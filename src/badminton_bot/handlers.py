"""Lambda entry points: webhook (Function URL), worker (async invoke), refresh and the weekly
poll jobs poll_post / poll_close (EventBridge)."""

import asyncio
import hmac
import json
import logging
import os
import urllib.request
from datetime import UTC, datetime

import boto3

from . import (
    cloudflare,
    config,
    dates,
    history,
    liquid,
    polls,
    schedule,
    telegram,
    twojtenis,
)
from .db import Db
from .poll_close import close_due
from .rag import evals
from .state import State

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
            reranker=liquid.reranker(cfg),
            rag_eval=cfg.rag_eval,
            rag_debug=cfg.rag_debug,
            admin_ids=cfg.admin_ids,
            poll_chat_id=cfg.poll_chat_id,
            club_id=cfg.default_club_id,
            sport=cfg.default_sport,
            # not `state`: aiogram uses that name for its FSM context
            store=State(boto3.resource("dynamodb").Table(cfg.table_name)),
        )
    finally:
        await telegram.session.close()
    log.info("update handled", extra={"update_id": update.get("update_id")})


def refresh(event, context):
    asyncio.run(_refresh())


def poll_post(event, context):
    """EventBridge: post this week's attendance poll. Input: {"poll": "<template id>"}."""
    asyncio.run(_poll_post(event["poll"]))


def poll_close(event, context):
    """EventBridge: stop the poll and tell the admins how many players it adds up to."""
    asyncio.run(_poll_close(event["poll"]))


def booking_polls_close(event, context):
    """EventBridge, every poll_close.TICK_MINUTES: close the per-booking polls that are due."""
    asyncio.run(_booking_polls_close())


def _dm_admins(token: str, admins: frozenset[int], text: str) -> int:
    """DM every admin; returns how many got it. A failed DM (admin never pressed /start, network
    error) is logged and skipped so the others still count; the caller decides if zero is fatal."""
    if not admins:
        log.error("no admins to notify", extra={"text": text})
    delivered = 0
    for admin in sorted(admins):
        try:
            telegram.call(token, "sendMessage", {"chat_id": admin, "text": text})
            delivered += 1
        except (telegram.TelegramError, OSError) as e:
            log.error("admin DM failed", extra={"admin": admin, "error": str(e)})
    return delivered


def _already_closed(e: Exception) -> bool:
    """Telegram's description is prose, not a contract: accept the known wordings."""
    s = str(e).lower()
    return "already been closed" in s or "already closed" in s


async def _poll_post(poll_id: str) -> None:
    t = polls.TEMPLATES[poll_id]
    cfg = config.load()
    if not cfg.poll_chat_id:
        raise ValueError("poll_chat_id is missing or not an integer in SSM")
    db = await Db.connect(cfg.database_url)
    try:
        slot = polls.slot_date(t, datetime.now(UTC))
        if await db.weekly_poll_exists(t.id, slot):
            log.info("poll already posted", extra={"poll": t.id, "slot": str(slot)})
            return
        sent = telegram.call(cfg.bot_token, "sendPoll", polls.build_poll(t, slot, cfg.poll_chat_id))
        message_id = sent["message_id"]
        # Record first: pinning and DMs are best effort, and a poll in the group with no row
        # would be posted a second time by the next run.
        await db.add_weekly_poll(t.id, slot, cfg.poll_chat_id, message_id)
        log.info("poll posted", extra={"poll": t.id, "slot": str(slot), "message_id": message_id})
        if t.pin:
            try:
                telegram.call(
                    cfg.bot_token,
                    "pinChatMessage",
                    {
                        "chat_id": cfg.poll_chat_id,
                        "message_id": message_id,
                        "disable_notification": False,
                    },
                )
            except (telegram.TelegramError, OSError) as e:  # network errors are OSError
                log.warning("pin failed", extra={"error": str(e)})
                _dm_admins(
                    cfg.bot_token,
                    cfg.admin_ids if t.admin_ids is None else t.admin_ids,
                    f"Could not pin the poll for {slot:%d.%m} ({e}).",
                )
    finally:
        await db.close()


async def _poll_close(poll_id: str) -> None:
    t = polls.TEMPLATES[poll_id]
    cfg = config.load()
    admins = cfg.admin_ids if t.admin_ids is None else t.admin_ids
    db = await Db.connect(cfg.database_url)
    try:
        slot = polls.slot_date(t, datetime.now(UTC))  # this week's game, not "any open row"
        row = await db.weekly_poll(t.id, slot)
        if row is None:
            # The Sunday post never got recorded: say so now, there is still time to react.
            _dm_admins(
                cfg.bot_token,
                admins,
                f"No poll was recorded for {slot:%d.%m}: it was probably never posted. "
                "Check the group.",
            )
            raise RuntimeError(f"no poll recorded for {t.id} {slot}")
        if row["closed_at"] is not None:
            log.info("poll already closed", extra={"poll": t.id, "slot": str(slot)})
            return  # a duplicate fire
        problem = None  # raised after the admins were told
        try:
            result = telegram.call(
                cfg.bot_token,
                "stopPoll",
                {"chat_id": row["chat_id"], "message_id": row["message_id"]},
            )
        except (telegram.TelegramError, OSError) as e:
            if not _already_closed(e):
                # Row stays open, so a manual rerun can still succeed if the cause was transient.
                _dm_admins(
                    cfg.bot_token,
                    admins,
                    f"Could not tally the {slot:%d.%m} poll ({e}). "
                    "Count the votes in the group by hand before the deadline.",
                )
                raise
            # Someone stopped it by hand: Telegram no longer hands out the counts.
            players, text = None, f"The poll for {slot:%d.%m} was already closed: no tally."
        else:
            counts = [o["voter_count"] for o in result["options"]]
            if not any(counts) and result.get("total_voter_count", 0):
                # Telegram: voter_count "may be 0 if unknown". Never read that as an empty poll.
                players = None
                problem = f"Telegram gave no per-option counts for the {slot:%d.%m} poll"
                text = f"{problem}. Count the votes in the group by hand before the deadline."
            else:
                players = polls.players(t, counts)
                text = polls.admin_text(t, slot, players)
        await db.close_weekly_poll(row["id"], players)  # the poll is stopped: keep the count first
        delivered = _dm_admins(cfg.bot_token, admins, text)
        log.info("poll closed", extra={"poll": t.id, "slot": str(slot), "players": players})
        if problem:
            raise RuntimeError(problem)
        if not delivered:
            raise RuntimeError(f"no admin could be notified: {text}")
    finally:
        await db.close()


async def _refresh() -> None:
    cfg = config.load()
    db = await Db.connect(cfg.database_url)
    try:
        rows = await schedule.refresh(
            db, twojtenis.schedule_fetcher(cfg.default_club_id), dates.today()
        )
        log.info("schedule refreshed", extra={"rows": rows})
        now = datetime.now(UTC)
        await db.delete_old_activity(now - history.RETENTION)
        await db.delete_old_rag_evals(now - evals.RETENTION)
    finally:
        await db.close()


async def _booking_polls_close() -> None:
    cfg = config.load()
    db = await Db.connect(cfg.database_url)
    try:
        closed = await close_due(db, cfg.bot_token, datetime.now(UTC))
        log.info("booking polls closed", extra={"closed": closed})
    finally:
        await db.close()
