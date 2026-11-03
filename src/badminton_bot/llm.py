"""Free-text answers: free OpenRouter models first, then freellmpool's keyless providers."""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from typing import Any, Literal

from freellmpool import AsyncPool, FreeLLMPoolError, Pool
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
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
from pydantic_ai.tools import ToolDefinition

from . import history
from .rag import evals, retrieve

log = logging.getLogger(__name__)

TIMEOUT_S = 60
# Counts hidden reasoning too: 800 let a thinking model burn it all before any answer.
# The prompt asks for brief replies, which keeps them under Telegram's 4096 chars.
MAX_TOKENS = 2500
# ponytail: free models come and go; refresh from https://openrouter.ai/api/v1/models when one
# disappears. openrouter/free (the Free Models Router) picks any free model, so it goes last.
OPENROUTER_MODELS = (
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "openrouter/free",
)


@dataclass
class ChatDeps:
    ctx: history.UserContext
    db: Any  # Db; Any keeps the tools testable with a fake
    user_id: int
    workers: Any = None  # cloudflare.Workers; None = knowledge search off
    reranker: Any = None  # liquid.Liquid; None = fused order, no relevance scores
    retrievals: list = field(default_factory=list)


agent = Agent(
    name="chat",
    deps_type=ChatDeps,
    instructions=(
        "You are the assistant of a badminton group that plays at Błonia Sport in Kraków. "
        "Answer briefly and to the point, in the language of the question. "
        "Format for a chat message: short paragraphs, simple Markdown (bold, lists) only: "
        "no tables, no headings, no nested bold-italic. "
        "If you don't know something, say so instead of guessing."
    ),
    # Per-request timeout, so a hung provider falls through to the next one.
    # thinking=False: answers come from retrieved context, hidden reasoning only costs latency and
    # max_tokens. Models that can't switch it off get their lowest effort.
    model_settings=ModelSettings(request_timeout=TIMEOUT_S, max_tokens=MAX_TOKENS, thinking=False),
)


def profile_instructions(ctx: history.UserContext) -> str:
    """What the model is told about the user; only the timestamp note without consent."""
    parts = []
    if ctx.name:
        parts.append(f"The user prefers to be called {ctx.name}; address them by name, politely.")
    if ctx.level:
        parts.append(
            f"Their playing level is {ctx.level} of 5 (1 = total beginner, 5 = pro);"
            " pitch advice to it."
        )
    if ctx.bookings:
        parts.append(f"Their bookings: {ctx.bookings}.")
    if ctx.commands:
        parts.append(f"Their recent commands: {', '.join(ctx.commands)}.")
    parts.append(
        "Messages start with their time [YYYY-MM-DD HH:MM, Warsaw];"
        " don't write timestamps in your reply."
    )
    if ctx.consent:
        parts.append(
            "If they ask to be called differently or say their level changed,"
            " use set_name or set_level."
        )
    return " ".join(parts)


@agent.instructions
def _user_instructions(run: RunContext[ChatDeps]) -> str:
    return profile_instructions(run.deps.ctx)


SEARCH_POLICY = (
    "You have a knowledge base of the club's badminton documents (rules, BWF regulations,"
    " technique, equipment) behind search_knowledge. For questions about rules or regulations"
    " you must call search_knowledge before answering; for technique, equipment and similar"
    " questions call it when it may help. Write the query in English, whatever language the"
    " user writes in. Results may come from several documents that differ (newer editions,"
    " alternative laws): don't silently pick one; give each version with its document title"
    " and date, and say which applies when. Rules: if the results are weak or empty, say the"
    " club's documents don't cover it, and mark anything you add as not from the club's"
    " documents. Other topics: if nothing relevant is found you may answer from memory,"
    " saying it is general knowledge."
)


SEARCH_UNAVAILABLE = "Knowledge search is unavailable right now; follow the answer policy."


def search_instructions(deps: ChatDeps) -> str:
    return SEARCH_POLICY if deps.workers else ""


@agent.instructions
def _search_instructions(run: RunContext[ChatDeps]) -> str:
    return search_instructions(run.deps)


async def _only_with_workers(
    run: RunContext[ChatDeps], tool: ToolDefinition
) -> ToolDefinition | None:
    return tool if run.deps.workers else None


@agent.tool(prepare=_only_with_workers)
async def search_knowledge(
    run: RunContext[ChatDeps], query: str, topic: Literal["rules", "other"]
) -> str:
    """Search the club's documents: badminton rules, BWF regulations, technique, equipment.
    Use topic "rules" for rules and regulations, "other" for everything else."""
    try:
        r = await retrieve.search(run.deps.db, run.deps.workers, query, topic, run.deps.reranker)
    except Exception:  # e.g. Neon down: answer by the policy rather than not at all
        log.warning("knowledge search failed", exc_info=True)
        return SEARCH_UNAVAILABLE
    run.deps.retrievals.append(r)
    return retrieve.render(r)


async def _only_with_consent(
    run: RunContext[ChatDeps], tool: ToolDefinition
) -> ToolDefinition | None:
    return tool if run.deps.ctx.consent else None


@agent.tool(prepare=_only_with_consent)
async def set_name(run: RunContext[ChatDeps], name: str) -> str:
    """Save how the user wants to be called."""
    name = name.strip()[: history.NAME_MAX]
    if not name:
        return "Empty name, nothing saved."
    await run.deps.db.update_user(run.deps.user_id, preferred_name=name)
    run.deps.ctx.name = name
    return f"Saved: the user is now called {name}."


@agent.tool(prepare=_only_with_consent)
async def set_level(run: RunContext[ChatDeps], level: int) -> str:
    """Save the user's playing level: 1 (total beginner) to 5 (pro)."""
    if not 1 <= level <= 5:
        return "The level must be from 1 (total beginner) to 5 (pro); nothing saved."
    await run.deps.db.update_user(run.deps.user_id, level=level)
    run.deps.ctx.level = level
    return f"Saved: level {level} of 5."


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
    chat = _to_openai(messages, info.instructions)
    try:
        # A new AsyncPool per call: its HTTP client belongs to the current event loop.
        async with AsyncPool(_pool()) as pool:
            try:
                reply = await pool.achat(
                    chat,
                    max_tokens=MAX_TOKENS,
                    timeout=TIMEOUT_S,
                    **({"tools": tools} if tools else {}),
                )
            except FreeLLMPoolError:
                if not tools:
                    raise
                # Tools are best-effort: keyless providers often have no verified tool support,
                # and an answer without them beats none.
                reply = await pool.achat(chat, max_tokens=MAX_TOKENS, timeout=TIMEOUT_S)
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


def _history_messages(turns: list[tuple[str, str, str]]) -> list[ModelMessage]:
    # Stamps go on questions only: on replies the model would start writing them itself.
    messages: list[ModelMessage] = []
    for at, question, reply in turns:
        messages.append(ModelRequest(parts=[UserPromptPart(f"{at} {question}")]))
        messages.append(ModelResponse(parts=[TextPart(reply)]))
    return messages


@dataclass
class Answer:
    text: str
    low_confidence: bool = False
    scores: evals.Scores | None = None  # None: not judged yet (log mode, or past the deadline)
    retried: bool = False
    hits: list[retrieve.Hit] = field(default_factory=list)
    topic: str = ""
    model_name: str = ""


async def answer(
    text: str,
    model: Model,
    deps: ChatDeps,
    now: datetime,
    rag_eval: str = "off",
    started: float | None = None,
) -> Answer:
    started = time.monotonic() if started is None else started
    result = await agent.run(
        f"{history.stamp(now)} {text}",
        model=model,
        deps=deps,
        message_history=_history_messages(deps.ctx.turns),
    )
    out = Answer(result.output, model_name=result.response.model_name or "")
    if not deps.retrievals or rag_eval == "off":
        return out
    out.hits, out.topic = evals.merge(deps.retrievals)
    if not out.hits:
        return out  # searched, found nothing: nothing to judge against
    if rag_eval != "feedback" or time.monotonic() - started > evals.DEADLINE_S:
        return out  # log: the bot judges after replying
    out.scores = await evals.judge(deps.workers, text, out.hits, out.topic, out.text)
    if not evals.needs_rewrite(out.scores, out.topic):
        return out

    async def rewrite() -> Answer:
        retry = await agent.run(
            evals.critique(out.scores, out.topic),
            model=model,
            deps=deps,
            message_history=result.all_messages(),
        )
        hits, topic = evals.merge(deps.retrievals)  # the rewrite may have searched again
        scores = await evals.judge(deps.workers, text, hits, topic, retry.output)
        return Answer(
            retry.output,
            low_confidence=evals.needs_rewrite(scores, topic),
            scores=scores,
            retried=True,
            hits=hits,
            topic=topic,
            model_name=retry.response.model_name or out.model_name,
        )

    try:  # bounded: the worker Lambda times out at 300 s with no retry
        return await asyncio.wait_for(rewrite(), evals.BUDGET_S - (time.monotonic() - started))
    except Exception:  # a failed or late rewrite must not cost the user the draft
        log.warning("rewrite failed", exc_info=True)
        out.low_confidence = True
        return out
