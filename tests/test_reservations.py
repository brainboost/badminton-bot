from datetime import date, datetime, time
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest
from aiogram.exceptions import TelegramNetworkError
from twojtenis_mcp.models import ApiErrorException

from badminton_bot import booking_polls, twojtenis
from badminton_bot import reservations as r
from badminton_bot.dates import WARSAW
from badminton_bot.i18n import t

BLONIA = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"
NOW = datetime(2026, 12, 5, 18, 0, tzinfo=WARSAW)  # a Saturday


class Msg:
    def __init__(self, text="", user_id=5):
        self.text, self.sent, self.deleted = text, [], False
        self.keyboard = None
        self.chat = NS(type="private", id=user_id)
        self.from_user = NS(id=user_id, language_code="en")

    async def answer(self, text, reply_markup=None):
        self.sent.append(text)
        self.keyboard = reply_markup

    async def delete(self):
        self.deleted = True

    async def edit_reply_markup(self, reply_markup=None):
        self.keyboard = reply_markup


class Callback:
    def __init__(self, data, user_id=5):
        self.data, self.message = data, Msg(user_id=user_id)
        self.from_user = self.message.from_user

    async def answer(self):
        pass


class Db:
    def __init__(self):
        self.added, self.cancelled, self.reconciled = [], [], []
        self.sessions, self.players, self.polls, self.closed_polls = {}, [], {}, []

    async def session_of_booking(self, booking_id):
        return self.sessions.get(booking_id)

    async def session_players(self, reservation_id):
        return self.players

    async def session_of(self, reservation_id):
        return None if self.cancelled else {"id": reservation_id}  # gone once cancelled

    async def booking_poll_for_reservation(self, reservation_id):
        return self.polls.get(reservation_id)

    async def close_booking_poll(self, poll_id, players):
        self.closed_polls.append((poll_id, players))
        return True

    async def cancel_missing_reservations(self, user_id, first, last, live_ids):
        self.reconciled.append((first, last, live_ids))

    async def add_reservation(self, **row):
        self.added.append(row)

    async def cancel_reservation(self, reservation_id):
        self.cancelled.append(reservation_id)


def booking(id="b1", day="2026-12-12", court="Badminton 1"):
    return {
        "id": id,
        "club_id": BLONIA,
        "location_id": "loc1",
        "location_name": court,
        "date": day,
        "start_time": "19:00:00",
        "end_time": "21:00:00",
        "cancel_until": "2026-12-11T19:00:00",
        "is_deleted": False,
    }


class Api:
    def __init__(self, bookings=(), error=None):
        self.bookings, self.error, self.calls = list(bookings), error, []

    def described(self, description=""):
        self.description = description
        return self

    async def get_reservations(self, **kw):
        if self.error:
            raise self.error
        return self.bookings

    async def make_bulk_reservation(self, *, club_id, court_bookings, access_token):
        if self.error:
            raise self.error
        self.calls.append(("book", court_bookings, access_token))
        return {
            "success": True,
            "reservations": [{**c, "id": f"new{i}"} for i, c in enumerate(court_bookings)],
        }

    async def delete_reservation(self, *, booking_id, access_token):
        self.calls.append(("delete", booking_id, access_token))
        return {"success": True}


@pytest.fixture
def api(monkeypatch):
    fake = Api([booking()])
    monkeypatch.setattr(twojtenis, "reservations_api", fake.described)

    async def fetch(day):
        slots = [
            {"start": f"{h:02}:{m:02}", "available": h < 20} for h in range(7, 23) for m in (0, 30)
        ]
        courts = [
            {
                "location_id": f"loc{n}",
                "location_name": f"Badminton {n}",
                "sport": "badminton",
                "slots": slots,
            }
            for n in (1, 2)
        ]
        return {"data": {"availability": courts}}

    monkeypatch.setattr(twojtenis, "schedule_fetcher", lambda club_id: fetch)
    monkeypatch.setattr(r, "now", lambda: NOW)
    return fake


@pytest.fixture
def logged_in(state):
    state.put_token(5, "jwt", 4_000_000_000)
    return state


@pytest.mark.parametrize(
    ("arg", "expected"),
    [
        ("12.12 18:00-20:00 1 2", (date(2026, 12, 12), time(18), time(20), [1, 2], "8 players")),
        ("tomorrow 9-10:30 #3", (date(2026, 12, 6), time(9), time(10, 30), [3], "4 players")),
        ("02.01 18-19 1", (date(2027, 1, 2), time(18), time(19), [1], "4 players")),  # next year
        ("12.12 18:15-19 1", None),
        ("12.12 19-18 1", None),
        ("12.12 18-19", None),
        ("today 17-18 1", None),  # already past
        ("12.12 18-19 1 2 6p", (date(2026, 12, 12), time(18), time(19), [1, 2], "6 players")),
        ("12.12 18-19 1 Club night", (date(2026, 12, 12), time(18), time(19), [1], "Club night")),
        ("05.03 18-19 1", (date(2027, 3, 5), time(18), time(19), [1], "4 players")),
        ("12.12 18-19 \u00b2", None),
        ("nonsense", None),
        ("", None),
    ],
)
def test_parse_booking(arg, expected):
    assert r.parse_booking(arg, NOW) == expected


async def test_book_asks_first_then_books_once(api, logged_in):
    msg, db = Msg(), Db()
    await r.book(msg, NS(args="12.12 18-20 1 2"), logged_in, BLONIA, "badminton")
    assert api.calls == [] and "Badminton 1" in msg.sent[0] and "12.12.2026" in msg.sent[0]
    confirm = msg.keyboard.inline_keyboard[0][0].callback_data

    cb = Callback(confirm)
    await r.confirmation(cb, db, logged_in)
    await r.confirmation(Callback(confirm), db, logged_in)  # double tap
    ((kind, courts, token),) = api.calls
    assert kind == "book" and token == "jwt" and len(courts) == 2
    assert courts[0] == {
        "location_id": "loc1",
        "location_name": "Badminton 1",
        "date": "2026-12-12",
        "start_time": "18:00",
        "end_time": "20:00",
    }
    assert [row["reservation_id"] for row in db.added] == ["new0", "new1"]
    assert {(row["club_id"], row["sport"]) for row in db.added} == {(BLONIA, "badminton")}
    assert "new0" in cb.message.sent[0]


async def test_book_refuses_taken_slot_and_unknown_court(api, logged_in):
    msg = Msg()
    await r.book(msg, NS(args="12.12 19:30-21 1"), logged_in, BLONIA, "badminton")
    await r.book(msg, NS(args="12.12 18-19 9"), logged_in, BLONIA, "badminton")
    assert "taken" in msg.sent[0] and "9" in msg.sent[1] and api.calls == []


async def test_cancel_button_and_other_user_do_nothing(api, logged_in):
    msg = Msg()
    await r.delete(msg, NS(args="b1"), Db(), logged_in)
    confirm, cancel = (b.callback_data for b in msg.keyboard.inline_keyboard[0])
    other = Callback(confirm, user_id=6)
    await r.confirmation(other, Db(), logged_in)
    assert "expired" in other.message.sent[0] and api.calls == []
    await r.confirmation(Callback(cancel), Db(), logged_in)
    await r.confirmation(Callback(confirm), Db(), logged_in)
    assert api.calls == []


async def test_delete_confirms_then_cancels(api, logged_in):
    msg, db = Msg(), Db()
    await r.delete(msg, NS(args="b1"), Db(), logged_in)
    assert "12.12.2026" in msg.sent[0] and api.calls == []
    await r.confirmation(Callback(msg.keyboard.inline_keyboard[0][0].callback_data), db, logged_in)
    assert api.calls == [("delete", "b1", "jwt")] and db.cancelled == ["b1"]


async def test_delete_unknown_id_or_missing_arg(api, logged_in):
    msg = Msg()
    await r.delete(msg, NS(args="nope"), Db(), logged_in)
    await r.delete(msg, NS(args=None), Db(), logged_in)
    assert "nope" in msg.sent[0] and "/delete" in msg.sent[1]


async def test_list(api, logged_in):
    msg = Msg()
    db = Db()
    await r.list_bookings(msg, db, logged_in)
    assert db.reconciled == [(date(2026, 12, 6), date(2027, 3, 5), ["b1"])]
    assert "12.12.2026" in msg.sent[0] and "<code>b1</code>" in msg.sent[0]


def login_query(msg):
    """The query of the login button's link."""
    return parse_qs(urlsplit(msg.keyboard.inline_keyboard[0][0].url).query)


def pasted(state_param, code="abc"):
    return Msg(f"https://app.twojtenis.pl/?code={code}&state={state_param}")


@pytest.fixture
def exchange(monkeypatch):
    codes = []

    async def fake(code, verifier):
        codes.append((code, verifier))
        return "jwt", 4_000_000_000

    monkeypatch.setattr(twojtenis, "exchange_code", fake)
    return codes


async def test_without_token_each_command_offers_a_login_and_is_remembered(api, state):
    for call, saved in [
        (lambda m: r.list_bookings(m, Db(), state), "list"),
        (
            lambda m: r.book(m, NS(args="12.12 18-19 1"), state, BLONIA, "badminton"),
            "book 12.12 18-19 1",
        ),
        (lambda m: r.delete(m, NS(args="b1"), Db(), state), "delete b1"),
    ]:
        msg = Msg()
        await call(msg)
        assert msg.sent == [t("login_ask", "en")]
        login = state.get_login(5)
        assert login["command"] == saved
        query = login_query(msg)
        assert query["state"] == [login["state"]] and query["code_challenge_method"] == ["S256"]
    assert api.calls == []


async def test_rejected_token_is_deleted_and_the_command_waits_for_a_login(api, logged_in):
    api.error = ApiErrorException("AUTHENTICATION_REQUIRED", "no")
    msg = Msg()
    await r.delete(msg, NS(args="b1"), Db(), logged_in)
    assert msg.sent == [t("login_ask", "en")] and logged_in.get_token(5) is None
    assert logged_in.get_login(5)["command"] == "delete b1"


async def test_login_resumes_book_up_to_the_confirmation(api, state, exchange):
    msg = Msg()
    await r.book(msg, NS(args="12.12 18-20 1 2"), state, BLONIA, "badminton")
    verifier = state.get_login(5)["verifier"]
    paste = pasted(login_query(msg)["state"][0])
    await r.pasted_login(paste, Db(), state, BLONIA, "badminton")
    assert exchange == [("abc", verifier)] and paste.deleted
    assert state.get_token(5) == "jwt" and state.get_login(5) is None
    assert len(paste.sent) == 2 and "connected until" in paste.sent[0]
    assert "Badminton 1" in paste.sent[1] and "Badminton 2" in paste.sent[1]
    assert paste.keyboard.inline_keyboard[0][0].callback_data.startswith("confirm:")
    assert api.calls == []  # nothing is booked before the button

    again = pasted(login_query(msg)["state"][0])  # the same address twice runs nothing more
    await r.pasted_login(again, Db(), state, BLONIA, "badminton")
    assert again.sent == [t("login_failed", "en")] and len(exchange) == 1


async def test_login_resumes_list_and_delete(api, state, exchange):
    msg = Msg()
    await r.list_bookings(msg, Db(), state)
    paste = pasted(login_query(msg)["state"][0])
    await r.pasted_login(paste, Db(), state, BLONIA, "badminton")
    assert len(paste.sent) == 2 and "<code>b1</code>" in paste.sent[1]

    state.delete_token(5)
    await r.delete(msg, NS(args="b1"), Db(), state)
    paste = pasted(login_query(msg)["state"][0])
    await r.pasted_login(paste, Db(), state, BLONIA, "badminton")
    assert paste.keyboard.inline_keyboard[0][0].callback_data.startswith("confirm:")
    assert api.calls == []


async def test_wrong_or_replaced_link_is_refused(api, state, exchange):
    first, second = Msg(), Msg()
    await r.list_bookings(first, Db(), state)
    await r.delete(second, NS(args="b1"), Db(), state)
    for old in ("wrong", login_query(first)["state"][0]):
        paste = pasted(old)
        await r.pasted_login(paste, Db(), state, BLONIA, "badminton")
        assert paste.sent == [t("login_failed", "en")] and paste.deleted
    assert exchange == [] and state.get_token(5) is None
    assert state.get_login(5)["command"] == "delete b1"  # the newest link still works


async def test_rejected_code_runs_nothing(api, state, monkeypatch):
    async def refuse(code, verifier):
        raise ApiErrorException("OAUTH_FAILED", "HTTP 403")

    monkeypatch.setattr(twojtenis, "exchange_code", refuse)
    msg = Msg()
    await r.list_bookings(msg, Db(), state)
    paste = pasted(login_query(msg)["state"][0])
    await r.pasted_login(paste, Db(), state, BLONIA, "badminton")
    assert paste.sent == [t("login_failed", "en")] and state.get_token(5) is None


async def test_token_rejected_after_the_button_asks_to_send_the_command_again(
    api, logged_in, exchange
):
    msg = Msg()
    await r.book(msg, NS(args="12.12 18-19 1"), logged_in, BLONIA, "badminton")
    api.error = ApiErrorException("AUTHENTICATION_REQUIRED", "no")
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    cb.message.from_user = NS(id=42, language_code=None)  # the bot itself, as in Telegram
    await r.confirmation(cb, Db(), logged_in)
    (text,) = cb.message.sent
    assert t("login_resend", "en") in text and logged_in.get_token(5) is None
    assert logged_in.get_login(5)["command"] == "" and logged_in.get_login(42) is None

    api.error = None
    paste = pasted(login_query(cb.message)["state"][0])
    await r.pasted_login(paste, Db(), logged_in, BLONIA, "badminton")
    assert len(paste.sent) == 1 and api.calls == []  # connected, nothing rerun


async def test_network_error_while_booking_is_not_retried(api, logged_in):
    msg = Msg()
    await r.book(msg, NS(args="12.12 18-19 1"), logged_in, BLONIA, "badminton")
    api.error = ApiErrorException("REQUEST_FAILED", "timeout")
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    await r.confirmation(cb, Db(), logged_in)
    assert "/list" in cb.message.sent[0]


@pytest.mark.parametrize(
    ("text", "handler"),
    [
        ("/register", None),  # removed: no reply, like any unknown command
        ("/book 12.12 18-19 1", "book"),
        ("https://app.twojtenis.pl/?code=abc&state=s", "pasted_login"),
        ("/list", "list_bookings"),
    ],
)
async def test_dispatcher_routes_to_reservations(state, monkeypatch, text, handler):
    """Through the real dispatcher: `store` is injected and a pasted URL never reaches chat."""
    from aiogram import Bot
    from aiogram.methods import DeleteMessage, SendMessage

    from badminton_bot import bot

    class FakeDb(Db):
        @classmethod
        async def connect(cls, url):
            return cls()

        async def upsert_user(self, **row):
            return {**row, "memory_consent": False}

        async def close(self):
            pass

    sent = []

    async def call(self, method, request_timeout=None):
        sent.append(method)

    async def no_chat(*args, **kwargs):
        raise AssertionError("reached the LLM")

    monkeypatch.setattr(bot, "Db", FakeDb)
    monkeypatch.setattr(bot.llm, "answer", no_chat)
    monkeypatch.setattr(Bot, "__call__", call)
    user = {"id": 5, "is_bot": False, "first_name": "A", "language_code": "en"}
    update = {
        "update_id": 1,
        "message": {
            "message_id": 1,
            "date": 0,
            "chat": {"id": 5, "type": "private"},
            "from": user,
            "text": text,
        },
    }
    if text.startswith("/"):
        update["message"]["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
    await bot.dp.feed_raw_update(
        Bot("42:x"),
        update,
        database_url="",
        llm_model=None,
        store=state,
        club_id=BLONIA,
        sport="badminton",
        poll_chat_id=0,
    )
    replies = [m for m in sent if isinstance(m, SendMessage)]
    if handler is None:
        assert replies == []
        return
    expected = {
        "pasted_login": "Couldn't connect",  # no pending login
        "list_bookings": "Log in to TwojTenis",
        "book": "Log in to TwojTenis",
    }[handler]
    assert len(replies) == 1 and expected in replies[0].text
    assert any(isinstance(m, DeleteMessage) for m in sent) == (handler == "pasted_login")


async def _confirm_booking(logged_in, cb_message_cls=Msg):
    msg = Msg()
    await r.book(msg, NS(args="12.12 18-19 1"), logged_in, BLONIA, "badminton")
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    cb.message = cb_message_cls()
    return cb


async def test_booking_is_saved_even_if_the_reply_fails(api, logged_in):
    class Dead(Msg):
        async def answer(self, text, reply_markup=None):
            raise OSError("telegram down")

    db, cb = Db(), await _confirm_booking(logged_in, Dead)
    with pytest.raises(OSError):
        await r.confirmation(cb, db, logged_in)
    assert [row["reservation_id"] for row in db.added] == ["new0"]


async def test_network_error_removing_buttons_still_books(api, logged_in):
    class Flaky(Msg):
        async def edit_reply_markup(self, reply_markup=None):
            raise TelegramNetworkError(method=None, message="timeout")

    await r.confirmation(await _confirm_booking(logged_in, Flaky), Db(), logged_in)
    assert len(api.calls) == 1


async def test_empty_booking_reply_is_not_reported_as_booked(api, logged_in, monkeypatch):
    async def nothing(**kw):
        return {"success": True, "reservations": []}

    cb = await _confirm_booking(logged_in)
    monkeypatch.setattr(api, "make_bulk_reservation", nothing)
    await r.confirmation(cb, Db(), logged_in)
    assert "/list" in cb.message.sent[0] and "Booked" not in cb.message.sent[0]


async def test_server_error_may_have_gone_through(api, logged_in):
    cb = await _confirm_booking(logged_in)
    api.error = ApiErrorException("HTTP_ERROR", "HTTP 502", {"status": 502, "body": "bad gateway"})
    await r.confirmation(cb, Db(), logged_in)
    assert "/list" in cb.message.sent[0]


async def test_description_is_confirmed_and_sent(api, logged_in):
    msg = Msg()
    await r.book(msg, NS(args="12.12 18-19 1 <b>6"), logged_in, BLONIA, "badminton")
    assert "Description: &lt;b&gt;6" in msg.sent[0]
    await r.confirmation(
        Callback(msg.keyboard.inline_keyboard[0][0].callback_data), Db(), logged_in
    )
    assert api.description == "<b>6"


async def test_client_puts_description_into_the_booking_only(monkeypatch):
    sent = []

    async def post(self, url, *, access_token, json=None):
        sent.append(json)

    monkeypatch.setattr(twojtenis.ApiClient, "post", post)
    client = twojtenis.reservations_api("6 players")._client
    await client.post("u", access_token="t", json={"requests": [], "description": ""})
    await client.post("u", access_token="t", json={"clubId": "c"})
    assert sent == [{"requests": [], "description": "6 players"}, {"clubId": "c"}]


async def test_partial_result_names_the_missing_court(api, logged_in, monkeypatch):
    async def one(*, club_id, court_bookings, access_token):
        return {"success": True, "reservations": [{**court_bookings[0], "id": "n", "price": 60.0}]}

    msg = Msg()
    await r.book(msg, NS(args="12.12 18-19 1 2"), logged_in, BLONIA, "badminton")
    monkeypatch.setattr(api, "make_bulk_reservation", one)
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    await r.confirmation(cb, Db(), logged_in)
    booked, missing = cb.message.sent
    assert "60 zł" in booked and "Badminton 2" in missing and "Badminton 1" not in missing


async def test_unexpected_error_after_confirm_still_answers(api, logged_in):
    cb = await _confirm_booking(logged_in)
    api.error = KeyError("startTime")
    with pytest.raises(KeyError):
        await r.confirmation(cb, Db(), logged_in)
    assert "/list" in cb.message.sent[0]


async def test_second_tap_does_not_ask_to_run_again(api, logged_in):
    cb = await _confirm_booking(logged_in)
    await r.confirmation(cb, Db(), logged_in)
    again = Callback(cb.data)
    await r.confirmation(again, Db(), logged_in)
    assert "already used" in again.message.sent[0] and "again" not in again.message.sent[0]


async def test_delete_past_deadline_has_no_buttons(api, logged_in):
    api.bookings = [{**booking(), "cancel_until": "2026-12-05T10:00:00"}]
    msg = Msg()
    await r.delete(msg, NS(args="b1"), Db(), logged_in)
    assert "Too late" in msg.sent[0] and msg.keyboard is None


async def test_book_within_a_day_warns(api, logged_in):
    msg = Msg()
    await r.book(msg, NS(args="tomorrow 9-10 1"), logged_in, BLONIA, "badminton")
    assert "24 hours" in msg.sent[0]


async def test_never_booked_account_has_empty_list(api, logged_in):
    api.error = ApiErrorException("NO_TECH_GROUP", "none")
    msg = Msg()
    await r.list_bookings(msg, Db(), logged_in)
    assert "No bookings" in msg.sent[0]


async def test_delete_that_finds_nothing_says_so(api, logged_in, monkeypatch):
    async def gone(**kw):
        return {"success": False}

    msg, db = Msg(), Db()
    await r.delete(msg, NS(args="b1"), Db(), logged_in)
    monkeypatch.setattr(api, "delete_reservation", gone)
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    await r.confirmation(cb, db, logged_in)
    assert "b1" in cb.message.sent[0] and db.cancelled == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"title": "Conflict", "status": 409}', "Conflict"),
        ("<html><h1>nope</h1></html>", "HTTP 409"),
        ("slot taken", "slot taken"),
    ],
)
def test_reason_is_readable(body, expected):
    assert r._reason(ApiErrorException("HTTP_ERROR", "HTTP 409", {"body": body})) == expected


async def test_confirmation_dispatches_by_command_without_a_token(state, monkeypatch):
    seen = []

    async def ping(message, db, user_id, payload, lang, *, store):
        seen.append((user_id, payload, lang))

    monkeypatch.setitem(r.ACTIONS, "ping", ping)
    pending = state.add_pending(user_id=5, chat_id=5, command="ping", payload={"x": 1})
    cb = Callback(f"confirm:{pending}")
    await r.confirmation(cb, Db(), state)  # no TwojTenis token stored
    assert seen == [(5, {"x": 1}, "en")]
    assert cb.message.sent == []


async def test_confirmation_needing_a_token_asks_for_a_login(state, monkeypatch):
    called = []

    async def book(message, db, user_id, payload, lang, *, token, store):
        called.append(token)

    monkeypatch.setitem(r.ACTIONS, "book", book)
    pending = state.add_pending(user_id=5, chat_id=5, command="book", payload={})
    cb = Callback(f"confirm:{pending}")
    await r.confirmation(cb, Db(), state)
    assert called == [] and t("login_resend", "en") in cb.message.sent[0]
    assert state.get_login(5)["command"] == ""


async def test_confirmation_for_an_unknown_command_says_expired(state):
    pending = state.add_pending(user_id=5, chat_id=5, command="nope", payload={})
    cb = Callback(f"confirm:{pending}")
    await r.confirmation(cb, Db(), state)
    assert cb.message.sent == [t("expired", "en")]


async def test_a_successful_booking_offers_the_group_poll_when_a_group_is_set(
    api, logged_in, monkeypatch
):
    monkeypatch.setattr(booking_polls, "now", lambda: NOW)
    msg = Msg()
    await r.book(msg, NS(args="12.12 18-20 1 2"), logged_in, BLONIA, "badminton", -1001)
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    await r.confirmation(cb, Db(), logged_in)
    assert len(cb.message.sent) == 2 and "Fri 11.12 17:30" in cb.message.sent[1]
    assert cb.message.keyboard.inline_keyboard[0][0].text == t("btn_poll_yes", "en")


async def test_a_booking_without_a_group_offers_no_poll(api, logged_in):
    msg = Msg()
    await r.book(msg, NS(args="12.12 18-20 1 2"), logged_in, BLONIA, "badminton")
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    await r.confirmation(cb, Db(), logged_in)
    assert len(cb.message.sent) == 1


# --- the roster in /list and /delete


def _session(players):
    return {"id": 10, "players": players, "courts": ["Badminton 1"]}


async def test_list_shows_how_many_signed_up(api, logged_in):
    msg, db = Msg(), Db()
    db.sessions["b1"] = _session(3)
    await r.list_bookings(msg, db, logged_in)
    assert t("list_players", "en", players=3) in msg.sent[0]


async def test_list_shows_nothing_extra_for_an_empty_roster(api, logged_in):
    msg, db = Msg(), Db()
    db.sessions["b1"] = _session(0)
    await r.list_bookings(msg, db, logged_in)
    assert "👥" not in msg.sent[0]


async def test_list_survives_a_failing_roster_lookup(api, logged_in):
    class Broken(Db):
        async def session_of_booking(self, booking_id):
            raise OSError("db down")

    msg = Msg()
    await r.list_bookings(msg, Broken(), logged_in)
    assert "<code>b1</code>" in msg.sent[0]


async def test_delete_names_the_players_who_are_signed_up(api, logged_in):
    msg, db = Msg(), Db()
    db.sessions["b1"] = _session(2)
    db.players = [
        {"id": 2, "full_name": "Bob <b>", "user_name": "bob"},
        {"id": 3, "full_name": "Cleo", "user_name": None},
    ]
    await r.delete(msg, NS(args="b1"), db, logged_in)
    assert t("delete_players_warning", "en", count=2, names="Bob &lt;b&gt;, Cleo") in msg.sent[0]
    assert msg.keyboard is not None  # still asks to confirm


async def test_delete_without_players_has_no_warning(api, logged_in):
    msg, db = Msg(), Db()
    db.sessions["b1"] = _session(0)
    await r.delete(msg, NS(args="b1"), db, logged_in)
    assert "signed up" not in msg.sent[0]


class StoppableBot:
    def __init__(self):
        self.stopped = []

    async def stop_poll(self, chat_id, message_id):
        self.stopped.append((chat_id, message_id))


async def test_deleting_the_last_court_stops_the_open_poll(api, logged_in):
    msg, db = Msg(), Db()
    db.sessions["b1"] = _session(0)
    db.polls[10] = {"id": 4, "chat_id": -100, "message_id": 77, "closed_at": None}
    await r.delete(msg, NS(args="b1"), db, logged_in)
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    cb.message.bot = StoppableBot()
    await r.confirmation(cb, db, logged_in)
    assert cb.message.bot.stopped == [(-100, 77)] and db.closed_polls == [(4, 0)]


async def test_a_poll_whose_game_still_has_a_court_stays_open(api, logged_in):
    class StillBooked(Db):
        async def session_of(self, reservation_id):
            return {"id": reservation_id}  # another court of the game remains

    msg, db = Msg(), StillBooked()
    db.sessions["b1"] = _session(0)
    db.polls[10] = {"id": 4, "chat_id": -100, "message_id": 77, "closed_at": None}
    await r.delete(msg, NS(args="b1"), db, logged_in)
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    cb.message.bot = StoppableBot()
    await r.confirmation(cb, db, logged_in)
    assert cb.message.bot.stopped == [] and db.closed_polls == []


async def test_delete_of_one_of_two_courts_says_sign_ups_stay(api, logged_in):
    msg, db = Msg(), Db()
    db.sessions["b1"] = {**_session(1), "courts": ["Badminton 1", "Badminton 2"]}
    db.players = [{"id": 2, "full_name": "Bob", "user_name": "bob"}]
    await r.delete(msg, NS(args="b1"), db, logged_in)
    assert t("delete_players_stay", "en", count=1, names="Bob") in msg.sent[0]
    assert "removes" not in msg.sent[0]
