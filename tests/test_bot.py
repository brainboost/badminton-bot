from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramBadRequest
from pydantic_ai.exceptions import FallbackExceptionGroup

from badminton_bot import bot

ME = NS(id=42, username="blonia_bot")


async def _me():
    return ME


def message(text, chat="group", reply_from=None):
    reply = NS(from_user=NS(id=reply_from)) if reply_from else None
    return NS(text=text, chat=NS(type=chat), bot=NS(me=_me), reply_to_message=reply)


@pytest.mark.parametrize(
    ("msg", "expected"),
    [
        (message("hi", chat="private"), "hi"),
        (message("chatting among ourselves"), None),
        (message("@blonia_bot best grip?"), "best grip?"),
        (message("and smash?", reply_from=42), "and smash?"),
        (message("and smash?", reply_from=7), None),
    ],
)
async def test_question_only_when_addressed(msg, expected):
    assert await bot.question(msg) == expected


class FakeChatMessage:
    def __init__(self, text, reject_html=False):
        self.text, self.reject_html, self.replies = text, reject_html, []
        self.chat = NS(type="private", id=1)
        self.from_user = NS(language_code="en")
        self.bot = None

    async def reply(self, text, **kwargs):
        if self.reject_html and "parse_mode" not in kwargs:
            raise TelegramBadRequest(method=None, message="can't parse entities")
        self.replies.append((text, kwargs))

    async def answer(self, text, **kwargs):
        self.replies.append((text, kwargs))


class FakeDb:
    def __init__(self):
        self.added, self.upserted, self.closed = [], [], False

    async def upsert_user(self, **row):
        self.upserted.append(row)
        return {**row, "memory_consent": True}

    async def activity(self, user_id, chat_id, kind, *, since=None, limit=5):
        return []

    async def booking_summary(self, user_id):
        return None

    async def add_activity(self, user_id, chat_id, kind, content, reply=None):
        self.added.append((user_id, chat_id, kind, content, reply))

    async def close(self):
        self.closed = True


USER = {"id": 5, "memory_consent": True, "preferred_name": None, "level": None}


@pytest.fixture
def llm_says(monkeypatch):
    class NoTyping:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            pass

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr(bot, "ChatActionSender", NS(typing=NoTyping))

    def install(reply):
        async def answer(text, model, deps, now):
            if isinstance(reply, BaseException):
                raise reply
            return reply

        monkeypatch.setattr(bot.llm, "answer", answer)

    return install


async def test_chat_reply_markdown_becomes_html(llm_says):
    llm_says("**Groq** is fast & free")
    msg = FakeChatMessage("free LLMs?")
    await bot.chat(msg, llm_model=None, db=FakeDb(), user=USER)
    assert msg.replies == [("<b>Groq</b> is fast &amp; free", {})]


async def test_chat_reply_falls_back_to_raw_text(llm_says):
    llm_says("**Groq**")
    msg = FakeChatMessage("free LLMs?", reject_html=True)
    await bot.chat(msg, llm_model=None, db=FakeDb(), user=USER)
    assert msg.replies == [("**Groq**", {"parse_mode": None})]


async def test_chat_saves_the_turn_after_the_reply(llm_says):
    llm_says("**Groq**")
    db, msg = FakeDb(), FakeChatMessage("free LLMs?")
    await bot.chat(msg, llm_model=None, db=db, user=USER)
    assert msg.replies and db.added == [(5, 1, "chat", "free LLMs?", "**Groq**")]


async def test_chat_answers_when_history_fails_to_load(llm_says, monkeypatch):
    llm_says("ok")

    async def broken(*args):
        raise OSError("Neon down")

    monkeypatch.setattr(bot.history, "load", broken)
    msg = FakeChatMessage("hi")
    await bot.chat(msg, llm_model=None, db=FakeDb(), user=USER)
    assert msg.replies == [("ok", {})]


async def test_llm_failure_saves_nothing(llm_says):
    llm_says(FallbackExceptionGroup("all failed", [ValueError("429")]))
    db, msg = FakeDb(), FakeChatMessage("hi")
    await bot.chat(msg, llm_model=None, db=db, user=USER)
    assert db.added == [] and "AI providers" in msg.replies[0][0]


async def test_db_middleware_upserts_user_and_closes(monkeypatch):
    db = FakeDb()

    async def connect(url):
        assert url == "postgresql://x"
        return db

    monkeypatch.setattr(bot.Db, "connect", staticmethod(connect))
    seen = {}

    async def handler(event, data):
        seen.update(data)

    tg_user = NS(id=5, username="ola", full_name="Ola K", language_code="pl")
    data = {
        "database_url": "postgresql://x",
        "event_from_user": tg_user,
        "event_chat": NS(id=99, type="group"),
    }
    await bot.DbMiddleware()(handler, None, data)
    assert db.upserted == [
        {"id": 5, "chat_id": None, "user_name": "ola", "full_name": "Ola K", "lang": "pl"}
    ]
    assert seen["db"] is db and seen["user"]["id"] == 5 and db.closed


async def test_command_log_saves_the_command_line():
    db = FakeDb()

    async def handler(event, data):
        return "handled"

    message = NS(text="/show jutro", chat=NS(id=3))
    out = await bot.CommandLog()(handler, message, {"db": db, "user": USER})
    assert out == "handled"
    assert db.added == [(5, 3, "command", "/show jutro", None)]
