"""Telegram bot, long polling, /show only. Run: uv run python -m badminton_bot.bot

Env: BOT_TOKEN (use a test bot: polling fails while another bot holds the webhook), DATABASE_URL.
"""

import asyncio
import logging
import os
import sys

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, User

from . import dates, show
from .db import Db
from .i18n import LANGS

router = Router()


def lang_of(user: User | None) -> str:
    code = ((user and user.language_code) or "en")[:2]
    return code if code in LANGS else "en"


@router.message(Command("show"))
async def show_command(message: Message, command: CommandObject) -> None:
    # ponytail: one Neon connection per command; pool it if traffic grows past a group chat
    db = await Db.connect(os.environ["DATABASE_URL"])
    try:
        text = await show.reply(db, command.args or "", lang_of(message.from_user), dates.today())
    finally:
        await db.close()
    await message.answer(text)


async def main() -> None:
    bot = Bot(os.environ["BOT_TOKEN"], default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    # psycopg async can't run on Windows' default Proactor loop.
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(main(), loop_factory=factory)
