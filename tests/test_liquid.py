import json

import httpx
import pytest

from badminton_bot import liquid
from badminton_bot.config import Config
from badminton_bot.liquid import Liquid, LiquidError


def serve(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return handler(req)

    monkeypatch.setattr(liquid, "_transport", httpx.MockTransport(wrapped))
    return seen


def answer(p: float) -> httpx.Response:
    return httpx.Response(200, json={"answers": {"relevant": {"type": "noul", "noul": p}}})


async def test_rerank_scores_each_passage_in_order(monkeypatch):
    by_text = {"a": 0.1, "b": 0.9, "c": 0.5}
    seen = serve(
        monkeypatch, lambda req: answer(by_text[json.loads(req.content)["state"]["passage"]])
    )
    assert await Liquid("key").rerank("q", ["a", "b", "c"]) == [0.1, 0.9, 0.5]
    body = json.loads(seen[0].content)
    assert body["model"] == "d1.2-ultra" and body["state"]["query"] == "q"
    assert seen[0].headers["Authorization"] == "Bearer key"


async def test_rerank_retries_a_busy_answer(monkeypatch):
    monkeypatch.setattr(liquid.asyncio, "sleep", lambda s: _noop())
    replies = iter([httpx.Response(429, text="slow down"), answer(0.7)])
    serve(monkeypatch, lambda req: next(replies))
    assert await Liquid("k").rerank("q", ["a"]) == [0.7]


async def _noop():
    return None


async def test_rerank_raises_on_error_status(monkeypatch):
    serve(monkeypatch, lambda req: httpx.Response(401, text="bad key"))
    with pytest.raises(LiquidError, match="401"):
        await Liquid("k").rerank("q", ["a"])


def test_reranker_needs_a_key():
    assert liquid.reranker(Config("b", "w", "d", "t")) is None
    assert liquid.reranker(Config("b", "w", "d", "t", liquid_api_key="k")) == Liquid("k")
