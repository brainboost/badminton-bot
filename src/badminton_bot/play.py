"""/play: sign up for a game someone booked through the bot. Private chats only.

A game is a session: one organizer's bookings at the same club, sport, date and start time (see
Db.sessions). Joining always asks first, with the same single-use ✅ button as /book.
"""

import html
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import clubs, dates, reservations, show
from .i18n import lang_of, t
from .state import State

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == "private")

LATE = timedelta(hours=24)  # the organizer cannot cancel a court inside this
MAX_CHOICES = 8  # buttons when several games match
NEAREST_GAMES = 3  # dates listed when nothing matches
_HM = re.compile(r"(\d{1,2}):(\d{2})")


def now() -> datetime:
    return datetime.now(dates.WARSAW)


@dataclass(frozen=True)
class PlayFilter:
    day: date | None
    start: time | None
    club_id: str
    sport: str
    court: str | None  # "2" matches "Badminton 2"
    organizer: str | None  # Telegram username, without the @


def parse_args(arg: str, at: datetime, default_club: str, default_sport: str) -> PlayFilter | None:
    """Words in any order: a date, `H:MM`, `#2` or a bare court number, `@organizer`, a club or
    sport name. A word that is none of those is taken as the organizer's username. None if the
    words name no day, time, court or organizer."""
    day = start = court = organizer = None
    club, sport = default_club, default_sport
    for word in arg.split():
        if word.startswith("@") and len(word) > 1:
            organizer = word[1:]
        elif m := _HM.fullmatch(word):
            try:
                start = time(int(m[1]), int(m[2]))
            except ValueError:
                return None
        elif word.lstrip("#").isdecimal() and len(word.lstrip("#")) <= 2:
            court = word.lstrip("#")
        elif word.lower() in show.SPORTS:
            sport = show.SPORTS[word.lower()]
        elif found := clubs.resolve_club(word):
            club = found
        elif days := dates.parse(word, at.date()):
            day = days[0]
            if day < at.date() and re.fullmatch(r"\d{1,2}[./-]\d{1,2}", word):
                day = day.replace(year=day.year + 1)  # "02.01" said in December
        else:
            organizer = word
    if not (day or start or court or organizer):
        return None
    return PlayFilter(day, start, club, sport, court, organizer)


def session_line(s: dict) -> str:
    return (
        f"<b>{s['date']:%a %d.%m}</b> {s['time_start']:%H:%M}–{s['time_end']:%H:%M} · "
        f"{html.escape(clubs.club_name(s['club_id']))} · {html.escape(', '.join(s['courts']))} · "
        f"{html.escape(s['organizer_name'] or '?')}"
    )


def _label(s: dict) -> str:
    """A button's text: no HTML allowed there."""
    return (
        f"{s['date']:%a %d.%m} {s['time_start']:%H:%M} · {s['organizer_name'] or '?'} · "
        f"{', '.join(c.removeprefix('Badminton ') for c in s['courts'])}"
    )


def started(s: dict) -> bool:
    return datetime.combine(s["date"], s["time_start"], dates.WARSAW) <= now()


async def present(
    message: Message, store: State, user, found: list[dict], command: str, lang: str
) -> None:
    """One game: ask to confirm. Several: buttons to pick from. None: say so."""
    if not found:
        await message.answer(t(f"{command}_none", lang))
        return
    if len(found) == 1:
        await confirm(message, store, user, found[0], command, lang)
        return
    rows = [
        [InlineKeyboardButton(text=_label(s), callback_data=f"{command}:{s['id']}")]
        for s in found[:MAX_CHOICES]
    ]
    await message.answer(
        t(f"{command}_pick", lang), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


async def confirm(message: Message, store: State, user, s: dict, command: str, lang: str) -> None:
    payload = {"reservation_id": s["id"], "name": user.full_name}
    text = t(f"confirm_{command}", lang, session=session_line(s), players=s["players"])
    await reservations.ask(message, store, user.id, command, payload, text, lang=lang)


@router.message(Command("play"))
async def play_cmd(
    message: Message, command: CommandObject, db, store: State, club_id: str, sport: str
) -> None:
    lang = lang_of(message.from_user)
    if not (f := parse_args(command.args or "", now(), club_id, sport)):
        await message.answer(t("play_usage", lang))
        return
    today = now().date()
    found = [
        s
        for s in await db.sessions(
            club_id=f.club_id,
            sport=f.sport,
            from_day=today,
            day=f.day,
            start=f.start,
            organizer=f.organizer,
            court=f.court,
        )
        if not started(s)
    ]
    if not found:
        upcoming = await db.sessions(club_id=f.club_id, sport=f.sport, from_day=today)
        days = sorted({s["date"] for s in upcoming if not started(s)})[:NEAREST_GAMES]
        text = t("play_none", lang)
        if days:
            text += "\n" + t("play_nearest", lang, dates=", ".join(f"{d:%a %d.%m}" for d in days))
        await message.answer(text)
        return
    await present(message, store, message.from_user, found, "play", lang)


@router.callback_query(F.data.regexp(r"^(play|noshow):\d+$"))
async def pick(callback: CallbackQuery, db, store: State) -> None:
    await callback.answer()
    command, reservation_id = callback.data.split(":")
    lang = lang_of(callback.from_user)
    s = await db.session_of(int(reservation_id))
    if not s or started(s):
        await callback.message.answer(t("play_gone", lang))
        return
    await confirm(callback.message, store, callback.from_user, s, command, lang)


async def tell_organizer(message: Message, s: dict, text: str) -> None:
    """Best effort: the organizer may never have started the bot."""
    try:
        await message.bot.send_message(chat_id=s["organizer_id"], text=text)
    except TelegramAPIError:
        log.warning("could not tell organizer %s", s["organizer_id"], exc_info=True)


async def _do_play(message: Message, db, user_id: int, payload: dict, lang: str, **_) -> None:
    s = await db.session_of(payload["reservation_id"])
    if not s or started(s):
        await message.answer(t("play_gone", lang))
        return
    if not await db.register_player(s["id"], user_id):
        await message.answer(t("play_already", lang))
        return
    players = s["players"] + 1
    await message.answer(t("play_ok", lang, session=session_line(s), players=players))
    if s["organizer_id"] != user_id:
        text = t(
            "play_notify",
            s.get("organizer_lang") or "en",
            name=html.escape(payload["name"]),
            session=session_line(s),
            players=players,
        )
        await tell_organizer(message, s, text)


def _matches(s: dict, f: PlayFilter) -> bool:
    return (
        (f.day is None or s["date"] == f.day)
        and (f.start is None or s["time_start"] == f.start)
        and (f.court is None or any(c.endswith(" " + f.court) for c in s["courts"]))
        and (f.organizer is None or (s["organizer_username"] or "").lower() == f.organizer.lower())
    )


@router.message(Command("noshow"))
async def noshow_cmd(
    message: Message, command: CommandObject, db, store: State, club_id: str, sport: str
) -> None:
    """Withdraw from a game. No arguments: your upcoming games to pick from."""
    lang = lang_of(message.from_user)
    f = parse_args(command.args or "", now(), club_id, sport)
    registered = await db.registrations_of(message.from_user.id, now().date())
    found = [s for s in registered if not started(s) and (f is None or _matches(s, f))]
    await present(message, store, message.from_user, found, "noshow", lang)


async def _do_noshow(message: Message, db, user_id: int, payload: dict, lang: str, **_) -> None:
    s = await db.session_of(payload["reservation_id"])
    if not s or started(s):
        await message.answer(t("play_gone", lang))
        return
    if not await db.withdraw_player(s["id"], user_id):
        await message.answer(t("noshow_none", lang))
        return
    players = max(s["players"] - 1, 0)
    text = t("noshow_ok", lang, session=session_line(s), players=players)
    if datetime.combine(s["date"], s["time_start"], dates.WARSAW) - now() < LATE:
        text += "\n" + t("noshow_late", lang)
    await message.answer(text)
    if s["organizer_id"] != user_id:
        notice = t(
            "noshow_notify",
            s.get("organizer_lang") or "en",
            name=html.escape(payload["name"]),
            session=session_line(s),
            players=players,
        )
        await tell_organizer(message, s, notice)


reservations.ACTIONS["play"] = _do_play
reservations.ACTIONS["noshow"] = _do_noshow
