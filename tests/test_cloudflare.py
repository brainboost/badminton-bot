import json
from pathlib import Path

import boto3
import httpx
import pytest

from badminton_bot import cloudflare
from badminton_bot.cloudflare import CloudflareError, Workers
from badminton_bot.config import Config

FIX = Path(__file__).parent / "fixtures"


def fixture(name: str) -> dict:
    return json.loads((FIX / name).read_text())


def serve(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return handler(req)

    monkeypatch.setattr(cloudflare, "_transport", httpx.MockTransport(wrapped))
    return seen


def reply(name: str):
    return lambda req: httpx.Response(200, json=fixture(name))


W = Workers("acc", "tok")


async def test_embed_documents_returns_1024_dim_vectors_in_order(monkeypatch):
    seen = serve(monkeypatch, reply("cf_embed.json"))
    vecs = await W.embed_documents(["shuttle", "net"])
    assert len(vecs) == 2 and len(vecs[0]) == 1024
    assert vecs == fixture("cf_embed.json")["result"]["data"]
    assert json.loads(seen[0].content) == {"documents": ["shuttle", "net"]}
    assert seen[0].headers["Authorization"] == "Bearer tok"
    assert "/accounts/acc/ai/run/@cf/qwen/qwen3-embedding-0.6b" in str(seen[0].url)


async def test_embed_documents_batches_by_50(monkeypatch):
    def handler(req):
        n = len(json.loads(req.content)["documents"])
        return httpx.Response(200, json={"success": True, "result": {"data": [[0.0]] * n}})

    seen = serve(monkeypatch, handler)
    vecs = await W.embed_documents([f"t{i}" for i in range(120)])
    assert len(vecs) == 120
    assert [len(json.loads(r.content)["documents"]) for r in seen] == [50, 50, 20]


TOO_BIG = {"success": False, "errors": [{"code": 3030, "message": "AiError: input too big"}]}


async def test_embed_documents_halves_the_batch_when_the_input_is_too_big(monkeypatch):
    def handler(req):
        docs = json.loads(req.content)["documents"]
        if len(docs) > 10:
            return httpx.Response(400, json=TOO_BIG)
        return httpx.Response(
            200, json={"success": True, "result": {"data": [[float(d)] for d in docs]}}
        )

    seen = serve(monkeypatch, handler)
    vecs = await W.embed_documents([str(i) for i in range(120)])
    assert vecs == [[float(i)] for i in range(120)]  # nothing lost or reordered
    sizes = [len(json.loads(r.content)["documents"]) for r in seen]
    assert sizes[:3] == [50, 25, 12]  # halves until it fits, and stays small afterwards
    assert max(sizes[3:]) == 6 and sizes.count(50) == 1


async def test_embed_documents_raises_when_a_single_text_is_too_big(monkeypatch):
    serve(monkeypatch, lambda req: httpx.Response(400, json=TOO_BIG))
    with pytest.raises(CloudflareError, match="input too big"):
        await W.embed_documents(["x" * 100_000])


async def test_embed_query_sends_instruction(monkeypatch):
    seen = serve(monkeypatch, reply("cf_embed_query.json"))
    vec = await W.embed_query("what is a fault")
    assert cloudflare.QUERY_INSTRUCTION == (
        "Given a badminton question, retrieve passages "
        "from rules, regulations and guides that answer it"
    )
    assert len(vec) == 1024
    assert json.loads(seen[0].content) == {
        "queries": ["what is a fault"],
        "instruction": cloudflare.QUERY_INSTRUCTION,
    }


async def test_rerank_aligns_by_id(monkeypatch):
    # Out-of-order ids; the 0-1 scores come straight from the API (recorded in cf_rerank.json).
    body = fixture("cf_rerank.json")
    body["result"]["response"].reverse()
    seen = serve(monkeypatch, lambda req: httpx.Response(200, json=body))
    scores = await W.rerank("service fault", ["relevant", "irrelevant"])
    assert scores[0] > 0.9 and scores[1] < 0.1
    assert all(0 < s < 1 for s in scores)
    assert json.loads(seen[0].content)["contexts"] == [{"text": "relevant"}, {"text": "irrelevant"}]


QUESTIONS = {
    "quality": {
        "type": "score",
        "instructions": "q",
        "criteria": ["No", "Partly", "Mostly", "Fully"],
    },
    "refused": {"type": "noul", "instructions": "r"},
}


async def test_score_normalises_to_unit_interval(monkeypatch):
    serve(monkeypatch, reply("cf_clef.json"))
    out = await W.score({"q": "a"}, QUESTIONS)
    raw = fixture("cf_clef.json")["result"]["answers"]["quality"]["score"]
    assert 0 <= out["quality"] <= 1
    assert out["quality"] == pytest.approx(raw / 3)


async def test_score_returns_bool_for_boolean_questions(monkeypatch):
    serve(monkeypatch, reply("cf_clef.json"))
    out = await W.score({"q": "a"}, QUESTIONS)
    assert out["refused"] is False  # fixture noul = 0.1875


async def test_chat_json_parses_content(monkeypatch):
    seen = serve(monkeypatch, reply("cf_chat.json"))
    assert await W.chat_json("sport?") == {"sport": "Badminton"}
    body = json.loads(seen[0].content)
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][0] == {"role": "system", "content": "Reply with JSON only"}
    assert body["max_tokens"] == cloudflare.CHAT_MAX_TOKENS
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


async def test_chat_json_truncated_reply_raises(monkeypatch):
    data = fixture("cf_chat.json")
    data["result"]["choices"][0]["finish_reason"] = "length"
    serve(monkeypatch, lambda req: httpx.Response(200, json=data))
    with pytest.raises(CloudflareError, match="max_tokens"):
        await W.chat_json("sport?")


async def test_success_false_raises(monkeypatch):
    serve(monkeypatch, lambda req: httpx.Response(200, json={"success": False, "errors": ["x"]}))
    with pytest.raises(CloudflareError):
        await W.embed_query("q")


async def test_http_error_raises(monkeypatch):
    serve(monkeypatch, lambda req: httpx.Response(500, text="boom"))
    with pytest.raises(CloudflareError):
        await W.embed_query("q")


async def test_http_error_carries_the_response_body(monkeypatch):
    body = {"success": False, "errors": [{"code": 5006, "message": "too many tokens in request"}]}
    serve(monkeypatch, lambda req: httpx.Response(400, json=body))
    with pytest.raises(CloudflareError, match="too many tokens in request"):
        await W.embed_documents(["a", "b"])


def test_workers_none_without_credentials():
    assert cloudflare.workers(Config("b", "w", "d", "t")) is None
    assert cloudflare.workers(Config("b", "w", "d", "t", cloudflare_account_id="a")) is None
    cfg = Config("b", "w", "d", "t", cloudflare_account_id="a", cloudflare_api_token="k")
    assert cloudflare.workers(cfg) == Workers("a", "k")


@pytest.mark.live
async def test_live_models_respond():
    ssm = boto3.Session(profile_name="bboost", region_name="eu-central-1").client("ssm")

    def get(name: str) -> str:
        return ssm.get_parameter(Name=f"/badminton-bot/{name}", WithDecryption=True)["Parameter"][
            "Value"
        ]

    w = Workers(get("cloudflare_account_id"), get("cloudflare_api_token"))
    assert len(await w.embed_documents(["shuttle"])) == 1
    assert len(await w.embed_query("service fault")) == 1024
    assert len(await w.rerank("service fault", ["a", "b"])) == 2
    out = await w.score({"a": "b"}, QUESTIONS)
    assert 0 <= out["quality"] <= 1 and isinstance(out["refused"], bool)
    assert isinstance(await w.chat_json('Reply {"ok": true}'), dict)


QUOTA = {"success": False, "errors": [{"code": 4006, "message": "daily allocation used up"}]}
OK = {"success": True, "result": {"data": [[0.0]]}}


@pytest.fixture(autouse=True)
def _fresh_quota_state():
    cloudflare._exhausted.clear()
    yield
    cloudflare._exhausted.clear()


def by_account(statuses: dict[str, tuple[int, dict]]):
    def handler(req):
        account = str(req.url).split("/accounts/")[1].split("/")[0]
        status, body = statuses[account]
        return httpx.Response(status, json=body)

    return handler


async def test_switches_to_the_fallback_account_when_the_daily_quota_is_gone(monkeypatch):
    seen = serve(monkeypatch, by_account({"a": (429, QUOTA), "b": (200, OK)}))
    w = Workers("a", "ta", fallbacks=(("b", "tb"),))
    assert await w.embed_query("q") == [0.0]
    assert [r.headers["Authorization"] for r in seen] == ["Bearer ta", "Bearer tb"]
    await w.embed_query("q")  # the empty account is remembered for the day, not retried
    assert [r.headers["Authorization"] for r in seen[2:]] == ["Bearer tb"]


async def test_capacity_errors_do_not_switch_accounts(monkeypatch):
    busy = {
        "success": False,
        "errors": [{"code": 3040, "message": "Capacity temporarily exceeded"}],
    }
    seen = serve(monkeypatch, by_account({"a": (429, busy), "b": (200, OK)}))
    with pytest.raises(CloudflareError) as e:
        await Workers("a", "ta", fallbacks=(("b", "tb"),)).embed_query("q")
    assert not isinstance(e.value, cloudflare.QuotaExceeded) and len(seen) == 1


async def test_quota_error_when_every_account_is_empty(monkeypatch):
    serve(monkeypatch, by_account({"a": (429, QUOTA), "b": (429, QUOTA)}))
    w = Workers("a", "ta", fallbacks=(("b", "tb"),))
    with pytest.raises(cloudflare.QuotaExceeded):
        await w.embed_query("q")
    with pytest.raises(cloudflare.QuotaExceeded):  # no HTTP calls left to make
        await w.embed_query("q")
