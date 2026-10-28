from types import SimpleNamespace as NS

import pytest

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
