"""Telegram update handling: /show and free-text LLM chat.

Lambda feeds webhook updates into `dp` (handlers.worker). Local run, long polling:
    uv run python -m badminton_bot.bot
Env: BOT_TOKEN (use a test bot: polling fails while another bot holds the webhook),
DATABASE_URL, OPENROUTER_API_KEY (optional).
"""

import asyncio
import logging
import os
import sys
from datetime import UTC, datetime

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import ErrorEvent, Message, User
from aiogram.utils.chat_action import ChatActionSender
from chatgpt_md_converter import telegram_format
from pydantic_ai.exceptions import FallbackExceptionGroup
from pydantic_ai.models import Model

from . import dates, history, llm, show
from .db import Db
from .i18n import LANGS, t

log = logging.getLogger(__name__)
router = Router()


def lang_of(user: User | None) -> str:
    code = ((user and user.language_code) or "en")[:2]
    return code if code in LANGS else "en"


class DbMiddleware(BaseMiddleware):
    """One Neon connection per update, and the sender's `users` row (upserted) for handlers."""

    async def __call__(self, handler, event, data):
        # ponytail: a connection per update; pool it if traffic grows past a group chat
        db = await Db.connect(data["database_url"])
        try:
            data["db"] = db
            if tg_user := data.get("event_from_user"):
                chat = data.get("event_chat")
                data["user"] = await db.upsert_user(
                    id=tg_user.id,
                    chat_id=chat.id if chat and chat.type == "private" else None,
                    user_name=tg_user.username,
                    full_name=tg_user.full_name,
                    lang=lang_of(tg_user),
                )
            return await handler(event, data)
        finally:
            await db.close()


class CommandLog(BaseMiddleware):
    """After a command handler ran: remember the command line (only with memory consent)."""

    async def __call__(self, handler, event, data):
        result = await handler(event, data)
        if (event.text or "").startswith("/") and (user := data.get("user")):
            try:
                await history.save_command(data["db"], user, event.chat.id, event.text)
            except Exception:
                log.exception("saving command history failed")
        return result


router.message.middleware(CommandLog())


@router.message(Command("show"))
async def show_command(message: Message, command: CommandObject, db: Db) -> None:
    text = await show.reply(db, command.args or "", lang_of(message.from_user), dates.today())
    await message.answer(text)


async def question(message: Message) -> str | None:
    """The text to answer: any private message; in groups only a mention or a reply to the bot."""
    text = message.text or ""
    if message.chat.type == "private":
        return text
    me = await message.bot.me()
    reply = message.reply_to_message
    mention = f"@{me.username}"
    if mention in text or (reply and reply.from_user and reply.from_user.id == me.id):
        return text.replace(mention, "").strip()
    return None


@router.message(F.text, ~F.text.startswith("/"))
async def chat(message: Message, llm_model: Model, db: Db, user: dict) -> None:
    if not (text := await question(message)):
        return
    now = datetime.now(UTC)
    try:
        ctx = await history.load(db, user, message.chat.id, now)
    except Exception:  # memory is a bonus: answer without it rather than not at all
        log.warning("loading history failed", exc_info=True)
        ctx = history.UserContext.empty()
    try:
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            deps = llm.ChatDeps(ctx=ctx, db=db, user_id=user["id"])
            reply = await llm.answer(text, llm_model, deps, now)
    except FallbackExceptionGroup:
        log.exception("all LLM providers failed")
        await message.answer(t("llm_unavailable", lang_of(message.from_user)))
        return
    # Models write Markdown whatever we ask; convert it to Telegram HTML (escapes "<" and "&").
    # ponytail: no splitting past Telegram's 4096 chars; max_tokens keeps replies under it
    try:
        await message.reply(telegram_format(reply))
    except TelegramBadRequest:  # HTML the converter got wrong: show the raw text instead
        await message.reply(reply, parse_mode=None)
    try:
        await history.save_turn(db, user, message.chat.id, text, reply)
    except Exception:
        log.exception("saving chat history failed")


@router.errors()
async def on_error(event: ErrorEvent) -> None:
    # Reply and swallow: a failed update is not retried, so side effects never repeat.
    log.exception("update failed", exc_info=event.exception)
    if message := event.update.message:
        await message.answer(t("generic_error", lang_of(message.from_user)))


dp = Dispatcher()
dp.update.outer_middleware(DbMiddleware())
dp.include_router(router)


def bot(token: str) -> Bot:
    return Bot(token, default=DefaultBotProperties(parse_mode="HTML"))


async def main() -> None:
    await dp.start_polling(
        bot(os.environ["BOT_TOKEN"]),
        database_url=os.environ["DATABASE_URL"],
        llm_model=llm.model(os.environ.get("OPENROUTER_API_KEY", "")),
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    # psycopg async can't run on Windows' default Proactor loop.
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(main(), loop_factory=factory)
