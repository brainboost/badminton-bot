"""Closing the per-booking polls, and the timing rules they share with the offer.

The scheduled job (handlers.booking_polls_close) runs this every TICK_MINUTES. It must not import
aiogram (~7 s), so Telegram goes through the urllib client in telegram.py.
Spec: docs/superpowers/specs/2026-12-06-play-noshow-polls-design.md
"""

import html
import logging
from dataclasses import replace
from datetime import datetime, timedelta

import psycopg

from . import clubs, dates, polls, telegram
from .i18n import t

log = logging.getLogger(__name__)

TICK_MINUTES = 20  # how often the close job runs (infra reads this)
# Longer than a tick, so a late tick still closes before the deadline.
CLOSE_MARGIN = timedelta(minutes=TICK_MINUTES + 10)
CANCEL_NOTICE = timedelta(hours=24)  # TwojTenis's cancel_until
GIVE_UP_AFTER = timedelta(hours=24)  # stop retrying a DM that never goes through
_YES, _YES_PLUS = 0, 1  # indexes into the poll's options (see booking_polls.py)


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


def tally(votes: list[dict], registered: int) -> int:
    """Headcount: everyone signed up for the game, plus a guest for each "Yes +1"."""
    return registered + sum(_YES_PLUS in v["option_ids"] for v in votes)


def verdict(courts: int, players: int) -> str:
    """cancel | fits | ok | borderline | book, by the weekly poll's thresholds."""
    weekly = polls.TEMPLATES["sat-badminton"]
    too_few = (courts - 1) * weekly.players_per_court + 1  # one court less would do
    return polls.verdict(replace(weekly, courts_booked=courts, min_players=too_few), players)


def _game(s: dict) -> str:
    return (
        f"<b>{s['date']:%a %d.%m}</b> {s['time_start']:%H:%M}–{s['time_end']:%H:%M} · "
        f"{html.escape(clubs.club_name(s['club_id']))} · {html.escape(', '.join(s['courts']))}"
    )


async def _register_voters(db, session: dict, votes: list[dict]) -> list[str]:
    """Sign every yes-voter up; returns the names of those who could not be."""
    skipped = []
    for v in votes:
        if _YES not in v["option_ids"] and _YES_PLUS not in v["option_ids"]:
            continue
        try:
            await db.register_player(session["id"], v["voter_id"])
        except psycopg.errors.ForeignKeyViolation:  # not in `users`
            skipped.append(v["voter_name"])
    return skipped


async def _close(db, token: str, poll: dict, at: datetime) -> None:
    voters = 0  # Telegram's own count; 0 also means unknown
    try:
        stopped = telegram.call(
            token, "stopPoll", {"chat_id": poll["chat_id"], "message_id": poll["message_id"]}
        )
        voters = stopped.get("total_voter_count", 0)
    except telegram.TelegramError as e:  # gone or already stopped: the stored votes are enough
        log.warning("stopPoll failed", extra={"poll": poll["id"], "error": str(e)})
    session = await db.session_of(poll["reservation_id"])
    if not session:  # the booking was cancelled: nothing to tell anyone
        await db.close_booking_poll(poll["id"], 0)
        return
    votes = await db.poll_votes(poll["id"])
    skipped = await _register_voters(db, session, votes)
    session = await db.session_of(poll["reservation_id"]) or session
    players = tally(votes, session["players"])
    courts, lang = len(session["courts"]), session["organizer_lang"] or "en"
    capacity = courts * polls.TEMPLATES["sat-badminton"].players_per_court
    deadline = poll["close_at"] + CLOSE_MARGIN
    text = t(
        "poll_closed",
        lang,
        game=_game(session),
        players=players,
        capacity=capacity,
        courts=courts,
        verdict=t(f"verdict_{verdict(courts, players)}", lang, extra=players - capacity),
        deadline=f"{deadline.astimezone(dates.WARSAW):%a %d.%m %H:%M}",
    )
    if lost := voters > len(votes):  # poll_answer updates did not arrive
        text = t("poll_votes_missing", lang, game=_game(session), voters=voters, stored=len(votes))
    if skipped:  # 10: TOML drops a leading newline, so add it here
        text += "\n" + t("poll_closed_skipped", lang, names=html.escape(", ".join(skipped)))
    try:
        telegram.call(
            token,
            "sendMessage",
            {"chat_id": session["organizer_id"], "text": text, "parse_mode": "HTML"},
        )
    except (telegram.TelegramError, OSError):
        if at - poll["close_at"] < GIVE_UP_AFTER:
            raise  # stays open: the next tick tries again (registrations are idempotent)
        log.error("giving up telling the organizer", extra={"poll": poll["id"]})
    await db.close_booking_poll(poll["id"], players)
    if lost:  # closed already, so the organizer is told once; raise for the alarm
        raise RuntimeError(f"{voters} voters, {len(votes)} votes stored: check set_webhook.py")


async def close_due(db, token: str, at: datetime) -> int:
    """Close every poll whose time has come; returns how many. One failing poll does not stop the
    others, but the run then fails so the Lambda-errors alarm fires."""
    closed, problems = 0, []
    for poll in await db.due_booking_polls(at):
        try:
            await _close(db, token, poll, at)
            closed += 1
        except Exception as e:
            log.exception("closing booking poll failed", extra={"poll": poll["id"]})
            problems.append(f"poll {poll['id']}: {e}")
    if problems:
        raise RuntimeError("; ".join(problems))
    return closed
