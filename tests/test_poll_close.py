from datetime import date, datetime, time, timedelta

import psycopg
import pytest

from badminton_bot import poll_close as pc
from badminton_bot import telegram
from badminton_bot.dates import WARSAW
from badminton_bot.i18n import t

NOW = datetime(2026, 12, 11, 18, 40, tzinfo=WARSAW)  # just past the poll's close time
CLOSE_AT = datetime(2026, 12, 11, 18, 30, tzinfo=WARSAW)


def poll(id=1, reservation_id=10, organizer_id=1, close_at=CLOSE_AT):
    return {
        "id": id,
        "reservation_id": reservation_id,
        "organizer_id": organizer_id,
        "chat_id": -100,
        "message_id": 7,
        "close_at": close_at,
        "closed_at": None,
    }


def session(players, courts=2, organizer_lang="en"):
    return {
        "id": 10,
        "organizer_id": 1,
        "organizer_name": "Anna",
        "organizer_lang": organizer_lang,
        "club_id": "958662f0-0bd2-4fdc-8bef-bb2d69761adb",
        "sport": "badminton",
        "date": date(2026, 12, 12),
        "time_start": time(19),
        "time_end": time(21),
        "courts": [f"Badminton {n + 1}" for n in range(courts)],
        "players": players,
    }


class Db:
    def __init__(self, polls, votes=None, gone=False, unknown_voters=()):
        self.polls, self.votes, self.gone = polls, votes or {}, gone
        self.unknown_voters = set(unknown_voters)
        self.registered, self.closed = [], {}

    async def due_booking_polls(self, now):
        return [p for p in self.polls if p["id"] not in self.closed and p["close_at"] <= now]

    async def session_of(self, reservation_id):
        return None if self.gone else session(len(self.registered))

    async def poll_votes(self, poll_id):
        return self.votes.get(poll_id, [])

    async def register_player(self, reservation_id, player_id):
        if player_id in self.unknown_voters:
            raise psycopg.errors.ForeignKeyViolation()
        if player_id in self.registered:  # like the real one: already signed up
            return False
        self.registered.append(player_id)
        return True

    async def close_booking_poll(self, poll_id, players):
        self.closed[poll_id] = players
        return True


def vote(voter_id, options, name=None):
    return {"voter_id": voter_id, "voter_name": name or f"V{voter_id}", "option_ids": options}


class Telegram:
    def __init__(self, monkeypatch, stop_error=None, dm_error=None, voters=0):
        self.voters = voters
        self.calls, self.stop_error, self.dm_error = [], stop_error, dm_error
        monkeypatch.setattr(pc.telegram, "call", self)

    def __call__(self, token, method, body):
        self.calls.append((method, body))
        if method == "stopPoll" and self.stop_error:
            raise self.stop_error
        if method == "sendMessage" and self.dm_error:
            raise self.dm_error
        return {"total_voter_count": self.voters}

    def dms(self):
        return [body for method, body in self.calls if method == "sendMessage"]


def test_close_is_the_cancel_deadline_minus_a_margin_longer_than_the_tick():
    deadline = datetime(2026, 12, 11, 19, 0, tzinfo=WARSAW)
    assert pc.close_at(deadline) == datetime(2026, 12, 11, 18, 30, tzinfo=WARSAW)
    assert pc.CLOSE_MARGIN > timedelta(minutes=pc.TICK_MINUTES)


def test_cancel_deadline_reads_naive_warsaw_time_and_falls_back_to_24h_before_start():
    start = datetime(2026, 12, 12, 19, 0, tzinfo=WARSAW)
    booking = {"cancel_until": "2026-12-11T19:00:00"}
    assert pc.cancel_deadline(booking, start) == datetime(2026, 12, 11, 19, 0, tzinfo=WARSAW)
    assert pc.cancel_deadline({}, start) == start - timedelta(hours=24)


def test_tally_counts_registered_players_plus_plus_one_guests():
    votes = [vote(2, [0]), vote(3, [1]), vote(4, [2])]
    assert pc.tally(votes, registered=2) == 3  # two registered, one of them brought a guest


@pytest.mark.parametrize(
    ("players", "courts", "expected"),
    [
        (4, 2, "cancel"),
        (8, 2, "fits"),
        (10, 2, "ok"),
        (11, 2, "borderline"),
        (12, 2, "book"),
        (0, 1, "cancel"),
        (1, 1, "fits"),
        (4, 1, "fits"),
        (8, 3, "cancel"),
        (9, 3, "fits"),
    ],
)
def test_verdict_follows_the_weekly_poll_thresholds(players, courts, expected):
    assert pc.verdict(courts, players) == expected


async def test_closing_registers_yes_voters_tells_the_organizer_and_closes(monkeypatch):
    tg = Telegram(monkeypatch)
    votes = {1: [vote(2, [0]), vote(3, [1]), vote(4, [2]), vote(99, [0], "Zed")]}
    db = Db([poll()], votes, unknown_voters={99})
    assert await pc.close_due(db, "token", NOW) == 1
    assert db.registered == [2, 3]  # not the "No", not the unknown voter
    assert db.closed == {1: 3}  # 2 registered + 1 guest
    assert [m for m, _ in tg.calls] == ["stopPoll", "sendMessage"]
    (dm,) = tg.dms()
    assert dm["chat_id"] == 1
    assert "Zed" in dm["text"] and "Fri 11.12 19:00" in dm["text"] and "3" in dm["text"]


async def test_a_second_run_does_nothing(monkeypatch):
    tg = Telegram(monkeypatch)
    db = Db([poll()], {1: [vote(2, [0])]})
    await pc.close_due(db, "token", NOW)
    tg.calls.clear()
    assert await pc.close_due(db, "token", NOW) == 0
    assert tg.calls == []


async def test_nothing_is_closed_before_its_time(monkeypatch):
    tg = Telegram(monkeypatch)
    db = Db([poll()])
    assert await pc.close_due(db, "token", CLOSE_AT - timedelta(minutes=1)) == 0
    assert tg.calls == [] and db.closed == {}


async def test_a_failed_dm_keeps_the_poll_open_and_the_next_run_retries(monkeypatch):
    Telegram(monkeypatch, dm_error=telegram.TelegramError("Forbidden: bot was blocked"))
    db = Db([poll()], {1: [vote(2, [0])]})
    with pytest.raises(RuntimeError):
        await pc.close_due(db, "token", NOW)
    assert db.closed == {} and db.registered == [2]
    Telegram(monkeypatch)
    assert await pc.close_due(db, "token", NOW + timedelta(minutes=20)) == 1
    assert db.closed == {1: 1}


async def test_an_already_stopped_poll_still_closes_from_the_stored_votes(monkeypatch):
    Telegram(
        monkeypatch, stop_error=telegram.TelegramError("Bad Request: poll has already been closed")
    )
    db = Db([poll()], {1: [vote(2, [0])]})
    assert await pc.close_due(db, "token", NOW) == 1
    assert db.registered == [2]


async def test_one_failing_poll_does_not_stop_the_others_but_the_run_fails(monkeypatch):
    class Flaky(Db):
        async def poll_votes(self, poll_id):
            if poll_id == 1:
                raise OSError("connection lost")
            return await super().poll_votes(poll_id)

    Telegram(monkeypatch)
    db = Flaky([poll(id=1), poll(id=2, reservation_id=11)], {2: [vote(2, [0])]})
    with pytest.raises(RuntimeError):
        await pc.close_due(db, "token", NOW)
    assert 2 in db.closed and 1 not in db.closed


async def test_a_cancelled_booking_closes_quietly(monkeypatch):
    tg = Telegram(monkeypatch)
    db = Db([poll()], gone=True)
    assert await pc.close_due(db, "token", NOW) == 1
    assert db.closed == {1: 0} and tg.dms() == []


async def test_a_dm_that_keeps_failing_is_given_up_after_a_day(monkeypatch):
    Telegram(monkeypatch, dm_error=telegram.TelegramError("Forbidden: bot was blocked"))
    db = Db([poll()], {1: [vote(2, [0])]})
    assert await pc.close_due(db, "token", NOW + timedelta(hours=25)) == 1  # no raise
    assert db.closed == {1: 1}


async def test_votes_that_never_arrived_are_reported_not_counted_as_zero(monkeypatch):
    tg = Telegram(monkeypatch, voters=7)
    db = Db([poll()])
    with pytest.raises(RuntimeError):  # so the alarm fires
        await pc.close_due(db, "token", NOW)
    (dm,) = tg.dms()
    assert "7" in dm["text"] and t("verdict_cancel", "en") not in dm["text"]
    assert 1 in db.closed  # told once, not every tick


async def test_the_skipped_voters_line_starts_on_its_own_line(monkeypatch):
    tg = Telegram(monkeypatch)
    db = Db([poll()], {1: [vote(99, [0], "Zed")]}, unknown_voters={99})
    await pc.close_due(db, "token", NOW)
    assert "\nCould not sign up: Zed." in tg.dms()[0]["text"]
