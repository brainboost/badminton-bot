import io
import json
from email.message import Message
from urllib.error import HTTPError

import pytest

from badminton_bot import telegram


def test_call_returns_result(monkeypatch):
    seen = {}

    def urlopen(req, **_):
        seen["url"], seen["body"] = req.full_url, json.loads(req.data)
        return io.BytesIO(b'{"ok": true, "result": {"message_id": 7}}')

    monkeypatch.setattr(telegram.urllib.request, "urlopen", urlopen)
    assert telegram.call("1:a", "sendPoll", {"x": 1}) == {"message_id": 7}
    assert seen["url"].endswith("/bot1:a/sendPoll")
    assert seen["body"] == {"x": 1}


def test_call_raises_with_description(monkeypatch):
    def urlopen(req, **_):
        body = b'{"ok": false, "description": "Bad Request: poll has already been closed"}'
        raise HTTPError(req.full_url, 400, "Bad Request", Message(), io.BytesIO(body))

    monkeypatch.setattr(telegram.urllib.request, "urlopen", urlopen)
    with pytest.raises(telegram.TelegramError) as err:
        telegram.call("1:a", "stopPoll", {})
    assert err.value.description == "Bad Request: poll has already been closed"
