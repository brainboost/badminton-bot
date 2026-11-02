import asyncio
import json
import time
from datetime import UTC, datetime

import pytest
from freellmpool import AllProvidersExhausted, NoProvidersConfigured, Reply
from pydantic_ai import Agent
from pydantic_ai.exceptions import FallbackExceptionGroup, ModelHTTPError
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import FunctionModel

from badminton_bot import llm
from badminton_bot.history import UserContext
from badminton_bot.rag import evals

NOW = datetime(2026, 10, 28, 8, 30, tzinfo=UTC)  # 09:30 Warsaw


class FakeDb:
    def __init__(self):
        self.updates = []

    async def update_user(self, user_id, **fields):
        self.updates.append((user_id, fields))


def deps(ctx=None, db=None):
    return llm.ChatDeps(ctx=ctx or UserContext.empty(), db=db or FakeDb(), user_id=7)


def consenting(**kw):
    return UserContext(consent=True, **kw)


def down(messages, info):
    raise ModelHTTPError(status_code=429, model_name="down")


def up(messages, info):
    return ModelResponse(parts=[TextPart("Feather shuttles.")])


async def test_answer_falls_through_to_next_model():
    model = FallbackModel(FunctionModel(down), FunctionModel(up))
    assert (await llm.answer("Which shuttles?", model, deps(), NOW)).text == "Feather shuttles."


async def test_answer_raises_when_all_models_fail():
    with pytest.raises(FallbackExceptionGroup):
        await llm.answer("Which shuttles?", FallbackModel(FunctionModel(down)), deps(), NOW)


def test_model_chain():
    assert len(llm.model("").models) == 1  # no OpenRouter key: freellmpool only
    assert len(llm.model("key").models) == len(llm.OPENROUTER_MODELS) + 1


class FakePool:
    def __init__(self, result):
        # A list scripts one reply per call.
        self.results = list(result) if isinstance(result, list) else None
        self.result, self.chats, self.kwargs = result, [], []

    def __call__(self, pool):  # stands in for the AsyncPool class
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def achat(self, chat, **kwargs):
        self.chats.append(chat)
        self.kwargs.append(kwargs)
        result = self.results.pop(0) if self.results is not None else self.result
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def fake_pool(monkeypatch):
    def install(result):
        pool = FakePool(result)
        monkeypatch.setattr(llm, "AsyncPool", pool)
        monkeypatch.setattr(llm, "_pool", lambda: None)
        return pool

    return install


async def test_freellmpool_gets_instructions_and_question(fake_pool):
    pool = fake_pool(Reply(text="13.4 m.", provider_id="pollinations", model="fast", raw={}))
    assert (await llm.answer("Court length?", llm.model(""), deps(), NOW)).text == "13.4 m."
    system, user = pool.chats[0]
    assert system["role"] == "system" and "badminton" in system["content"]
    assert user == {"role": "user", "content": "[2026-10-28 09:30] Court length?"}


async def test_freellmpool_exhausted_is_a_model_failure(fake_pool):
    fake_pool(AllProvidersExhausted([("pollinations/fast", "429")]))
    with pytest.raises(FallbackExceptionGroup):
        await llm.answer("Court length?", llm.model(""), deps(), NOW)


def pool_reply(text="", tool_calls=None):
    message = {"role": "assistant", "content": text or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return Reply(text=text, provider_id="p", model="m", raw={}, message=message)


async def test_freellmpool_runs_a_tool_round_trip(fake_pool):
    call = {"id": "c1", "type": "function", "function": {"name": "echo", "arguments": '{"x": 2}'}}
    pool = fake_pool([pool_reply(tool_calls=[call]), pool_reply("done")])
    agent = Agent(FunctionModel(llm._freellmpool), name="tools")

    @agent.tool_plain
    def echo(x: int) -> int:
        """Multiply by ten."""
        return x * 10

    assert (await agent.run("go")).output == "done"
    (tool,) = pool.kwargs[0]["tools"]
    assert tool["type"] == "function" and tool["function"]["name"] == "echo"
    assert tool["function"]["parameters"]["properties"]["x"]["type"] == "integer"
    second = pool.chats[1]
    assert second[-2]["role"] == "assistant"
    assert second[-2]["tool_calls"][0]["id"] == "c1"
    assert json.loads(second[-2]["tool_calls"][0]["function"]["arguments"]) == {"x": 2}
    assert second[-1] == {"role": "tool", "tool_call_id": "c1", "content": "20"}


async def test_freellmpool_without_tools_sends_no_tools_key(fake_pool):
    pool = fake_pool(pool_reply("hi"))
    await llm.answer("hello", llm.model(""), deps(), NOW)
    assert "tools" not in pool.kwargs[0]


def test_profile_instructions():
    ctx = consenting(name="Ola", level=2, bookings="3 bookings", commands=["[t] /show jutro"])
    text = llm.profile_instructions(ctx)
    assert "called Ola" in text and "level is 2 of 5" in text
    assert "3 bookings" in text and "[t] /show jutro" in text and "set_level" in text
    empty = llm.profile_instructions(UserContext.empty())
    assert "don't write timestamps" in empty
    assert "called" not in empty and "set_level" not in empty


async def test_history_turns_reach_the_model():
    seen = []

    def record(messages, info):
        seen.extend(messages)
        return ModelResponse(parts=[TextPart("ok")])

    ctx = consenting(turns=[("[2026-10-28 09:00]", "q1", "a1")])
    await llm.answer("new", FunctionModel(record), deps(ctx), NOW)
    parts = [p for m in seen for p in m.parts if isinstance(p, UserPromptPart | TextPart)]
    assert [p.content for p in parts] == ["[2026-10-28 09:00] q1", "a1", "[2026-10-28 09:30] new"]


def call_tool_then(name, args, text="saved"):
    def respond(messages, info):
        if not any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
            return ModelResponse(parts=[ToolCallPart(name, args)])
        return ModelResponse(parts=[TextPart(text)])

    return FunctionModel(respond)


async def test_set_level_tool_updates_db():
    db = FakeDb()
    out = await llm.answer(
        "I'm level 4", call_tool_then("set_level", {"level": 4}), deps(consenting(), db), NOW
    )
    assert out.text == "saved"
    assert db.updates == [(7, {"level": 4})]


async def test_set_level_rejects_out_of_range():
    db = FakeDb()
    await llm.answer(
        "level 9", call_tool_then("set_level", {"level": 9}), deps(consenting(), db), NOW
    )
    assert db.updates == []


async def test_set_name_cuts_and_updates_context():
    db, ctx = FakeDb(), consenting(name="Ola")
    await llm.answer(
        "call me K",
        call_tool_then("set_name", {"name": "  " + "K" * 100 + " "}),
        deps(ctx, db),
        NOW,
    )
    assert db.updates == [(7, {"preferred_name": "K" * 64})]
    assert ctx.name == "K" * 64


async def test_tools_hidden_without_consent():
    offered = []

    def respond(messages, info):
        offered.append([t.name for t in info.function_tools])
        return ModelResponse(parts=[TextPart("ok")])

    await llm.answer("hi", FunctionModel(respond), deps(), NOW)
    await llm.answer("hi", FunctionModel(respond), deps(consenting()), NOW)
    assert offered == [[], ["set_name", "set_level"]]


async def test_freellmpool_retries_without_tools_when_none_support_them(fake_pool):
    # Keyless providers have no verified tool support: freellmpool finds no candidate.
    no_tools = NoProvidersConfigured("no candidate (provider, model) matched the given filters")
    pool = fake_pool([no_tools, pool_reply("plain answer")])
    out = await llm.answer("hi", llm.model(""), deps(consenting()), NOW)
    assert out.text == "plain answer"
    assert "tools" in pool.kwargs[0] and "tools" not in pool.kwargs[1]


class FakeWorkers:
    async def embed_query(self, text):
        return [0.1]

    async def rerank(self, query, texts):
        return [0.9] * len(texts)


class SearchDb:
    async def hybrid_search(self, query, embedding, embed_model, limit=20):
        return [
            {
                "id": 1,
                "document_id": 1,
                "name": "d",
                "text": "Serve below the waist.",
                "context": "",
                "section": "9",
                "page": 1,
                "title": "Laws",
                "rrf": 0.1,
            }
        ]


async def test_search_tool_hidden_without_workers():
    offered = []

    def respond(messages, info):
        offered.append([t.name for t in info.function_tools])
        return ModelResponse(parts=[TextPart("ok")])

    await llm.answer("hi", FunctionModel(respond), deps(consenting()), NOW)
    d = deps(consenting(), SearchDb())
    d.workers = FakeWorkers()
    await llm.answer("hi", FunctionModel(respond), d, NOW)
    assert "search_knowledge" not in offered[0]
    assert "search_knowledge" in offered[1]


async def test_search_tool_records_retrieval():
    d = deps(db=SearchDb())
    d.workers = FakeWorkers()
    model = call_tool_then("search_knowledge", {"query": "service height", "topic": "rules"}, "ok")
    assert (await llm.answer("serve rules?", model, d, NOW)).text == "ok"
    assert len(d.retrievals) == 1
    assert d.retrievals[0].topic == "rules" and d.retrievals[0].hits[0].text


def test_instructions_carry_answer_policy():
    d = deps()
    assert llm.search_instructions(d) == ""
    d.workers = FakeWorkers()
    text = llm.search_instructions(d)
    assert "must call search_knowledge" in text and "not from the club's documents" in text


# --- live RAG triad ------------------------------------------------------------------------


def searching(*texts):
    """Searches once, then answers with each text in turn (one per agent run)."""
    left = list(texts)

    def respond(messages, info):
        if not any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
            call = ToolCallPart("search_knowledge", {"query": "serve", "topic": "rules"})
            return ModelResponse(parts=[call])
        return ModelResponse(parts=[TextPart(left.pop(0))], model_name="scripted")

    return FunctionModel(respond)


def searching_deps():
    d = deps(db=SearchDb())
    d.workers = FakeWorkers()
    return d


def judging(monkeypatch, *results):
    """Replace evals.judge: each call returns the next Scores (or raises an exception)."""
    left, calls = list(results), []

    async def judge(workers, question, hits, topic, answer):
        calls.append(answer)
        r = left.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(llm.evals, "judge", judge)
    return calls


LOW = evals.Scores(0.5, 0.2, 0.9, "low", top_relevance=0.9)
OK = evals.Scores(0.5, 0.9, 0.9, "ok", top_relevance=0.9)


async def test_answer_off_mode_no_eval(monkeypatch):
    calls = judging(monkeypatch)
    out = await llm.answer("serve?", searching("draft"), searching_deps(), NOW)
    assert (out.text, out.hits, out.scores) == ("draft", [], None) and calls == []


async def test_answer_without_search_has_no_hits(monkeypatch):
    calls = judging(monkeypatch)
    model = FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("hi")]))
    out = await llm.answer("hi", model, searching_deps(), NOW, rag_eval="feedback")
    assert out.text == "hi" and out.hits == [] and calls == [] and not out.retried


async def test_answer_log_mode_defers_scores(monkeypatch):
    calls = judging(monkeypatch)
    out = await llm.answer("serve?", searching("draft"), searching_deps(), NOW, rag_eval="log")
    assert out.scores is None and calls == []
    assert [h.chunk_id for h in out.hits] == [1] and out.topic == "rules"
    assert "respond" in out.model_name  # FunctionModel names itself after the function


async def test_feedback_rewrites_once_then_flags(monkeypatch):
    calls = judging(monkeypatch, LOW, LOW)
    out = await llm.answer(
        "serve?", searching("draft", "second"), searching_deps(), NOW, rag_eval="feedback"
    )
    assert calls == ["draft", "second"]
    assert (out.text, out.retried, out.low_confidence, out.scores) == ("second", True, True, LOW)


async def test_feedback_rewrite_fixes(monkeypatch):
    judging(monkeypatch, LOW, OK)
    out = await llm.answer(
        "serve?", searching("draft", "better"), searching_deps(), NOW, rag_eval="feedback"
    )
    assert (out.text, out.retried, out.low_confidence, out.scores) == ("better", True, False, OK)


async def test_feedback_skipped_judge_sends_draft():
    class Down:
        async def embed_query(self, text):
            return [0.1]

        async def rerank(self, query, texts):
            return [0.9] * len(texts)

        async def score(self, state, questions):
            raise RuntimeError("clef down")

    d = searching_deps()
    d.workers = Down()
    out = await llm.answer("serve?", searching("draft"), d, NOW, rag_eval="feedback")
    assert out.text == "draft" and out.scores.status == "skipped"
    assert not out.retried and not out.low_confidence


async def test_feedback_past_deadline_skips_rewrite(monkeypatch):
    calls = judging(monkeypatch)
    out = await llm.answer(
        "serve?",
        searching("draft"),  # a second run would pop from an empty list and fail
        searching_deps(),
        NOW,
        rag_eval="feedback",
        started=time.monotonic() - 100,
    )
    assert out.text == "draft" and out.scores is None and calls == [] and not out.retried


async def test_search_failure_tells_the_model_and_records_nothing():
    class BrokenDb:
        async def hybrid_search(self, *args, **kwargs):
            raise OSError("Neon down")

    seen = []

    def respond(messages, info):
        returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if not returns:
            return ModelResponse(
                parts=[ToolCallPart("search_knowledge", {"query": "q", "topic": "rules"})]
            )
        seen.append(returns[0].content)
        return ModelResponse(parts=[TextPart("from memory")])

    d = deps(db=BrokenDb())
    d.workers = FakeWorkers()
    out = await llm.answer("serve?", FunctionModel(respond), d, NOW, rag_eval="feedback")
    assert out.text == "from memory" and d.retrievals == [] and out.hits == []
    assert seen == [llm.SEARCH_UNAVAILABLE]


async def test_feedback_empty_hits_skip_evaluation(monkeypatch):
    class EmptyDb:
        async def hybrid_search(self, *args, **kwargs):
            return []

    calls = judging(monkeypatch)
    d = deps(db=EmptyDb())
    d.workers = FakeWorkers()
    out = await llm.answer("serve?", searching("draft"), d, NOW, rag_eval="feedback")
    assert out.text == "draft" and out.hits == [] and out.scores is None and calls == []


async def test_feedback_rewrite_past_budget_keeps_draft(monkeypatch):
    left = [LOW]

    async def judge(workers, question, hits, topic, answer):
        if left:
            return left.pop(0)
        await asyncio.sleep(5)  # the re-judge hangs

    monkeypatch.setattr(llm.evals, "judge", judge)
    monkeypatch.setattr(llm.evals, "BUDGET_S", 0.2)
    out = await llm.answer(
        "serve?", searching("draft", "second"), searching_deps(), NOW, rag_eval="feedback"
    )
    assert (out.text, out.low_confidence, out.retried, out.scores) == ("draft", True, False, LOW)
