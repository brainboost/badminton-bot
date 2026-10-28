import os
from dataclasses import dataclass
from functools import cache

import boto3

_SECRETS = ("bot_token", "webhook_secret", "database_url")
# Without it, chat skips OpenRouter and uses freellmpool's keyless providers only.
_OPTIONAL = ("openrouter_api_key",)


@dataclass(frozen=True)
class Config:
    bot_token: str
    webhook_secret: str
    database_url: str
    table_name: str
    openrouter_api_key: str = ""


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
    )
