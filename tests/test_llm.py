import json

import pytest
from freellmpool import AllProvidersExhausted, Reply
from pydantic_ai import Agent
from pydantic_ai.exceptions import FallbackExceptionGroup, ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import FunctionModel

from badminton_bot import llm


def down(messages, info):
    raise ModelHTTPError(status_code=429, model_name="down")


def up(messages, info):
    return ModelResponse(parts=[TextPart("Feather shuttles.")])


async def test_answer_falls_through_to_next_model():
    model = FallbackModel(FunctionModel(down), FunctionModel(up))
    assert await llm.answer("Which shuttles?", model) == "Feather shuttles."


async def test_answer_raises_when_all_models_fail():
    with pytest.raises(FallbackExceptionGroup):
        await llm.answer("Which shuttles?", FallbackModel(FunctionModel(down)))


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
    assert await llm.answer("Court length?", llm.model("")) == "13.4 m."
    system, user = pool.chats[0]
    assert system["role"] == "system" and "badminton" in system["content"]
    assert user == {"role": "user", "content": "Court length?"}


async def test_freellmpool_exhausted_is_a_model_failure(fake_pool):
    fake_pool(AllProvidersExhausted([("pollinations/fast", "429")]))
    with pytest.raises(FallbackExceptionGroup):
        await llm.answer("Court length?", llm.model(""))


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
    await llm.answer("hello", llm.model(""))
    assert "tools" not in pool.kwargs[0]
