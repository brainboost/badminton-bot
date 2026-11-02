import json

import httpx
import pytest

from badminton_bot import deepseek
from badminton_bot.deepseek import DeepSeek, DeepSeekError


def serve(monkeypatch, response: httpx.Response) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return response

    monkeypatch.setattr(deepseek, "_transport", httpx.MockTransport(handler))
    return seen


def completion(content: str, finish: str = "stop") -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"message": {"content": content}, "finish_reason": finish}]}
    )


async def test_chat_json_sends_json_mode_without_thinking(monkeypatch):
    seen = serve(monkeypatch, completion('{"kind": "structured"}'))
    assert await DeepSeek("k", "deepseek-v4-pro").chat_json("classify") == {"kind": "structured"}
    (req,) = seen
    body = json.loads(req.content)
    assert req.headers["Authorization"] == "Bearer k"
    assert body["model"] == "deepseek-v4-pro" and body["thinking"] == {"type": "disabled"}
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][-1] == {"role": "user", "content": "classify"}


async def test_chat_json_errors(monkeypatch):
    serve(monkeypatch, completion("{", finish="length"))
    with pytest.raises(DeepSeekError, match="max_tokens"):
        await DeepSeek("k").chat_json("p")
    serve(monkeypatch, httpx.Response(401, json={"error": "bad key"}))
    with pytest.raises(DeepSeekError, match="401"):
        await DeepSeek("k").chat_json("p")


def test_key_not_in_repr():
    assert "secret" not in repr(DeepSeek("secret"))
