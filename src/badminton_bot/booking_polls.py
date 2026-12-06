"""The group poll offered after /book: voters become registered players when it closes.

The poll closes a margin before TwojTenis stops allowing cancellations, so the organizer can still
act on the headcount. Spec: docs/superpowers/specs/2026-12-06-play-noshow-polls-design.md
"""

import html
import logging
from datetime import datetime, timedelta

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, PollAnswer

from . import clubs, dates, reservations
from .i18n import t
from .state import State

log = logging.getLogger(__name__)
router = Router()

TICK_MINUTES = 20  # how often the close job runs (infra reads this)
# Longer than a tick, so a late tick still closes before the deadline.
CLOSE_MARGIN = timedelta(minutes=TICK_MINUTES + 10)
CANCEL_NOTICE = timedelta(hours=24)  # TwojTenis's cancel_until


def now() -> datetime:
    return datetime.now(dates.WARSAW)


def start_of(booking: dict) -> datetime:
    day, clock = booking["date"][:10], booking["start_time"][:5]
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=dates.WARSAW)


def cancel_deadline(booking: dict, start: datetime) -> datetime:
    """When TwojTenis stops allowing a cancel: its `cancel_until` (naive means Warsaw time), else
    24 h before the start."""
    if not (raw := booking.get("cancel_until")):
        return start - CANCEL_NOTICE
    when = datetime.fromisoformat(raw)
    return when.astimezone(dates.WARSAW) if when.tzinfo else when.replace(tzinfo=dates.WARSAW)


def close_at(deadline: datetime) -> datetime:
    return deadline - CLOSE_MARGIN


async def offer(
    message: Message,
    store: State,
    user_id: int,
    made: list[dict],
    club_id: str,
    sport: str,
    chat_id: int,
    lang: str,
) -> None:
    """Ask the organizer whether to post a poll. Silent when there is no group configured or the
    game is too close for the poll to close before the cancel deadline."""
    if not chat_id or not made:
        return
    deadline = min(cancel_deadline(b, start_of(b)) for b in made)
    closes = close_at(deadline)
    if closes <= now():
        return
    payload = {
        "booking_ids": [b["id"] for b in made],
        "club_id": club_id,
        "sport": sport,
        "chat_id": chat_id,
        "close_at": closes.isoformat(),
    }
    await reservations.ask(
        message,
        store,
        user_id,
        "poll",
        payload,
        t("poll_offer", lang, closes=f"{closes:%a %d.%m %H:%M}"),
        lang=lang,
        buttons=(t("btn_poll_yes", lang), t("btn_poll_no", lang)),
    )


def _question(s: dict, lang: str) -> str:
    return t(
        "poll_question",
        lang,
        club=clubs.club_name(s["club_id"]),
        when=f"{s['date']:%a %d.%m} {s['time_start']:%H:%M}–{s['time_end']:%H:%M}",
        courts=", ".join(s["courts"]),
        organizer=s["organizer_name"] or "?",
    )[:300]  # Telegram's limit


async def _do_poll(message: Message, db, user_id: int, payload: dict, lang: str, **_) -> None:
    s = await db.session_of_booking(payload["booking_ids"][0])
    if not s:  # the booking was not mirrored (saving it failed) or was cancelled meanwhile
        await message.answer(t("poll_failed", lang))
        return
    if await db.booking_poll_for_reservation(s["id"]):
        await message.answer(t("poll_already", lang))
        return
    closes = datetime.fromisoformat(payload["close_at"])
    try:
        sent = await message.bot.send_poll(
            chat_id=payload["chat_id"],
            question=_question(s, lang),
            options=[t("poll_yes", lang), t("poll_yes_plus", lang), t("poll_no", lang)],
            is_anonymous=False,
            allows_multiple_answers=False,
            allows_revoting=True,
            description=t("poll_description", lang, closes=f"{closes:%a %d.%m %H:%M}"),
        )
    except TelegramAPIError:
        log.warning("sending the booking poll failed", exc_info=True)
        await message.answer(t("poll_failed", lang))
        return
    if not await db.add_booking_poll(
        telegram_poll_id=sent.poll.id,
        reservation_id=s["id"],
        organizer_id=user_id,
        chat_id=payload["chat_id"],
        message_id=sent.message_id,
        club_id=payload["club_id"],
        sport=payload["sport"],
        close_at=closes,
    ):
        log.error("booking poll %s was posted twice", s["id"])
    await message.answer(t("poll_posted", lang, closes=html.escape(f"{closes:%a %d.%m %H:%M}")))


@router.poll_answer()
async def on_vote(answer: PollAnswer, db) -> None:
    """Keep each voter's current choice; turned into registrations when the poll closes. Polls the
    bot did not post for a booking (the weekly poll) and closed polls are not ours to track."""
    poll = await db.booking_poll_by_telegram_id(answer.poll_id)
    if not poll or poll["closed_at"] or not answer.user:
        return
    await db.upsert_poll_vote(
        poll["id"], answer.user.id, answer.user.full_name, list(answer.option_ids)
    )


reservations.ACTIONS["poll"] = _do_poll
