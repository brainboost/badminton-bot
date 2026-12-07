from datetime import date, datetime, time
from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramBadRequest

from badminton_bot import booking_polls as bp
from badminton_bot import reservations as r
from badminton_bot.dates import WARSAW
from badminton_bot.i18n import t

BLONIA = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"
NOW = datetime(2026, 12, 5, 18, 0, tzinfo=WARSAW)  # a Saturday
GROUP = -1001


def booking(id="b1", day="2026-12-12", start="19:00:00", cancel_until="2026-12-11T19:00:00"):
    return {
        "id": id,
        "date": day,
        "start_time": start,
        "end_time": "21:00:00",
        "cancel_until": cancel_until,
    }


def session(id=10):
    return {
        "id": id,
        "organizer_id": 5,
        "organizer_name": "Anna",
        "organizer_username": "anna",
        "organizer_lang": "en",
        "club_id": BLONIA,
        "sport": "badminton",
        "date": date(2026, 12, 12),
        "time_start": time(19),
        "time_end": time(21),
        "courts": ["Badminton 1", "Badminton 2"],
        "players": 0,
    }


class Bot:
    def __init__(self, fail=False):
        self.polls, self.fail, self.deleted = [], fail, []

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def send_poll(self, **kw):
        if self.fail:
            raise TelegramBadRequest(method=None, message="chat not found")
        self.polls.append(kw)
        return NS(message_id=77, poll=NS(id="tg-poll-1"))


class Msg:
    def __init__(self, user_id=5, bot=None):
        self.sent, self.keyboard = [], None
        self.chat = NS(type="private", id=user_id)
        self.from_user = NS(id=user_id, language_code="en", full_name="Anna")
        self.bot = bot or Bot()

    async def answer(self, text, reply_markup=None):
        self.sent.append(text)
        self.keyboard = reply_markup

    async def edit_reply_markup(self, reply_markup=None):
        self.keyboard = reply_markup


class Callback:
    def __init__(self, data, user_id=5, bot=None):
        self.data, self.message = data, Msg(user_id, bot)
        self.from_user = self.message.from_user

    async def answer(self):
        pass


class Db:
    def __init__(self, existing=False):
        self.existing, self.added = existing, []

    async def session_of_booking(self, booking_id):
        return session()

    async def booking_poll_for_reservation(self, reservation_id):
        return {"id": 1} if self.existing else None

    async def add_booking_poll(self, **row):
        self.added.append(row)
        return True


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    monkeypatch.setattr(bp, "now", lambda: NOW)


async def offer(made, state, msg=None, chat=GROUP):
    msg = msg or Msg()
    await bp.offer(msg, state, 5, made, BLONIA, "badminton", chat, "en")
    return msg


async def test_a_booking_days_ahead_gets_an_offer(state):
    msg = await offer([booking()], state)
    assert "Fri 11.12 18:30" in msg.sent[0]
    assert [b.callback_data.split(":")[0] for row in msg.keyboard.inline_keyboard for b in row] == [
        "confirm",
        "cancel",
    ]


async def test_a_booking_under_24_hours_away_gets_no_offer(state):
    soon = booking(day="2026-12-06", start="14:00:00", cancel_until="2026-12-05T14:00:00")
    assert (await offer([soon], state)).sent == []


async def test_no_group_chat_means_no_offer(state):
    assert (await offer([booking()], state, chat=0)).sent == []


async def test_the_earliest_deadline_of_a_bulk_booking_decides(state):
    soon = booking(id="b2", cancel_until="2026-12-05T14:00:00")
    assert (await offer([booking(), soon], state)).sent == []


async def test_confirming_posts_one_poll_and_stores_it(state):
    msg = await offer([booking()], state)
    bot, db = Bot(), Db()
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data, bot=bot)
    await r.confirmation(cb, db, state)
    assert len(bot.polls) == 1
    poll = bot.polls[0]
    assert poll["chat_id"] == GROUP and poll["is_anonymous"] is False
    assert poll["options"] == [t("poll_yes", "en"), t("poll_yes_plus", "en"), t("poll_no", "en")]
    assert (
        "Anna" in poll["question"] and "19:00" in poll["question"] and len(poll["question"]) <= 300
    )
    assert db.added == [
        dict(
            telegram_poll_id="tg-poll-1",
            reservation_id=10,
            organizer_id=5,
            chat_id=GROUP,
            message_id=77,
            club_id=BLONIA,
            sport="badminton",
            close_at=datetime(2026, 12, 11, 18, 30, tzinfo=WARSAW),
        )
    ]
    assert cb.message.sent == [t("poll_posted", "en", closes="Fri 11.12 18:30")]


async def test_a_booking_that_already_has_a_poll_gets_no_second_one(state):
    msg = await offer([booking()], state)
    bot = Bot()
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data, bot=bot)
    await r.confirmation(cb, Db(existing=True), state)
    assert bot.polls == [] and cb.message.sent == [t("poll_already", "en")]


async def test_a_telegram_error_is_reported_and_stores_nothing(state):
    msg = await offer([booking()], state)
    bot, db = Bot(fail=True), Db()
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data, bot=bot)
    await r.confirmation(cb, db, state)
    assert db.added == [] and cb.message.sent == [t("poll_failed", "en")]


# --- poll_answer


class VoteDb:
    def __init__(self, poll=None):
        self.poll, self.votes = poll, []

    async def booking_poll_by_telegram_id(self, telegram_poll_id):
        return self.poll if self.poll and telegram_poll_id == "tg-poll-1" else None

    async def upsert_poll_vote(self, poll_id, voter_id, voter_name, option_ids):
        self.votes.append((poll_id, voter_id, voter_name, option_ids))


BOB = NS(id=7, full_name="Bob Jones")


def answer(options, poll_id="tg-poll-1", user=BOB):
    return NS(poll_id=poll_id, user=user, option_ids=options)


async def test_a_vote_on_a_booking_poll_is_stored():
    db = VoteDb({"id": 3, "closed_at": None})
    await bp.on_vote(answer([1]), db)
    assert db.votes == [(3, 7, "Bob Jones", [1])]


async def test_a_retracted_vote_is_passed_on_as_no_options():
    db = VoteDb({"id": 3, "closed_at": None})
    await bp.on_vote(answer([]), db)
    assert db.votes == [(3, 7, "Bob Jones", [])]


async def test_votes_on_other_polls_are_ignored():  # e.g. the weekly poll
    db = VoteDb({"id": 3, "closed_at": None})
    await bp.on_vote(answer([0], poll_id="weekly"), db)
    assert db.votes == []


async def test_votes_after_the_poll_closed_are_ignored():
    db = VoteDb({"id": 3, "closed_at": NOW})
    await bp.on_vote(answer([0]), db)
    assert db.votes == []


async def test_a_vote_without_a_user_is_ignored():
    db = VoteDb({"id": 3, "closed_at": None})
    await bp.on_vote(answer([0], user=None), db)
    assert db.votes == []


@pytest.mark.parametrize("outcome", [OSError("db down"), False])
async def test_a_poll_that_cannot_be_stored_is_taken_down(state, outcome):
    class Unsaved(Db):
        async def add_booking_poll(self, **row):
            if outcome is False:
                return False
            raise outcome

    msg = await offer([booking()], state)
    bot = Bot()
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data, bot=bot)
    await r.confirmation(cb, Unsaved(), state)
    assert bot.deleted == [(GROUP, 77)] and cb.message.sent == [t("poll_failed", "en")]


def test_the_poll_question_escapes_names_for_html():
    s = {**session(), "organizer_name": "Anna <3 & co " + "x" * 80}
    question = bp._question(s, "en")
    assert "Anna &lt;3 &amp; co" in question and "x" * 61 not in question


async def test_a_poll_answer_reaches_the_store_through_the_dispatcher(monkeypatch):
    from aiogram import Bot as TelegramBot

    from badminton_bot import bot

    votes = []

    class FakeDb(VoteDb):
        def __init__(self):
            super().__init__({"id": 3, "closed_at": None})
            self.votes = votes

        @classmethod
        async def connect(cls, url):
            return cls()

        async def upsert_user(self, **row):
            return {**row, "memory_consent": False}

        async def close(self):
            pass

    monkeypatch.setattr(bot, "Db", FakeDb)
    update = {
        "update_id": 1,
        "poll_answer": {
            "poll_id": "tg-poll-1",
            "user": {"id": 7, "is_bot": False, "first_name": "Bob"},
            "option_ids": [0],
            "option_persistent_ids": ["0"],
        },
    }
    await bot.dp.feed_raw_update(
        TelegramBot("42:x"), update, database_url="", llm_model=None, store=None
    )
    assert votes == [(3, 7, "Bob", [0])]


async def test_a_confirmed_action_that_crashes_still_answers(state):
    class Down(Db):
        async def session_of_booking(self, booking_id):
            raise OSError("db down")

    msg = await offer([booking()], state)
    cb = Callback(msg.keyboard.inline_keyboard[0][0].callback_data)
    with pytest.raises(OSError):
        await r.confirmation(cb, Down(), state)
    assert cb.message.sent == [t("generic_error", "en")]
