"""/list, /book, /delete. Private chats only.

They need a TwojTenis token (24 h, not renewable). Without one the bot sends a login link,
remembers the command and runs it once the user pastes back the address they landed on.
Booking and cancelling run only from a ✅ button: a single-use pending item in DynamoDB. Neither is
ever retried.
"""

import html
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta
from urllib.parse import parse_qs, urlsplit

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, User
from twojtenis_mcp.models import ApiErrorException

from . import dates, twojtenis
from .i18n import lang_of, t
from .poll_close import cancel_deadline, start_of
from .state import State

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == "private")

LIST_DAYS = 90  # the library can only cancel bookings this far ahead
PAGE_LIMIT = 3500
DESCRIPTION_MAX = 200
PLAYERS_PER_COURT = 4
CANCEL_NOTICE = timedelta(hours=24)  # TwojTenis's cancel_until
_TIMES = re.compile(r"(\d{1,2})(?::(\d{2}))?-(\d{1,2})(?::(\d{2}))?")


def now() -> datetime:
    return datetime.now(dates.WARSAW)


def _day(iso: str) -> str:
    return f"{date.fromisoformat(iso[:10]):%a %d.%m.%Y}"


def _line(b: dict) -> str:
    price = f" · {b['price']:g} zł" if b.get("price") else ""
    return (
        f"<b>{_day(b['date'])}</b> {b['start_time'][:5]}–{b['end_time'][:5]} · "
        f"{html.escape(b['location_name'] or '?')}{price}"
    )


def parse_booking(arg: str, at: datetime) -> tuple[date, time, time, list[int], str] | None:
    """`<date> <from>-<to> <court>... [<n>p | description]`; the last item is the booking's
    description, by default the number of players. None if unreadable, off the half hour or past.
    """
    words = arg.split()
    if len(words) < 3 or not (m := _TIMES.fullmatch(words[1])):
        return None
    days = dates.parse(words[0], at.date())
    courts, rest = [], words[2:]
    while rest and rest[0].lstrip("#").isdecimal():
        courts.append(int(rest.pop(0).lstrip("#")))
    if not days or not courts:
        return None
    day = days[0]
    if day < at.date() and re.fullmatch(r"\d{1,2}[./-]\d{1,2}", words[0]):
        day = day.replace(year=day.year + 1)  # "02.01" said in December
    try:
        start = time(int(m[1]), int(m[2] or 0))
        end = time(int(m[3]), int(m[4] or 0))
    except ValueError:
        return None
    if start >= end or start.minute % 30 or end.minute % 30:
        return None
    if datetime.combine(day, start, at.tzinfo) <= at:
        return None
    courts = list(dict.fromkeys(courts))
    description = " ".join(rest)[:DESCRIPTION_MAX]
    if players := re.fullmatch(r"(\d{1,2})p", description):
        description = f"{players[1]} players"
    return day, start, end, courts, description or f"{PLAYERS_PER_COURT * len(courts)} players"


async def ask_login(message: Message, store: State, user: User, command: str = "") -> None:
    """Send the login button. `command` ("book fri 18-20 1") runs after the login; without one the
    user is told to send it again. `user` is explicit: a button's message comes from the bot."""
    lang = lang_of(user)
    url, verifier, state = twojtenis.login_link()
    store.put_login(user.id, verifier=verifier, state=state, command=command)
    text = t("login_ask", lang)
    if not command:
        text += "\n\n" + t("login_resend", lang)
    button = InlineKeyboardButton(text=t("btn_login", lang), url=url)
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]))


async def _token(message: Message, store: State, command: str) -> str | None:
    if token := store.get_token(message.from_user.id):
        return token
    await ask_login(message, store, message.from_user, command)
    return None


def _reason(e: ApiErrorException) -> str:
    """The server's own words if it sent any readable ones; never raw JSON or HTML."""
    body = (e.details.get("body") or "").strip()
    try:
        data = json.loads(body)
        body = data.get("detail") or data.get("title") or ""
    except (ValueError, AttributeError):
        if body.startswith(("<", "{", "[")):
            body = ""
    return str(body or e.message)[:200]


async def _failed(
    message: Message, store: State, user: User, e: ApiErrorException, command: str = ""
) -> None:
    lang = lang_of(user)
    log.warning("twojtenis call failed: %s %s %s", e.code, e.message, e.details)
    if e.code == "AUTHENTICATION_REQUIRED":
        store.delete_token(user.id)
        await ask_login(message, store, user, command)
    elif e.code == "REQUEST_FAILED" or e.details.get("status", 0) >= 500:
        # the request may still have reached TwojTenis
        await message.answer(t("twojtenis_unavailable", lang))
    else:
        await message.answer(t("twojtenis_error", lang, reason=html.escape(_reason(e))))


async def _bookings(token: str) -> list[dict]:
    today = now().date()
    try:
        found = await twojtenis.reservations_api().get_reservations(
            access_token=token,
            from_iso=today.isoformat(),
            to_iso=(today + timedelta(days=LIST_DAYS)).isoformat(),
        )
    except ApiErrorException as e:
        if e.code != "NO_TECH_GROUP":  # an account that never booked anything
            raise
        return []
    live = [b for b in found if not b.get("is_deleted")]
    return sorted(live, key=lambda b: (b["date"], b["start_time"], b["location_name"] or ""))


async def ask(
    message: Message,
    store: State,
    user_id: int,
    command: str,
    payload: dict,
    text: str,
    lang: str | None = None,
    buttons: tuple[str, str] | None = None,
) -> None:
    pending = store.add_pending(
        user_id=user_id, chat_id=message.chat.id, command=command, payload=payload
    )
    lang = lang or lang_of(message.from_user)  # a callback's message comes from the bot
    row = [
        InlineKeyboardButton(
            text=buttons[0] if buttons else t("btn_confirm", lang),
            callback_data=f"confirm:{pending}",
        ),
        InlineKeyboardButton(
            text=buttons[1] if buttons else t("btn_cancel", lang),
            callback_data=f"cancel:{pending}",
        ),
    ]
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[row]))


@router.message(F.text.contains("twojtenis") & F.text.contains("code="))  # look-alikes too
async def pasted_login(
    message: Message, db, store: State, club_id: str, sport: str, poll_chat_id: int = 0
) -> None:
    lang = lang_of(message.from_user)
    user_id = message.from_user.id
    try:
        await message.delete()  # it carries a one-time login code
    except TelegramAPIError:  # network errors too
        log.warning("could not delete the login message", exc_info=True)
    login = store.get_login(user_id)
    match = re.search(r"https://app\.twojtenis\.pl\S*", message.text)
    query = parse_qs(urlsplit(match[0]).query) if match else {}
    if not login or query.get("state") != [login["state"]] or "code" not in query:
        await message.answer(t("login_failed", lang))
        return
    try:
        token, expires_at = await twojtenis.exchange_code(query["code"][0], login["verifier"])
    except ApiErrorException as e:
        log.warning("code exchange failed: %s %s", e.code, e.message)
        await message.answer(t("login_failed", lang))
        return
    store.put_token(user_id, token, expires_at)
    store.delete_login(user_id)
    expires = datetime.fromtimestamp(expires_at, dates.WARSAW)
    await message.answer(t("login_ok", lang, expires=f"{expires:%d.%m %H:%M}"))
    # the pasted message stands in for the command's: same user, same chat
    name, _, args = login.get("command", "").partition(" ")
    command = CommandObject(command=name, args=args or None)
    if name == "list":
        await list_bookings(message, db, store)
    elif name == "book":
        await book(message, command, store, club_id, sport, poll_chat_id)
    elif name == "delete":
        await delete(message, command, db, store)


async def _signed_up(db, found: list[dict]) -> dict[str, int]:
    """Players signed up per booking id (/play and the poll); empty if the lookup fails."""
    counts = {}
    try:
        for b in found:
            if session := await db.session_of_booking(b["id"]):
                counts[b["id"]] = session["players"]
    except Exception:
        log.exception("counting players failed")
        return {}
    return counts


@router.message(Command("list"))
async def list_bookings(message: Message, db, store: State) -> None:
    lang, user_id = lang_of(message.from_user), message.from_user.id
    if not (token := await _token(message, store, "list")):
        return
    try:
        found = await _bookings(token)
    except ApiErrorException as e:
        await _failed(message, store, message.from_user, e, "list")
        return
    today = now().date()
    try:  # cancelled elsewhere: drop the 🏸. From tomorrow, in case today's past ones are omitted
        await db.cancel_missing_reservations(
            user_id,
            today + timedelta(days=1),
            today + timedelta(days=LIST_DAYS),
            [b["id"] for b in found],
        )
    except Exception:
        log.exception("reconciling reservations failed")
    if not found:
        await message.answer(t("list_empty", lang))
        return
    signed_up = await _signed_up(db, found)
    page = t("list_title", lang)
    for b in found:
        entry = f"{_line(b)}\n<code>{html.escape(b['id'])}</code>"
        if signed_up.get(b["id"]):
            entry += "\n" + t("list_players", lang, players=signed_up[b["id"]])
        if len(page) + len(entry) > PAGE_LIMIT:
            await message.answer(page)
            page = ""
        page += ("\n\n" if page else "") + entry
    await message.answer(page + "\n\n" + t("list_footer", lang))


@router.message(Command("book"))
async def book(
    message: Message,
    command: CommandObject,
    store: State,
    club_id: str,
    sport: str,
    poll_chat_id: int = 0,
) -> None:
    lang, user_id = lang_of(message.from_user), message.from_user.id
    line = f"book {command.args or ''}".strip()
    if not await _token(message, store, line):
        return
    if not (parsed := parse_booking(command.args or "", now())):
        await message.answer(t("book_usage", lang))
        return
    day, start, end, numbers, description = parsed
    try:
        schedule = await twojtenis.schedule_fetcher(club_id)(day)  # live: the cache lags by 30 min
    except ApiErrorException as e:
        await _failed(message, store, message.from_user, e, line)
        return
    by_name = {c["location_name"]: c for c in schedule["data"]["availability"]}
    hours, courts = int((end.hour * 60 + end.minute - start.hour * 60 - start.minute) / 30), []
    for number in numbers:
        if not (court := by_name.get(f"Badminton {number}")):
            await message.answer(t("book_no_court", lang, court=number))
            return
        wanted = [s for s in court["slots"] if f"{start:%H:%M}" <= s["start"][:5] < f"{end:%H:%M}"]
        # fewer slots than the span means part of it is outside opening hours
        if len(wanted) != hours or not all(s["available"] for s in wanted):
            await message.answer(t("book_taken", lang, court=html.escape(court["location_name"])))
            return
        courts.append(
            {
                "location_id": court["location_id"],
                "location_name": court["location_name"],
                "date": day.isoformat(),
                "start_time": f"{start:%H:%M}",
                "end_time": f"{end:%H:%M}",
            }
        )
    items = "\n".join(_line(c) for c in courts)
    text = t("confirm_book", lang, items=items, description=html.escape(description))
    if datetime.combine(day, start, dates.WARSAW) - CANCEL_NOTICE <= now():
        text += "\n" + t("book_no_cancel", lang)
    await ask(
        message,
        store,
        user_id,
        "book",
        {
            "courts": courts,
            "description": description,
            "club_id": club_id,
            "sport": sport,
            "poll_chat_id": poll_chat_id,
        },
        text,
    )


@router.message(Command("delete"))
async def delete(message: Message, command: CommandObject, db, store: State) -> None:
    lang, user_id = lang_of(message.from_user), message.from_user.id
    wanted = (command.args or "").strip()
    line = f"delete {wanted}".strip()
    if not (token := await _token(message, store, line)):
        return
    if not wanted:
        await message.answer(t("delete_usage", lang))
        return
    try:
        found = next((b for b in await _bookings(token) if b["id"] == wanted), None)
    except ApiErrorException as e:
        await _failed(message, store, message.from_user, e, line)
        return
    if not found:
        await message.answer(t("delete_not_found", lang, id=html.escape(wanted[:50])))
        return
    text = t("confirm_delete", lang, items=_line(found))
    try:
        if (game := await db.session_of_booking(wanted)) and game["players"]:
            players = await db.session_players(game["id"])
            names = ", ".join(html.escape(p["full_name"] or "?") for p in players)
            key = "delete_players_stay" if len(game["courts"]) > 1 else "delete_players_warning"
            text += "\n" + t(key, lang, count=game["players"], names=names)
    except Exception:
        log.exception("listing players failed")
    if found.get("cancel_until"):
        when = cancel_deadline(found, start_of(found))
        if when <= now():
            await message.answer(
                t("delete_too_late", lang, items=_line(found), time=f"{when:%d.%m %H:%M}")
            )
            return
        text += "\n" + t("cancel_until", lang, time=f"{when:%d.%m %H:%M}")
    await ask(message, store, user_id, "delete", {"id": wanted, "item": _line(found)}, text)


async def _do_book(
    message: Message, db, user_id: int, payload: dict, lang: str, *, token: str, store: State
):
    api = twojtenis.reservations_api(payload["description"])
    result = await api.make_bulk_reservation(
        club_id=payload["club_id"], court_bookings=payload["courts"], access_token=token
    )
    made = result["reservations"]
    if not made:  # an empty answer proves nothing either way
        await message.answer(t("twojtenis_unavailable", lang))
        return
    for b in made:
        try:
            await db.add_reservation(
                reservation_id=b["id"],
                user_id=user_id,
                club_id=payload["club_id"],
                sport=payload["sport"],
                location_id=b["location_id"],
                court=b["location_name"],
                date=b["date"][:10],
                time_start=b["start_time"],
                time_end=b["end_time"],
            )
        except Exception:  # booked at TwojTenis regardless: only /show's 🏸 is missing
            log.exception("saving reservation %s failed", b["id"])
    lines = [f"{_line(b)}\n<code>{html.escape(b['id'])}</code>" for b in made]
    await message.answer(t("book_ok", lang, items="\n\n".join(lines)))
    booked = {b["location_id"] for b in made}
    if missing := [c for c in payload["courts"] if c["location_id"] not in booked]:
        items = "\n".join(_line(c) for c in missing)
        await message.answer(t("book_partial", lang, items=items))
    # imported here: booking_polls imports this module
    from . import booking_polls

    try:  # the booking stands whatever happens to the poll offer
        await booking_polls.offer(
            message,
            store,
            user_id,
            made,
            payload["club_id"],
            payload["sport"],
            payload.get("poll_chat_id", 0),
            lang,
        )
    except Exception:
        log.exception("offering a poll failed")


async def _do_delete(
    message: Message, db, user_id: int, payload: dict, lang: str, *, token: str, **_
):
    result = await twojtenis.reservations_api().delete_reservation(
        booking_id=payload["id"], access_token=token
    )
    if not result.get("success"):
        await message.answer(t("delete_not_found", lang, id=html.escape(payload["id"])))
        return
    try:
        game = await db.session_of_booking(payload["id"])
        poll = await db.booking_poll_for_reservation(game["id"]) if game else None
        await db.cancel_reservation(payload["id"])
        # the game's last court: its poll has nothing left to decide
        if poll and not poll["closed_at"] and not await db.session_of(game["id"]):
            await message.bot.stop_poll(chat_id=poll["chat_id"], message_id=poll["message_id"])
            await db.close_booking_poll(poll["id"], 0)
    except Exception:
        log.exception("marking reservation %s cancelled failed", payload["id"])
    await message.answer(t("delete_ok", lang, items=payload["item"]))


@router.callback_query(F.data.regexp(r"^(confirm|cancel):[0-9a-f]{32}$"))
async def confirmation(callback: CallbackQuery, db, store: State) -> None:
    await callback.answer()
    action, pending_id = callback.data.split(":")
    lang, user_id, message = lang_of(callback.from_user), callback.from_user.id, callback.message
    if not (pending := store.take_pending(pending_id, user_id)):  # atomic: runs at most once
        await message.answer(t("expired", lang))
        return
    try:
        await message.edit_reply_markup(reply_markup=None)
    except TelegramAPIError:  # network errors too
        log.warning("could not remove the buttons", exc_info=True)
    if action == "cancel":
        await message.answer(t("cancelled", lang))
        return
    run = ACTIONS.get(pending["command"])
    if not run:  # the item is consumed already: nothing left to run
        await message.answer(t("expired", lang))
        return
    extra = {"store": store}
    if pending["command"] in NEEDS_TOKEN:
        if not (token := store.get_token(user_id)):
            await ask_login(message, store, callback.from_user)  # nothing is rerun after a ✅
            return
        extra["token"] = token
    try:
        await run(message, db, user_id, pending["payload"], lang, **extra)
    except ApiErrorException as e:
        await _failed(message, store, callback.from_user, e)
    except Exception:
        # a TwojTenis request may have gone through: never "try again" for those
        key = "twojtenis_unavailable" if pending["command"] in NEEDS_TOKEN else "generic_error"
        await message.answer(t(key, lang))
        raise  # on_error logs it; it sends nothing for a button press


# What a confirmed button runs, by the pending item's command. Other modules add their own
# (play.py registers "play" and "noshow"). Every action gets `store`; those in NEEDS_TOKEN also
# get `token`, the user's TwojTenis token.
ACTIONS: dict[str, Callable[..., Awaitable[None]]] = {"book": _do_book, "delete": _do_delete}
NEEDS_TOKEN = frozenset({"book", "delete"})
