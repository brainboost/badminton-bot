"""Telegram update handling: /show and free-text LLM chat.

Lambda feeds webhook updates into `dp` (handlers.worker). Local run, long polling:
    uv run python -m badminton_bot.bot
Env: BOT_TOKEN (use a test bot: polling fails while another bot holds the webhook),
DATABASE_URL, OPENROUTER_API_KEY (optional), TABLE_NAME (DynamoDB table; needed for bookings).
"""

import asyncio
import html
import logging
import os
import re
import sys
import time
from datetime import UTC, datetime

import boto3
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.chat_action import ChatActionSender
from chatgpt_md_converter import telegram_format
from pydantic_ai.exceptions import FallbackExceptionGroup
from pydantic_ai.models import Model

from . import (
    booking_polls,
    cloudflare,
    clubs,
    config,
    dates,
    history,
    liquid,
    llm,
    play,
    reservations,
    show,
)
from .db import Db
from .i18n import lang_of, t
from .rag import evals
from .state import State

log = logging.getLogger(__name__)
router = Router()


def to_html(text: str) -> str:
    """Model Markdown to Telegram HTML. Telegram has no tables, and `***x***` makes the converter
    nest tags wrongly (`<b><i></b></i>`, which Telegram rejects), so fix both first."""
    text = re.sub(r"\*{3}(.+?)\*{3}", r"**\1**", text)
    out, header = [], None
    for line in text.split("\n"):
        s = line.strip()
        if not (s.startswith("|") and s.endswith("|")):
            out.append(line)
            header = None
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells):  # the |---|---| separator
            continue
        if header is None:
            header = cells
        else:
            out.append("• " + " · ".join(c for c in cells if c))
    return telegram_format("\n".join(out))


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
reservations.router.message.middleware(CommandLog())


def _keyboard(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t, callback_data=d) for t, d in r] for r in rows
        ]
    )


def _no_memory(user: dict | None) -> bool:
    return not (user and user.get("memory_consent") is True)


async def ask_consent(message: Message, lang: str) -> None:
    await message.answer(
        t("consent_ask", lang),
        reply_markup=_keyboard(
            [(t("consent_yes", lang), "consent:yes"), (t("consent_no", lang), "consent:no")]
        ),
    )


@router.message(CommandStart())
async def start(message: Message, db: Db, user: dict) -> None:
    lang = lang_of(message.from_user)
    await message.answer(t("start", lang, name=html.escape(message.from_user.first_name)))
    if user["memory_consent"] is None and message.chat.type == "private":
        await ask_consent(message, lang)


@router.message(Command("help"))
async def help_command(message: Message) -> None:
    await message.answer(t("help", lang_of(message.from_user)))


@router.message(Command("memory"))
async def memory(message: Message, db: Db, user: dict) -> None:
    lang = lang_of(message.from_user)
    if _no_memory(user):
        await message.answer(t("memory_off", lang))
        if message.chat.type == "private":
            await ask_consent(message, lang)
        return
    bookings = history.bookings_line(await db.booking_summary(user["id"]))
    await message.answer(
        t(
            "memory_show",
            lang,
            name=html.escape(user["preferred_name"] or "—"),
            level=user["level"] or "—",
            bookings=bookings or "—",
            count=await db.activity_count(user["id"]),
        )
    )


@router.message(Command("forgetme"))
async def forgetme(message: Message, db: Db, user: dict, store: State | None = None) -> None:
    if store:  # None only in local polling without TABLE_NAME
        store.delete_token(user["id"])
        store.delete_login(user["id"])
    await db.delete_player_data(user["id"])  # votes, sign-ups, polls they organized
    await db.delete_reservations(user["id"])  # bookings at TwojTenis stay
    await history.forget(db, user["id"])
    user["memory_consent"] = False  # so CommandLog doesn't store /forgetme itself
    await message.answer(t("forgot", lang_of(message.from_user)))


@router.callback_query(F.data.in_({"consent:yes", "consent:no"}))
async def consent(callback: CallbackQuery, db: Db, user: dict) -> None:
    await callback.answer()
    lang = lang_of(callback.from_user)
    if callback.data == "consent:no":
        await history.forget(db, user["id"])  # a later "No" also erases what was stored
        await callback.message.answer(t("consent_off", lang))
        return
    if user["memory_consent"] is True:  # stale "Yes": don't restart onboarding
        return
    await db.update_user(user["id"], memory_consent=True, onboarding="name")
    first = callback.from_user.first_name[: history.NAME_MAX]
    await callback.message.answer(
        t("ask_name", lang),
        reply_markup=_keyboard([(t("name_keep", lang, name=first), "name:keep")]),
    )


async def _save_name(message: Message, db: Db, user: dict, name: str, lang: str) -> None:
    name = name.strip()[: history.NAME_MAX]
    await db.update_user(user["id"], preferred_name=name, onboarding=None)
    await message.answer(
        t("ask_level", lang, name=html.escape(name)),
        reply_markup=_keyboard([(str(n), f"level:{n}") for n in range(1, 6)]),
    )


@router.callback_query(F.data == "name:keep")
async def name_keep(callback: CallbackQuery, db: Db, user: dict) -> None:
    await callback.answer()
    lang = lang_of(callback.from_user)
    if _no_memory(user):
        await callback.message.answer(t("memory_off", lang))
        return
    if user.get("onboarding") != "name":  # stale button: keep the name they chose later
        return
    await _save_name(callback.message, db, user, callback.from_user.first_name, lang)


def waiting_for_name(message: Message, user: dict | None) -> bool:
    """The next private non-command text after 'How should I call you?' is the name."""
    return (
        message.chat.type == "private"
        and not (message.text or "").startswith("/")
        and bool(user)
        and user.get("memory_consent") is True
        and user.get("onboarding") == "name"
    )


@router.message(F.text, waiting_for_name)
async def typed_name(message: Message, db: Db, user: dict) -> None:
    await _save_name(message, db, user, message.text, lang_of(message.from_user))


@router.callback_query(F.data.regexp(r"^level:[1-5]$"))
async def level(callback: CallbackQuery, db: Db, user: dict) -> None:
    await callback.answer()
    lang = lang_of(callback.from_user)
    if _no_memory(user):  # a stale button, e.g. after /forgetme
        await callback.message.answer(t("memory_off", lang))
        return
    value = int(callback.data.split(":")[1])
    row = await db.update_user(user["id"], level=value)
    name = row["preferred_name"] or callback.from_user.first_name
    await callback.message.answer(t("level_saved", lang, name=html.escape(name), level=value))


@router.message(Command("show"))
async def show_command(
    message: Message, command: CommandObject, db: Db, club_id: str, sport: str
) -> None:
    text = await show.reply(
        db, command.args or "", lang_of(message.from_user), dates.today(), club_id, sport
    )
    await message.answer(text)


RAG_USAGE = "/rag list: ingested documents"


PAGE_LIMIT = 3500  # Telegram caps a message at 4096 chars; leave room for the footer


def documents_pages(docs: list[dict]) -> list[str]:
    """One message per PAGE_LIMIT chars, split between documents."""
    if not docs:
        return ["No documents ingested."]
    entries = [
        f"📄 <b>{html.escape(d['title'])}</b> · {d['chunks']} chunks · {d['kind']} · "
        f"{d['language'] or '?'} · {d['created']:%Y-%m-%d}\n<code>{html.escape(d['name'])}</code>"
        for d in docs
    ]
    pages = [""]
    for e in entries:
        if pages[-1] and len(pages[-1]) + len(e) + 2 > PAGE_LIMIT:
            pages.append("")
        pages[-1] += ("\n\n" if pages[-1] else "") + e
    if len(pages) > 1:
        pages = [
            f"{p}\n\n<i>{i}/{len(pages)} · {len(docs)} documents</i>"
            for i, p in enumerate(pages, 1)
        ]
    return pages


@router.message(Command("rag"))
async def rag_command(
    message: Message, command: CommandObject, db: Db, admin_ids: frozenset[int] = frozenset()
) -> None:
    """Admins only (SSM admin_ids); anyone else gets silence, like an unknown command."""
    if not (message.from_user and message.from_user.id in admin_ids):
        return
    if (command.args or "").split()[:1] == ["list"]:
        for page in documents_pages(await db.documents()):
            await message.answer(page)
    else:
        await message.answer(RAG_USAGE)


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
async def chat(
    message: Message,
    llm_model: Model,
    db: Db,
    user: dict,
    workers: cloudflare.Workers | None = None,
    reranker: liquid.Liquid | None = None,
    rag_eval: str = "off",
    rag_debug: bool = False,
) -> None:
    if not (text := await question(message)):
        return
    now = datetime.now(UTC)
    started = time.monotonic()
    try:
        ctx = await history.load(db, user, message.chat.id, now)
    except Exception:  # memory is a bonus: answer without it rather than not at all
        log.warning("loading history failed", exc_info=True)
        ctx = history.UserContext.empty()
    try:
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            deps = llm.ChatDeps(
                ctx=ctx, db=db, user_id=user["id"], workers=workers, reranker=reranker
            )
            asked = time.monotonic()
            result = await llm.answer(
                text, llm_model, deps, now, rag_eval=rag_eval, started=started
            )
            answer_s = time.monotonic() - asked  # eval latency: answer + judge, not Telegram
    except FallbackExceptionGroup:
        log.exception("all LLM providers failed")
        await message.answer(t("llm_unavailable", lang_of(message.from_user)))
        return
    reply = result.text
    scores, judge_s = result.scores, 0.0
    if rag_debug and result.hits and scores is None:  # the tagline needs scores before replying
        judged = time.monotonic()
        try:
            scores = await evals.judge(workers, text, result.hits, result.topic, reply)
        except Exception:
            log.exception("judging for the debug tagline failed")
        judge_s = time.monotonic() - judged
    shown = reply
    if result.low_confidence:
        shown += "\n\n" + t("rag_low_confidence", lang_of(message.from_user))
    if rag_debug:
        shown += "\n\n" + evals.tagline(
            scores,
            result.hits,
            retried=result.retried,
            model=result.model_name,
            seconds=answer_s + judge_s,
        )
    # Models write Markdown whatever we ask; convert it to Telegram HTML (escapes "<" and "&").
    # ponytail: no splitting past Telegram's 4096 chars; max_tokens keeps replies under it
    try:
        await message.reply(to_html(shown))
    except TelegramBadRequest:  # HTML the converter got wrong: show the raw text instead
        await message.reply(shown, parse_mode=None)
    try:
        await history.save_turn(db, user, message.chat.id, text, reply)
    except Exception:
        log.exception("saving chat history failed")
    if (
        message.chat.type == "private"
        and user["memory_consent"] is None
        and user.get("onboarding") is None
    ):
        await db.update_user(user["id"], onboarding="consent")  # ask once, not every message
        await ask_consent(message, lang_of(message.from_user))
    if result.hits and rag_eval != "off":
        try:
            if scores is None:
                judged = time.monotonic()
                scores = await evals.judge(workers, text, result.hits, result.topic, reply)
                judge_s = time.monotonic() - judged
            await evals.record(
                db,
                scores,
                chunk_ids=[h.chunk_id for h in result.hits],
                retried=result.retried,
                answer_model=result.model_name,
                latency_ms=round((answer_s + judge_s) * 1000),
            )
        except Exception:
            log.exception("recording rag eval failed")


@router.errors()
async def on_error(event: ErrorEvent) -> None:
    # Reply and swallow: a failed update is not retried, so side effects never repeat.
    log.exception("update failed", exc_info=event.exception)
    if message := event.update.message:
        await message.answer(t("generic_error", lang_of(message.from_user)))


dp = Dispatcher()
dp.update.outer_middleware(DbMiddleware())
dp.include_router(reservations.router)  # first: a pasted login URL must not reach chat
dp.include_router(play.router)
dp.include_router(booking_polls.router)
dp.include_router(router)


def bot(token: str) -> Bot:
    return Bot(token, default=DefaultBotProperties(parse_mode="HTML"))


async def main() -> None:
    account, token = os.environ.get("CLOUDFLARE_ACCOUNT_ID"), os.environ.get("CLOUDFLARE_API_TOKEN")
    liquid_key = os.environ.get("LIQUID_API_KEY")
    rag_eval = os.environ.get("RAG_EVAL", "log")
    rag_debug = os.environ.get("RAG_DEBUG", "off") == "on"
    admin_ids = config.parse_ids(os.environ.get("ADMIN_IDS", ""))
    table = os.environ.get("TABLE_NAME")
    await dp.start_polling(
        bot(os.environ["BOT_TOKEN"]),
        database_url=os.environ["DATABASE_URL"],
        llm_model=llm.model(os.environ.get("OPENROUTER_API_KEY", "")),
        workers=cloudflare.Workers(account, token) if account and token else None,
        reranker=liquid.Liquid(liquid_key) if liquid_key else None,
        rag_eval=rag_eval if rag_eval in ("off", "log", "feedback") else "log",
        rag_debug=rag_debug,
        admin_ids=admin_ids,
        poll_chat_id=config.int_or_zero(os.environ.get("POLL_CHAT_ID", "")),
        club_id=os.environ.get("DEFAULT_CLUB_ID", clubs.DEFAULT_CLUB_ID),
        sport=os.environ.get("DEFAULT_SPORT", clubs.DEFAULT_SPORT),
        store=State(boto3.resource("dynamodb").Table(table)) if table else None,
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    # psycopg async can't run on Windows' default Proactor loop.
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(main(), loop_factory=factory)
