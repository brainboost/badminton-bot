"""DeepSeek JSON chat for ingestion (script-side only; the key never reaches the Lambda).

A stronger model than Workers AI's free Gemma for classify / outline / contexts; ingestion is
one pass per document, so a paid call costs a fraction of a cent.
"""

import json
from dataclasses import dataclass, field

import httpx

URL = "https://api.deepseek.com/chat/completions"
MODELS = ("deepseek-v4-pro", "deepseek-flash")  # GET /models, 2026-11-02; first = default
MAX_TOKENS = 4096
TIMEOUT_S = 180

# Injected by tests; None means the real network.
_transport: httpx.AsyncBaseTransport | None = None


class DeepSeekError(Exception):
    pass


@dataclass(frozen=True)
class DeepSeek:
    api_key: str = field(repr=False)
    model: str = MODELS[0]

    async def chat_json(self, prompt: str) -> dict:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "Reply with JSON only"},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": MAX_TOKENS,
            "thinking": {"type": "disabled"},  # 13 vs 88 tokens on a classify call
        }
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=_transport) as client:
            try:
                resp = await client.post(
                    URL, json=body, headers={"Authorization": f"Bearer {self.api_key}"}
                )
                resp.raise_for_status()
            except httpx.HTTPError as e:
                raise DeepSeekError(f"{self.model}: {e}") from e
        choice = resp.json()["choices"][0]
        if choice.get("finish_reason") == "length":
            raise DeepSeekError(f"{self.model}: reply cut off at max_tokens")
        return json.loads(choice["message"]["content"])
