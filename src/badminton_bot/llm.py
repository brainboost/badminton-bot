"""Free-text answers: free OpenRouter models first, then freellmpool's keyless providers."""

from functools import cache

from freellmpool import AsyncPool, FreeLLMPoolError, Pool
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.openrouter import OpenRouterProvider
from pydantic_ai.settings import ModelSettings

TIMEOUT_S = 60
MAX_TOKENS = 800  # ~3-4k chars: under Telegram's 4096 per message
# ponytail: free models come and go; refresh from https://openrouter.ai/api/v1/models when one
# disappears. openrouter/free (the Free Models Router) picks any free model, so it goes last.
OPENROUTER_MODELS = (
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "openrouter/free",
)

agent = Agent(
    name="chat",
    instructions=(
        "You are the assistant of a badminton group that plays at Błonia Sport in Kraków. "
        "Answer briefly and to the point, in the language of the question. "
        "Format for a chat message: short paragraphs, simple Markdown (bold, lists) only. "
        "If you don't know something, say so instead of guessing."
    ),
    # Per-request timeout, so a hung provider falls through to the next one.
    model_settings=ModelSettings(request_timeout=TIMEOUT_S, max_tokens=MAX_TOKENS),
)


@cache
def _pool() -> Pool:
    # env={}: only keyless providers (Pollinations, LLM7, OVH, ...), whatever keys the host has.
    # It keeps quota/stats under ~/.config/freellmpool; Lambda sets HOME=/tmp.
    return Pool.from_default_config(env={})


def _to_openai(messages: list[ModelMessage], instructions: str | None) -> list[dict]:
    """Pydantic AI messages -> OpenAI chat messages, tool calls and results included."""
    chat = [{"role": "system", "content": instructions}] if instructions else []
    for message in messages:
        if isinstance(message, ModelResponse):
            text = "".join(p.content for p in message.parts if isinstance(p, TextPart))
            calls = [
                {
                    "id": p.tool_call_id,
                    "type": "function",
                    "function": {"name": p.tool_name, "arguments": p.args_as_json_str()},
                }
                for p in message.parts
                if isinstance(p, ToolCallPart)
            ]
            chat.append(
                {
                    "role": "assistant",
                    "content": text or None,
                    **({"tool_calls": calls} if calls else {}),
                }
            )
            continue
        for part in message.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                chat.append({"role": "user", "content": part.content})
            elif isinstance(part, ToolReturnPart):
                chat.append(
                    {
                        "role": "tool",
                        "tool_call_id": part.tool_call_id,
                        "content": part.model_response_str(),
                    }
                )
            elif isinstance(part, RetryPromptPart):
                # A failed tool call goes back as its result; a failed text reply as user text.
                role = (
                    {"role": "tool", "tool_call_id": part.tool_call_id}
                    if part.tool_name
                    else {"role": "user"}
                )
                chat.append({**role, "content": part.model_response()})
    return chat


async def _freellmpool(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """FunctionModel body: Pydantic AI messages -> freellmpool's own failover, tools included."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description or "",
                "parameters": t.parameters_json_schema,
            },
        }
        for t in info.function_tools
    ]
    try:
        # A new AsyncPool per call: its HTTP client belongs to the current event loop.
        async with AsyncPool(_pool()) as pool:
            reply = await pool.achat(
                _to_openai(messages, info.instructions),
                max_tokens=MAX_TOKENS,
                timeout=TIMEOUT_S,
                **({"tools": tools} if tools else {}),
            )
    except FreeLLMPoolError as e:
        raise ModelAPIError(model_name="freellmpool", message=str(e)) from e
    parts = [
        ToolCallPart(c["function"]["name"], c["function"]["arguments"], tool_call_id=c["id"])
        for c in (reply.message or {}).get("tool_calls") or []
    ]
    if reply.text or not parts:
        parts.insert(0, TextPart(reply.text))
    return ModelResponse(parts=parts, model_name=f"{reply.provider_id}/{reply.model}")


def model(openrouter_api_key: str) -> Model:
    freellmpool = FunctionModel(_freellmpool, model_name="freellmpool")
    if not openrouter_api_key:
        return FallbackModel(freellmpool)
    openrouter = OpenRouterProvider(api_key=openrouter_api_key)
    return FallbackModel(
        *(OpenRouterModel(name, provider=openrouter) for name in OPENROUTER_MODELS), freellmpool
    )


async def answer(text: str, model: Model) -> str:
    return (await agent.run(text, model=model)).output
