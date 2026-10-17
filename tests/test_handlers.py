from datetime import date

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
        handlers.config, "load", lambda: config.Config("t", "s", "postgresql://x", "", "")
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


def test_refresh_failure_closes_db_and_raises(fake_db, monkeypatch):
    async def fetch(day):
        raise RuntimeError("TwojTenis down")

    monkeypatch.setattr(handlers.twojtenis, "schedule_fetcher", lambda: fetch)
    with pytest.raises(RuntimeError):
        handlers.refresh({}, None)
    assert fake_db.closed
