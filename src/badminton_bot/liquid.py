"""Liquid AI decision model as the retrieval reranker: P("the passage answers the query")."""

import asyncio
from dataclasses import dataclass, field

import httpx

from .config import Config

URL = "https://api.liquid.ai/decisions/v1/systemone"
MODEL = "d1.2-ultra"
CONCURRENCY = 8  # parallel calls per search; a search is ~30 passages, ~1 s in total
RETRIES = 2  # extra tries on 429 / 5xx
QUESTIONS = {
    "relevant": {
        "type": "noul",
        "instructions": "Does the passage contain the answer to the query?",
    }
}

# Injected by tests; None means the real network.
_transport: httpx.AsyncBaseTransport | None = None


class LiquidError(Exception):
    pass


@dataclass(frozen=True)
class Liquid:
    api_key: str = field(repr=False)

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        """One call per passage (measured: recall@1 0.96 vs 0.89 with all passages in one call)."""
        sem = asyncio.Semaphore(CONCURRENCY)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        # A new client per call: its connections belong to the current event loop (see llm.py).
        async with httpx.AsyncClient(timeout=30, headers=headers, transport=_transport) as client:

            async def one(text: str) -> float:
                body = {
                    "model": MODEL,
                    "state": {"query": query, "passage": text},
                    "questions": QUESTIONS,
                }
                async with sem:
                    for attempt in range(RETRIES + 1):
                        resp = await client.post(URL, json=body)
                        if resp.status_code != 429 and resp.status_code < 500:
                            break
                        await asyncio.sleep(attempt + 1)
                if resp.status_code != 200:
                    raise LiquidError(f"{MODEL}: HTTP {resp.status_code} {resp.text[:300]}")
                return resp.json()["answers"]["relevant"]["noul"]

            try:
                return list(await asyncio.gather(*(one(t) for t in texts)))
            except httpx.HTTPError as e:
                raise LiquidError(f"{MODEL}: {e}") from e


def reranker(cfg: Config) -> Liquid | None:
    return Liquid(cfg.liquid_api_key) if cfg.liquid_api_key else None
