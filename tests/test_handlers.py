import dataclasses
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from badminton_bot import config, handlers
from badminton_bot.telegram import TelegramError


async def _noop():
    pass


class FakeDb:
    def __init__(self):
        self.upserts, self.closed = [], False
        self.polls = []  # weekly_polls rows

    async def weekly_poll_exists(self, poll_id, slot):
        return any(r["poll_id"] == poll_id and r["slot_date"] == slot for r in self.polls)

    async def add_weekly_poll(self, poll_id, slot, chat_id, message_id):
        self.polls.append(
            {
                "id": len(self.polls) + 1,
                "poll_id": poll_id,
                "slot_date": slot,
                "chat_id": chat_id,
                "message_id": message_id,
                "players": None,
                "closed": False,
                "closed_at": None,
            }
        )

    async def weekly_poll(self, poll_id, slot):
        return next(
            (r for r in self.polls if r["poll_id"] == poll_id and r["slot_date"] == slot), None
        )

    async def close_weekly_poll(self, row_id, players):
        row = self.polls[row_id - 1]
        row["closed"], row["players"], row["closed_at"] = True, players, datetime.now(UTC)

    async def upsert_schedule(self, rows):
        self.upserts.append(rows)

    async def delete_past_schedule(self, today):
        pass

    async def delete_old_activity(self, before):
        self.activity_before = before

    async def delete_old_rag_evals(self, before):
        self.rag_evals_before = before

    async def close(self):
        self.closed = True


@pytest.fixture
def fake_db(monkeypatch):
    db = FakeDb()

    async def connect(url):
        assert url == "postgresql://x"
        return db

    monkeypatch.setattr(handlers.Db, "connect", staticmethod(connect))
    monkeypatch.setattr(
        handlers.config, "load", lambda: config.Config("t", "s", "postgresql://x", "")
    )
    monkeypatch.setattr(handlers.dates, "today", lambda: date(2026, 10, 8))
    return db


def test_refresh_writes_eight_days(fake_db, monkeypatch, schedule_response):
    async def fetch(day):
        return schedule_response

    monkeypatch.setattr(handlers.twojtenis, "schedule_fetcher", lambda club_id: fetch)
    monkeypatch.setattr(handlers.schedule.asyncio, "sleep", lambda _: _noop())
    handlers.refresh({}, None)
    assert len(fake_db.upserts) == 8
    assert fake_db.closed
    age = datetime.now(UTC) - fake_db.activity_before
    assert timedelta(days=30) <= age < timedelta(days=30, minutes=1)


def test_refresh_deletes_old_rag_evals(fake_db, monkeypatch, schedule_response):
    async def fetch(day):
        return schedule_response

    monkeypatch.setattr(handlers.twojtenis, "schedule_fetcher", lambda club_id: fetch)
    monkeypatch.setattr(handlers.schedule.asyncio, "sleep", lambda _: _noop())
    handlers.refresh({}, None)
    age = datetime.now(UTC) - fake_db.rag_evals_before
    assert timedelta(days=90) <= age < timedelta(days=90, minutes=1)


def test_refresh_failure_closes_db_and_raises(fake_db, monkeypatch):
    async def fetch(day):
        raise RuntimeError("TwojTenis down")

    monkeypatch.setattr(handlers.twojtenis, "schedule_fetcher", lambda club_id: fetch)
    with pytest.raises(RuntimeError):
        handlers.refresh({}, None)
    assert fake_db.closed


@pytest.fixture
def webhook_env(monkeypatch):
    monkeypatch.setenv("WORKER_FUNCTION", "worker-fn")
    monkeypatch.setattr(handlers.config, "load", lambda: config.Config("42:tok", "s3cret", "", ""))
    calls = []

    class FakeLambda:
        def invoke(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(handlers.boto3, "client", lambda service: FakeLambda())
    monkeypatch.setattr(handlers, "acknowledge", lambda token, update: None)
    return calls


def test_webhook_rejects_wrong_secret(webhook_env):
    event = {"headers": {"x-telegram-bot-api-secret-token": "nope"}, "body": "{}"}
    assert handlers.webhook(event, None) == {"statusCode": 401}
    assert handlers.webhook({"body": "{}"}, None) == {"statusCode": 401}
    assert webhook_env == []


def test_webhook_hands_update_to_worker(webhook_env):
    event = {"headers": {"x-telegram-bot-api-secret-token": "s3cret"}, "body": '{"update_id": 1}'}
    assert handlers.webhook(event, None) == {"statusCode": 200}
    assert webhook_env == [
        {"FunctionName": "worker-fn", "InvocationType": "Event", "Payload": b'{"update_id": 1}'}
    ]


def _upd(text="hi", chat="private", reply_from=None):
    msg = {"message_id": 9, "chat": {"id": 3, "type": chat}, "text": text}
    if reply_from:
        msg["reply_to_message"] = {"from": {"id": reply_from}}
    return {"update_id": 1, "message": msg}


@pytest.mark.parametrize(
    ("update", "acked"),
    [
        (_upd(), True),
        (_upd("/show"), False),
        (_upd(chat="group"), False),
        (_upd(chat="group", reply_from=42), True),
        (_upd(chat="group", reply_from=7), False),
        ({"update_id": 1, "callback_query": {}}, False),
    ],
)
def test_acknowledge_only_messages_the_bot_answers(monkeypatch, update, acked):
    sent = []
    monkeypatch.setattr(
        handlers.urllib.request,
        "urlopen",
        lambda req, timeout: (
            sent.append((req.full_url, json.loads(req.data))) or NS(close=lambda: None)
        ),
    )
    handlers.acknowledge("42:tok", update)
    if not acked:
        assert sent == []
        return
    assert sent == [
        (
            "https://api.telegram.org/bot42:tok/setMessageReaction",
            {"chat_id": 3, "message_id": 9, "reaction": [{"type": "emoji", "emoji": "👀"}]},
        ),
        ("https://api.telegram.org/bot42:tok/sendChatAction", {"chat_id": 3, "action": "typing"}),
    ]


def test_acknowledge_failure_is_swallowed(monkeypatch):
    def boom(req, timeout):
        raise OSError("telegram down")

    monkeypatch.setattr(handlers.urllib.request, "urlopen", boom)
    handlers.acknowledge("42:tok", _upd())  # no exception


SLOT = date(2026, 12, 5)
T = handlers.polls.TEMPLATES["sat-badminton"]


class FakeTelegram:
    """Records Bot API calls; `errors` maps a method (or (method, chat_id)) to an exception."""

    def __init__(self):
        self.calls, self.errors = [], {}
        self.results = {
            "sendPoll": {"message_id": 42},
            "stopPoll": {"options": [{"voter_count": n} for n in (7, 1, 3)]},
        }

    def __call__(self, token, method, body):
        self.calls.append((method, body))
        if exc := self.errors.get((method, body.get("chat_id"))) or self.errors.get(method):
            raise exc
        return self.results.get(method, {})

    def methods(self):
        return [m for m, _ in self.calls]

    def dms(self):
        return [(b["chat_id"], b["text"]) for m, b in self.calls if m == "sendMessage"]


@pytest.fixture
def poll_env(fake_db, monkeypatch):
    monkeypatch.setattr(
        handlers.config,
        "load",
        lambda: config.Config(
            "t", "s", "postgresql://x", "", poll_chat_id=-100, admin_ids=frozenset({1, 2})
        ),
    )
    monkeypatch.setattr(handlers.polls, "slot_date", lambda t, now: SLOT)
    tg = FakeTelegram()
    monkeypatch.setattr(handlers.telegram, "call", tg)
    return fake_db, tg


def _open_poll(db, slot=SLOT):
    db.polls.append(
        {
            "id": len(db.polls) + 1,
            "poll_id": "sat-badminton",
            "slot_date": slot,
            "chat_id": -100,
            "message_id": 42,
            "players": None,
            "closed": False,
            "closed_at": None,
        }
    )


def test_poll_post_sends_and_stores_without_pin(poll_env):
    db, tg = poll_env
    handlers.poll_post({"poll": "sat-badminton"}, None)
    assert tg.methods() == ["sendPoll"]
    assert tg.calls[0][1]["chat_id"] == -100
    assert [(r["chat_id"], r["message_id"], r["slot_date"]) for r in db.polls] == [(-100, 42, SLOT)]
    assert db.closed


def test_poll_post_pins_when_enabled(poll_env, monkeypatch):
    db, tg = poll_env
    monkeypatch.setitem(handlers.polls.TEMPLATES, "sat-badminton", dataclasses.replace(T, pin=True))
    handlers.poll_post({"poll": "sat-badminton"}, None)
    assert tg.methods() == ["sendPoll", "pinChatMessage"]
    assert tg.calls[1][1] == {"chat_id": -100, "message_id": 42, "disable_notification": False}


def test_poll_post_twice_posts_once(poll_env):
    db, tg = poll_env
    handlers.poll_post({"poll": "sat-badminton"}, None)
    handlers.poll_post({"poll": "sat-badminton"}, None)
    assert tg.methods() == ["sendPoll"]
    assert len(db.polls) == 1


def test_poll_post_pin_failure_still_stores_and_warns_admins(poll_env, monkeypatch):
    db, tg = poll_env
    monkeypatch.setitem(handlers.polls.TEMPLATES, "sat-badminton", dataclasses.replace(T, pin=True))
    tg.errors["pinChatMessage"] = TelegramError("not enough rights to pin a message")
    handlers.poll_post({"poll": "sat-badminton"}, None)
    assert len(db.polls) == 1
    assert sorted(chat for chat, _ in tg.dms()) == [1, 2]


def test_poll_close_tallies_and_notifies(poll_env):
    db, tg = poll_env
    _open_poll(db)
    handlers.poll_close({"poll": "sat-badminton"}, None)
    assert tg.calls[0] == ("stopPoll", {"chat_id": -100, "message_id": 42})
    assert sorted(chat for chat, _ in tg.dms()) == [1, 2]
    assert all("9 players" in text for _, text in tg.dms())
    assert (db.polls[0]["closed"], db.polls[0]["players"]) == (True, 9)
    assert db.closed


def test_poll_close_twice_is_noop(poll_env):
    db, tg = poll_env
    _open_poll(db)
    handlers.poll_close({"poll": "sat-badminton"}, None)
    tg.calls.clear()
    handlers.poll_close({"poll": "sat-badminton"}, None)  # row exists and is closed: duplicate fire
    assert tg.calls == []
    assert db.closed


def test_poll_close_with_no_poll_recorded_alerts_admins_and_raises(poll_env):
    db, tg = poll_env  # the Sunday post never happened
    with pytest.raises(RuntimeError, match="no poll"):
        handlers.poll_close({"poll": "sat-badminton"}, None)
    assert tg.methods() == ["sendMessage", "sendMessage"]
    assert all("05.12" in text for _, text in tg.dms())
    assert db.closed


@pytest.mark.parametrize(
    "description",
    ["Bad Request: poll has already been closed", "Bad Request: Poll has already closed"],
)
def test_poll_close_already_closed_poll(poll_env, description):
    db, tg = poll_env
    _open_poll(db)
    tg.errors["stopPoll"] = TelegramError(description)
    handlers.poll_close({"poll": "sat-badminton"}, None)
    assert sorted(chat for chat, _ in tg.dms()) == [1, 2]
    assert all("no tally" in text for _, text in tg.dms())
    assert (db.polls[0]["closed"], db.polls[0]["players"]) == (True, None)


def test_poll_close_other_telegram_error_raises(poll_env):
    db, tg = poll_env
    _open_poll(db)
    tg.errors["stopPoll"] = TelegramError("Bad Request: chat not found")
    with pytest.raises(TelegramError):
        handlers.poll_close({"poll": "sat-badminton"}, None)
    assert not db.polls[0]["closed"]
    assert db.closed


def test_failed_dm_does_not_stop_other_admins(poll_env):
    db, tg = poll_env
    _open_poll(db)
    tg.errors[("sendMessage", 1)] = TelegramError("Forbidden: bot can't initiate conversation")
    handlers.poll_close({"poll": "sat-badminton"}, None)
    assert [chat for chat, _ in tg.dms()] == [1, 2]  # both were tried
    assert db.polls[0]["closed"]


def test_network_error_on_one_dm_does_not_stop_other_admins(poll_env):
    db, tg = poll_env
    _open_poll(db)
    tg.errors[("sendMessage", 1)] = TimeoutError("timed out")
    handlers.poll_close({"poll": "sat-badminton"}, None)
    assert [chat for chat, _ in tg.dms()] == [1, 2]
    assert db.polls[0]["closed"]


def test_no_admin_reached_closes_the_row_then_raises(poll_env):
    db, tg = poll_env
    _open_poll(db)
    tg.errors["sendMessage"] = TelegramError("Forbidden: bot can't initiate conversation")
    with pytest.raises(RuntimeError, match="no admin") as err:
        handlers.poll_close({"poll": "sat-badminton"}, None)
    assert "9 players" in str(err.value)  # the tally survives in the error line
    assert (db.polls[0]["closed"], db.polls[0]["players"]) == (True, 9)


def test_poll_close_saves_the_tally_before_any_dm(poll_env):
    db, tg = poll_env
    _open_poll(db)
    tg.errors["sendMessage"] = RuntimeError("boom")  # not a Telegram or network error
    with pytest.raises(RuntimeError, match="boom"):
        handlers.poll_close({"poll": "sat-badminton"}, None)
    assert (db.polls[0]["closed"], db.polls[0]["players"]) == (True, 9)


@pytest.mark.parametrize(
    "failure",
    [TelegramError("Bad Request: message to stop not found"), TimeoutError("timed out")],
)
def test_poll_close_stop_failure_tells_admins_then_raises(poll_env, failure):
    db, tg = poll_env
    _open_poll(db)
    tg.errors["stopPoll"] = failure
    with pytest.raises(type(failure)):
        handlers.poll_close({"poll": "sat-badminton"}, None)
    assert sorted(chat for chat, _ in tg.dms()) == [1, 2]
    assert all("by hand" in text for _, text in tg.dms())
    assert not db.polls[0]["closed"]  # still open: a manual rerun can succeed


def test_poll_close_unknown_counts_are_not_a_zero_tally(poll_env):
    db, tg = poll_env
    _open_poll(db)
    tg.results["stopPoll"] = {
        "options": [{"voter_count": 0}, {"voter_count": 0}, {"voter_count": 0}],
        "total_voter_count": 5,
    }
    with pytest.raises(RuntimeError, match="per-option"):
        handlers.poll_close({"poll": "sat-badminton"}, None)
    assert all("by hand" in text and "cancel" not in text for _, text in tg.dms())
    assert (db.polls[0]["closed"], db.polls[0]["players"]) == (True, None)


def test_poll_close_real_zero_votes_is_a_zero_tally(poll_env):
    db, tg = poll_env
    _open_poll(db)
    tg.results["stopPoll"] = {
        "options": [{"voter_count": 0}, {"voter_count": 0}, {"voter_count": 0}],
        "total_voter_count": 0,
    }
    handlers.poll_close({"poll": "sat-badminton"}, None)
    assert all("only 0 players" in text for _, text in tg.dms())
    assert (db.polls[0]["closed"], db.polls[0]["players"]) == (True, 0)


def test_poll_close_ignores_a_stale_open_row_from_another_week(poll_env):
    db, tg = poll_env
    _open_poll(db, slot=SLOT - timedelta(days=7))  # last week's poll was never closed
    with pytest.raises(RuntimeError, match="no poll"):  # this week's was never posted
        handlers.poll_close({"poll": "sat-badminton"}, None)
    assert "stopPoll" not in tg.methods()
    assert not db.polls[0]["closed"]


def test_poll_post_records_the_row_before_the_pin(poll_env, monkeypatch):
    db, tg = poll_env
    monkeypatch.setitem(handlers.polls.TEMPLATES, "sat-badminton", dataclasses.replace(T, pin=True))
    tg.errors["pinChatMessage"] = RuntimeError("boom")  # unexpected, not handled
    with pytest.raises(RuntimeError, match="boom"):
        handlers.poll_post({"poll": "sat-badminton"}, None)
    assert len(db.polls) == 1  # a rerun must not post a second poll


def test_poll_post_pin_network_error_still_stores_and_warns(poll_env, monkeypatch):
    db, tg = poll_env
    monkeypatch.setitem(handlers.polls.TEMPLATES, "sat-badminton", dataclasses.replace(T, pin=True))
    tg.errors["pinChatMessage"] = TimeoutError("timed out")
    handlers.poll_post({"poll": "sat-badminton"}, None)  # no exception
    assert len(db.polls) == 1
    assert sorted(chat for chat, _ in tg.dms()) == [1, 2]


def test_poll_post_send_failure_stores_nothing(poll_env):
    db, tg = poll_env
    tg.errors["sendPoll"] = TelegramError("Bad Request: chat not found")
    with pytest.raises(TelegramError):
        handlers.poll_post({"poll": "sat-badminton"}, None)
    assert db.polls == []


def test_unknown_poll_id_raises(poll_env):
    with pytest.raises(KeyError):
        handlers.poll_post({"poll": "nope"}, None)


def test_poll_post_without_chat_id_raises(poll_env, monkeypatch):
    db, tg = poll_env
    monkeypatch.setattr(
        handlers.config, "load", lambda: config.Config("t", "s", "postgresql://x", "")
    )
    with pytest.raises(ValueError, match="poll_chat_id"):
        handlers.poll_post({"poll": "sat-badminton"}, None)
    assert tg.calls == []


def test_booking_polls_close_hands_the_bot_token_and_now_to_the_job(poll_env, monkeypatch):
    seen = []

    async def fake_close_due(db, token, at):
        seen.append((db, token, at.tzinfo is not None))
        return 2

    monkeypatch.setattr(handlers, "close_due", fake_close_due)
    handlers.booking_polls_close({}, None)
    assert seen == [(poll_env[0], "t", True)]
