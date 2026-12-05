"""The user_history step: what the bot remembers about a user, loaded before every LLM answer.

One consent (users.memory_consent is true) gates everything: without it nothing is loaded or saved.
The check lives here, so callers can't forget it.
"""

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from .dates import WARSAW

MAX_CHARS = 1000  # per question/reply in the context
NAME_MAX = 64
RETENTION = timedelta(days=30)
LAST_N = 5
TODAY_MAX = 20  # a busy day must not blow up every prompt


@dataclass
class UserContext:
    consent: bool
    name: str | None = None
    level: int | None = None
    bookings: str | None = None
    commands: list[str] = field(default_factory=list)  # "[stamp] /show jutro", oldest first
    turns: list[tuple[str, str, str]] = field(default_factory=list)  # (stamp, q, a), oldest first

    @classmethod
    def empty(cls) -> "UserContext":
        return cls(consent=False)


def stamp(dt: datetime) -> str:
    """Sortable Warsaw local time, so the model can order events: [2026-10-28 14:05]."""
    return dt.astimezone(WARSAW).strftime("[%Y-%m-%d %H:%M]")


def _consents(user: dict) -> bool:
    return user.get("memory_consent") is True


def bookings_line(summary: dict | None) -> str | None:
    if not summary:
        return None
    last = f"{summary['date']:%Y-%m-%d} {summary['court']} {summary['time_start']:%H:%M}"
    return f"{summary['count']} bookings via the bot, last: {last}"


async def load(db, user: dict, chat_id: int, now: datetime) -> UserContext:
    if not _consents(user):
        return UserContext.empty()
    midnight = datetime.combine(now.astimezone(WARSAW).date(), time(), WARSAW)
    rows = (await db.activity(user["id"], chat_id, "chat", since=midnight))[:TODAY_MAX]
    if not rows:
        rows = await db.activity(user["id"], chat_id, "chat", limit=LAST_N)
    commands = await db.activity(user["id"], chat_id, "command", limit=LAST_N)
    return UserContext(
        consent=True,
        name=user.get("preferred_name"),
        level=user.get("level"),
        bookings=bookings_line(await db.booking_summary(user["id"])),
        commands=[f"{stamp(r['created'])} {r['content'][:MAX_CHARS]}" for r in reversed(commands)],
        turns=[
            (stamp(r["created"]), r["content"][:MAX_CHARS], (r["reply"] or "")[:MAX_CHARS])
            for r in reversed(rows)
        ],
    )


async def save_turn(db, user: dict, chat_id: int, question: str, reply: str) -> None:
    if _consents(user):
        await db.add_activity(user["id"], chat_id, "chat", question, reply)


async def save_command(db, user: dict, chat_id: int, line: str) -> None:
    if _consents(user):
        await db.add_activity(user["id"], chat_id, "command", line)


async def forget(db, user_id: int) -> None:
    """Erase history and profile and switch memory off (/forgetme, consent "No")."""
    await db.forget_user(user_id)
