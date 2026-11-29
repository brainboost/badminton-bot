from badminton_bot import db as db_mod
from badminton_bot.db import Db, PerCallDb


class FakeConn:
    def __init__(self, log):
        self.log = log
        self.id = log.count("open")
        log.append("open")

    async def document_exists(self, sha):
        self.log.append(f"exists {self.id}")
        return True

    async def close(self):
        self.log.append(f"close {self.id}")


async def test_each_call_gets_its_own_connection_that_is_closed_after(monkeypatch):
    log: list[str] = []

    async def connect(url):
        assert url == "postgres://x"
        return FakeConn(log)

    monkeypatch.setattr(Db, "connect", connect)
    db = PerCallDb("postgres://x")
    assert await db.document_exists("a") is True
    assert await db.document_exists("b") is True
    assert log == ["open", "exists 0", "close 0", "open", "exists 1", "close 1"]


async def test_connection_is_closed_when_the_call_fails(monkeypatch):
    log: list[str] = []

    class Broken(FakeConn):
        async def document_exists(self, sha):
            raise OSError("SSL connection has been closed unexpectedly")

    async def connect(url):
        return Broken(log)

    monkeypatch.setattr(Db, "connect", connect)
    try:
        await PerCallDb("u").document_exists("a")
    except OSError:
        pass
    assert log == ["open", "close 0"]


def test_module_exports():
    assert db_mod.PerCallDb is PerCallDb
