import pytest
from freellmpool import AllProvidersExhausted, Reply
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
        self.result, self.chats = result, []

    def __call__(self, pool):  # stands in for the AsyncPool class
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def achat(self, chat, **kwargs):
        self.chats.append(chat)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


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
