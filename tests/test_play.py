from datetime import date, datetime, time
from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramForbiddenError

from badminton_bot import play
from badminton_bot import reservations as r
from badminton_bot.dates import WARSAW
from badminton_bot.i18n import t

BLONIA = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"
NOW = datetime(2026, 12, 5, 18, 0, tzinfo=WARSAW)  # a Saturday
GAME = date(2026, 12, 12)


def session(id=10, organizer_id=1, name="Anna", players=0, start=time(19), day=GAME, courts=None):
    return {
        "id": id,
        "organizer_id": organizer_id,
        "organizer_name": name,
        "organizer_username": name.lower(),
        "organizer_lang": "en",
        "club_id": BLONIA,
        "sport": "badminton",
        "date": day,
        "time_start": start,
        "time_end": time(21),
        "courts": courts or ["Badminton 1", "Badminton 2"],
        "players": players,
    }


class Bot:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def send_message(self, chat_id, text):
        if self.fail:
            raise TelegramForbiddenError(method=None, message="bot can't initiate conversation")
        self.sent.append((chat_id, text))


class Msg:
    def __init__(self, user_id=5, bot=None):
        self.sent, self.keyboard = [], None
        self.chat = NS(type="private", id=user_id)
        self.from_user = NS(id=user_id, language_code="en", full_name="Bob Jones")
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
    def __init__(self, found=None, registered=False):
        self.found = found or []
        self.registered = registered
        self.queries, self.registrations, self.withdrawals = [], [], []

    async def sessions(self, **kw):
        self.queries.append(kw)
        return self.found

    async def session_of(self, reservation_id):
        return next((s for s in self.found + self.mine if s["id"] == reservation_id), None)

    async def register_player(self, reservation_id, player_id):
        self.registrations.append((reservation_id, player_id))
        return not self.registered

    mine: list = []  # the sessions the user is signed up for (registrations_of)
    withdrawn: bool = True  # what withdraw_player answers

    async def registrations_of(self, player_id, from_day):
        return self.mine

    async def withdraw_player(self, reservation_id, player_id):
        self.withdrawals.append((reservation_id, player_id))
        return self.withdrawn


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    monkeypatch.setattr(play, "now", lambda: NOW)


def press(msg, index=0):
    return msg.keyboard.inline_keyboard[index][0].callback_data


async def play_cmd(arg, db, state, msg=None):
    msg = msg or Msg()
    await play.play_cmd(msg, NS(args=arg), db, state, BLONIA, "badminton")
    return msg


@pytest.mark.parametrize(
    ("arg", "expected"),
    [
        (
            "fri 19:00 @anna",
            play.PlayFilter(date(2026, 12, 11), time(19), BLONIA, "badminton", None, "anna"),
        ),
        ("12.12", play.PlayFilter(GAME, None, BLONIA, "badminton", None, None)),
        ("12.12 9:30 #2", play.PlayFilter(GAME, time(9, 30), BLONIA, "badminton", "2", None)),
        ("12.12 19:00 Błonia", play.PlayFilter(GAME, time(19), BLONIA, "badminton", None, None)),
        ("12.12 19:00 anna", play.PlayFilter(GAME, time(19), BLONIA, "badminton", None, "anna")),
        ("02.01", play.PlayFilter(date(2027, 1, 2), None, BLONIA, "badminton", None, None)),
        ("", None),
    ],
)
def test_parse_args(arg, expected):
    assert play.parse_args(arg, NOW, BLONIA, "badminton") == expected


async def test_one_match_asks_before_registering(state):
    db = Db([session()])
    msg = await play_cmd("12.12 19:00", db, state)
    assert db.registrations == []
    assert "19:00" in msg.sent[0] and "Anna" in msg.sent[0]
    assert press(msg).startswith("confirm:")
    assert db.queries[0]["club_id"] == BLONIA and db.queries[0]["day"] == GAME


async def test_confirming_registers_and_tells_the_headcount(state):
    db, bot = Db([session(players=2)]), Bot()
    msg = await play_cmd("12.12 19:00", db, state, Msg(bot=bot))
    cb = Callback(press(msg), bot=bot)
    await r.confirmation(cb, db, state)
    assert db.registrations == [(10, 5)]
    assert t("play_ok", "en", session=play.session_line(session()), players=3) in cb.message.sent
    assert [chat for chat, _ in bot.sent] == [1]  # the organizer was told


async def test_second_tap_registers_once(state):
    db = Db([session()])
    msg = await play_cmd("12.12 19:00", db, state)
    data = press(msg)
    await r.confirmation(Callback(data), db, state)
    again = Callback(data)
    await r.confirmation(again, db, state)
    assert db.registrations == [(10, 5)] and again.message.sent == [t("expired", "en")]


async def test_several_matches_show_buttons_then_confirm(state):
    db = Db([session(id=10), session(id=11, name="Cleo", start=time(20))])
    msg = await play_cmd("12.12", db, state)
    assert [row[0].callback_data for row in msg.keyboard.inline_keyboard] == ["play:10", "play:11"]
    pick = Callback("play:11")
    await play.pick(pick, db, state)
    assert db.registrations == [] and "Cleo" in pick.message.sent[0]
    await r.confirmation(Callback(press(pick.message)), db, state)
    assert db.registrations == [(11, 5)]


async def test_already_registered_says_so(state):
    db = Db([session()], registered=True)
    msg = await play_cmd("12.12 19:00", db, state)
    cb = Callback(press(msg))
    await r.confirmation(cb, db, state)
    assert cb.message.sent == [t("play_already", "en")]


async def test_organizer_dm_failure_does_not_break_the_registration(state):
    bot = Bot(fail=True)
    db = Db([session()])
    msg = await play_cmd("12.12 19:00", db, state, Msg(bot=bot))
    cb = Callback(press(msg), bot=bot)
    await r.confirmation(cb, db, state)
    assert db.registrations == [(10, 5)] and len(cb.message.sent) == 1


async def test_nothing_found_lists_the_nearest_games(state):
    class Later(Db):
        async def sessions(self, **kw):
            await super().sessions(**kw)
            return [] if kw.get("day") else [session(), session(id=11, day=date(2026, 12, 19))]

    msg = await play_cmd("14.12", Later(), state)
    assert msg.sent == [
        t("play_none", "en") + "\n" + t("play_nearest", "en", dates="Sat 12.12, Sat 19.12")
    ]


async def test_no_arguments_shows_usage(state):
    msg = await play_cmd("", Db(), state)
    assert msg.sent == [t("play_usage", "en")]


async def test_a_game_already_started_is_gone(state):
    db = Db([session(day=date(2026, 12, 5), start=time(17))])
    msg = await play_cmd("12.12 19:00", Db([session()]), state)
    cb = Callback(press(msg))
    await r.confirmation(cb, db, state)  # session 10 is now a past game in `db`
    assert db.registrations == [] and cb.message.sent == [t("play_gone", "en")]


# --- /noshow


async def noshow_cmd(arg, db, state, msg=None):
    msg = msg or Msg()
    await play.noshow_cmd(msg, NS(args=arg), db, state, BLONIA, "badminton")
    return msg


async def test_noshow_without_registrations(state):
    db = Db()
    db.mine = []
    msg = await noshow_cmd("", db, state)
    assert msg.sent == [t("noshow_none", "en")]


async def test_noshow_confirms_then_withdraws_and_tells_the_organizer(state):
    db, bot = Db(), Bot()
    db.mine = [session(players=3)]
    msg = await noshow_cmd("", db, state, Msg(bot=bot))
    assert db.withdrawals == [] and "Withdraw" in msg.sent[0]
    cb = Callback(press(msg), bot=bot)
    await r.confirmation(cb, db, state)
    assert db.withdrawals == [(10, 5)]
    assert cb.message.sent == [
        t("noshow_ok", "en", session=play.session_line(session()), players=2)
    ]
    assert [chat for chat, _ in bot.sent] == [1]


async def test_noshow_twice_says_nothing_to_withdraw(state):
    db = Db()
    db.mine, db.withdrawn = [session()], False
    msg = await noshow_cmd("", db, state)
    cb = Callback(press(msg))
    await r.confirmation(cb, db, state)
    assert cb.message.sent == [t("noshow_none", "en")]


async def test_noshow_inside_24_hours_warns_the_organizer_cannot_cancel_a_court(state):
    db = Db()
    db.mine = [session(day=date(2026, 12, 6), start=time(12))]  # 18 h from NOW
    msg = await noshow_cmd("", db, state)
    cb = Callback(press(msg))
    await r.confirmation(cb, db, state)
    assert cb.message.sent[0].endswith(t("noshow_late", "en"))


async def test_noshow_filters_and_picks_between_several(state):
    db = Db()
    db.mine = [session(id=10), session(id=11, day=date(2026, 12, 19))]
    several = await noshow_cmd("", db, state)
    assert [row[0].callback_data for row in several.keyboard.inline_keyboard] == [
        "noshow:10",
        "noshow:11",
    ]
    one = await noshow_cmd("19.12", db, state)
    assert press(one).startswith("confirm:")
    db.found = db.mine  # session_of looks here
    pick = Callback("noshow:10")
    await play.pick(pick, db, state)
    assert press(pick.message).startswith("confirm:")
