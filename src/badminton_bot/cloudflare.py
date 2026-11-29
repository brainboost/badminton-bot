"""Cloudflare Workers AI REST client: embeddings, reranker, Clef scorer, JSON chat."""

import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from badminton_bot.config import Config

EMBED_MODEL = "@cf/qwen/qwen3-embedding-0.6b"
RERANK_MODEL = "@cf/baai/bge-reranker-base"
JUDGE_MODEL = "@cf/cloudflare/clef-flash"
CHAT_MODEL = "@cf/google/gemma-4-26b-a4b-it"
QUERY_INSTRUCTION = (
    "Given a badminton question, retrieve passages "
    "from rules, regulations and guides that answer it"
)
EMBED_BATCH = 50
CHAT_MAX_TOKENS = 4096  # explicit: the default cut off longer JSON replies
CHAT_TIMEOUT_S = 180  # ingest-only; a 10-chunk contexts reply (with reasoning) takes > 30 s

# Injected by tests; None means the real network.
_transport: httpx.AsyncBaseTransport | None = None


class CloudflareError(Exception):
    pass


@dataclass(frozen=True)
class Workers:
    account_id: str
    token: str = field(repr=False)

    async def _run(self, model: str, body: dict, timeout: float = 30) -> Any:
        url = f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/ai/run/{model}"
        # A new client per call: its connections belong to the current event loop (see llm.py).
        async with httpx.AsyncClient(timeout=timeout, transport=_transport) as client:
            try:
                resp = await client.post(
                    url, json=body, headers={"Authorization": f"Bearer {self.token}"}
                )
                resp.raise_for_status()
            except httpx.HTTPStatusError as e:
                # The status line alone ("400 Bad Request") hides why; Cloudflare says in the body.
                raise CloudflareError(f"{model}: {e} {e.response.text[:500]}") from e
            except httpx.HTTPError as e:
                raise CloudflareError(f"{model}: {e}") from e
        data = resp.json()
        if not data.get("success"):
            raise CloudflareError(f"{model}: {data.get('errors')}")
        return data["result"]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Batches of EMBED_BATCH; when Cloudflare says "input too big" the batch size halves (and
        stays halved) until it fits, so one text is the floor and its error then propagates."""
        out: list[list[float]] = []
        size, i = EMBED_BATCH, 0
        while i < len(texts):
            try:
                res = await self._run(EMBED_MODEL, {"documents": texts[i : i + size]})
            except CloudflareError as e:
                if "input too big" not in str(e) or size == 1:
                    raise
                size //= 2
                continue
            out += res["data"]
            i += size
        return out

    async def embed_query(self, text: str) -> list[float]:
        res = await self._run(EMBED_MODEL, {"queries": [text], "instruction": QUERY_INSTRUCTION})
        return res["data"][0]

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        res = await self._run(
            RERANK_MODEL, {"query": query, "contexts": [{"text": t} for t in texts]}
        )
        # The API already returns probabilities in 0-1 (recorded fixture), so no sigmoid here.
        scores = [0.0] * len(texts)
        for item in res["response"]:
            scores[item["id"]] = item["score"]
        return scores

    async def score(self, state: dict, questions: dict) -> dict[str, float | bool]:
        res = await self._run(
            JUDGE_MODEL, {"model": "clef-flash", "state": state, "questions": questions}
        )
        out: dict[str, float | bool] = {}
        for qid, ans in res["answers"].items():
            if ans["type"] == "noul":
                out[qid] = ans["noul"] >= 0.5  # yes/no question: noul is P(yes)
            else:
                # score is a probability-weighted level index 0..n-1; divide by n-1 for 0-1.
                out[qid] = ans["score"] / (len(ans["legend"]) - 1)
        return out

    async def chat_json(self, prompt: str) -> dict:
        res = await self._run(
            CHAT_MODEL,
            {
                "messages": [
                    {"role": "system", "content": "Reply with JSON only"},
                    {"role": "user", "content": prompt},
                ],
                "response_format": {"type": "json_object"},
                "max_tokens": CHAT_MAX_TOKENS,
                # Gemma thinks by default; hidden reasoning ate max_tokens on long documents.
                "chat_template_kwargs": {"enable_thinking": False},
            },
            timeout=CHAT_TIMEOUT_S,
        )
        choice = res["choices"][0]
        if choice.get("finish_reason") == "length":
            raise CloudflareError(f"{CHAT_MODEL}: reply cut off at max_tokens")
        return json.loads(choice["message"]["content"])


def workers(cfg: Config) -> Workers | None:
    if not (cfg.cloudflare_account_id and cfg.cloudflare_api_token):
        return None
    return Workers(cfg.cloudflare_account_id, cfg.cloudflare_api_token)
