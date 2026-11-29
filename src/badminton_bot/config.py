import os
from dataclasses import dataclass
from functools import cache

import boto3

_SECRETS = ("bot_token", "webhook_secret", "database_url")
# Without it, chat skips OpenRouter and uses freellmpool's keyless providers only.
_OPTIONAL = (
    "openrouter_api_key",
    "cloudflare_account_id",
    "cloudflare_api_token",
    "rag_eval",
    "rag_debug",
    "admin_ids",
    "poll_chat_id",
)

_RAG_EVAL = ("off", "log", "feedback")


def parse_ids(value: str) -> frozenset[int]:
    """ "123, 456" -> {123, 456}; junk entries are skipped."""
    return frozenset(int(x) for x in value.replace(",", " ").split() if x.isdigit())


def _int_or_zero(value: str) -> int:
    """A typo in an optional parameter must not break webhook and worker, which share the loader."""
    try:
        return int(value)
    except ValueError:
        return 0


@dataclass(frozen=True)
class Config:
    bot_token: str
    webhook_secret: str
    database_url: str
    table_name: str
    openrouter_api_key: str = ""
    cloudflare_account_id: str = ""
    cloudflare_api_token: str = ""
    rag_eval: str = "log"
    rag_debug: bool = False  # "on": scores + sources tagline under answers (debugging only)
    admin_ids: frozenset[int] = frozenset()  # Telegram user ids allowed /rag
    poll_chat_id: int = 0  # group chat for the weekly poll; 0 = not configured


@cache
def load() -> Config:
    prefix = os.environ["SSM_PREFIX"]
    resp = boto3.client("ssm").get_parameters(
        Names=[f"{prefix}/{name}" for name in _SECRETS + _OPTIONAL], WithDecryption=True
    )
    values = {p["Name"].rsplit("/", 1)[1]: p["Value"] for p in resp["Parameters"]}
    if missing := set(_SECRETS) - values.keys():
        raise KeyError(f"missing SSM parameters: {sorted(missing)}")
    return Config(
        **{name: values[name] for name in _SECRETS},
        table_name=os.environ.get("TABLE_NAME", ""),
        openrouter_api_key=values.get("openrouter_api_key", ""),
        cloudflare_account_id=values.get("cloudflare_account_id", ""),
        cloudflare_api_token=values.get("cloudflare_api_token", ""),
        rag_eval=rag_eval if (rag_eval := values.get("rag_eval", "log")) in _RAG_EVAL else "log",
        rag_debug=values.get("rag_debug", "off") == "on",
        admin_ids=parse_ids(values.get("admin_ids", "")),
        poll_chat_id=_int_or_zero(values.get("poll_chat_id", "")),
    )
