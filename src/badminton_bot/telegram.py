"""Minimal Bot API client for scheduled jobs: urllib only, so no aiogram import (~7 s)."""

import json
import urllib.error
import urllib.request


class TelegramError(Exception):
    def __init__(self, description: str):
        super().__init__(description)
        self.description = description


def call(token: str, method: str, body: dict) -> dict:
    """POST a Bot API method; returns `result`, raises TelegramError with Telegram's description."""
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            description = json.load(e).get("description") or str(e)
        except ValueError:
            description = str(e)
        raise TelegramError(description) from e
    if not payload.get("ok"):
        raise TelegramError(payload.get("description", "unknown error"))
    return payload["result"]
