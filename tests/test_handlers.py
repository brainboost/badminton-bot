import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from badminton_bot import config, handlers


async def _noop():
    pass


class FakeDb:
    def __init__(self):
        self.upserts, self.closed = [], False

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

    monkeypatch.setattr(handlers.twojtenis, "schedule_fetcher", lambda: fetch)
    monkeypatch.setattr(handlers.schedule.asyncio, "sleep", lambda _: _noop())
    handlers.refresh({}, None)
    assert len(fake_db.upserts) == 8
    assert fake_db.closed
    age = datetime.now(UTC) - fake_db.activity_before
    assert timedelta(days=30) <= age < timedelta(days=30, minutes=1)


def test_refresh_deletes_old_rag_evals(fake_db, monkeypatch, schedule_response):
    async def fetch(day):
        return schedule_response

    monkeypatch.setattr(handlers.twojtenis, "schedule_fetcher", lambda: fetch)
    monkeypatch.setattr(handlers.schedule.asyncio, "sleep", lambda _: _noop())
    handlers.refresh({}, None)
    age = datetime.now(UTC) - fake_db.rag_evals_before
    assert timedelta(days=90) <= age < timedelta(days=90, minutes=1)


def test_refresh_failure_closes_db_and_raises(fake_db, monkeypatch):
    async def fetch(day):
        raise RuntimeError("TwojTenis down")

    monkeypatch.setattr(handlers.twojtenis, "schedule_fetcher", lambda: fetch)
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
