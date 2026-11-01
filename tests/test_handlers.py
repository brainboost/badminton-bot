from datetime import UTC, date, datetime, timedelta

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
    monkeypatch.setattr(handlers.config, "load", lambda: config.Config("t", "s3cret", "", ""))
    calls = []

    class FakeLambda:
        def invoke(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(handlers.boto3, "client", lambda service: FakeLambda())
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
