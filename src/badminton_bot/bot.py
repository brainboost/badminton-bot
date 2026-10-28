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

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import ErrorEvent, Message, User
from aiogram.utils.chat_action import ChatActionSender
from chatgpt_md_converter import telegram_format
from pydantic_ai.exceptions import FallbackExceptionGroup
from pydantic_ai.models import Model

from . import dates, llm, show
from .db import Db
from .i18n import LANGS, t

log = logging.getLogger(__name__)
router = Router()


def lang_of(user: User | None) -> str:
    code = ((user and user.language_code) or "en")[:2]
    return code if code in LANGS else "en"


@router.message(Command("show"))
async def show_command(message: Message, command: CommandObject, database_url: str) -> None:
    # ponytail: one Neon connection per command; pool it if traffic grows past a group chat
    db = await Db.connect(database_url)
    try:
        text = await show.reply(db, command.args or "", lang_of(message.from_user), dates.today())
    finally:
        await db.close()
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
async def chat(message: Message, llm_model: Model) -> None:
    if not (text := await question(message)):
        return
    try:
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            reply = await llm.answer(text, llm_model)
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


@router.errors()
async def on_error(event: ErrorEvent) -> None:
    # Reply and swallow: a failed update is not retried, so side effects never repeat.
    log.exception("update failed", exc_info=event.exception)
    if message := event.update.message:
        await message.answer(t("generic_error", lang_of(message.from_user)))


dp = Dispatcher()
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
