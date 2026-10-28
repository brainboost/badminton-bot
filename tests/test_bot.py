from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramBadRequest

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
        async def answer(text, model):
            return reply

        monkeypatch.setattr(bot.llm, "answer", answer)

    return install


async def test_chat_reply_markdown_becomes_html(llm_says):
    llm_says("**Groq** is fast & free")
    msg = FakeChatMessage("free LLMs?")
    await bot.chat(msg, llm_model=None)
    assert msg.replies == [("<b>Groq</b> is fast &amp; free", {})]


async def test_chat_reply_falls_back_to_raw_text(llm_says):
    llm_says("**Groq**")
    msg = FakeChatMessage("free LLMs?", reject_html=True)
    await bot.chat(msg, llm_model=None)
    assert msg.replies == [("**Groq**", {"parse_mode": None})]
