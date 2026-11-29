"""Weekly attendance poll: the template and the pure logic around it.

Spec: docs/superpowers/specs/2026-11-29-weekly-poll-design.md. Telegram and the database are
touched in handlers.py, so everything here is plain data and arithmetic.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from . import dates

CRON_DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")  # index = date.weekday()


@dataclass(frozen=True)
class PollTemplate:
    id: str
    question: str  # {date}, {start}, {end}
    options: tuple[tuple[str, int], ...]  # (label, how many players the option counts for)
    # admin message per verdict (cancel|fits|ok|borderline|book); fields {date} {players_label}
    # ("1 player", "9 players") {players} {courts} {capacity} {extra}
    texts: dict[str, str]
    lang: str = "en"
    game_weekday: int = 5
    start: time = time(19, 0)
    end: time = time(21, 0)
    post_weekday: int = 6
    post_time: time = time(20, 0)
    close_weekday: int = 4
    close_time: time = time(12, 0)
    courts_booked: int = 2
    players_per_court: int = 4
    borderline_extra: int = 3
    book_extra: int = 4
    min_players: int = 5
    pin: bool = False  # many groups don't give bots admin rights
    admin_ids: frozenset[int] | None = field(default=None)  # None: SSM admin_ids

    @property
    def capacity(self) -> int:
        return self.courts_booked * self.players_per_court


TEMPLATES: dict[str, PollTemplate] = {
    "sat-badminton": PollTemplate(
        id="sat-badminton",
        question="Błonia Sport, two courts\n\n{date} {start}-{end}",
        options=(("Yes ✅", 1), ("Yes +1 ✅✅", 2), ("No 😢", 0)),
        texts={
            "fits": "{date}: {players_label} for {courts} courts (room for {capacity}). "
            "Everyone fits.",
            "ok": "{date}: {players_label} for {courts} courts (room for {capacity}). "
            "Fine, rotation covers {extra} extra.",
            "borderline": "{date}: {players_label} for {courts} courts (room for {capacity}), "
            "{extra} extra. Borderline: consider booking one more court.",
            "book": "{date}: {players_label} for {courts} courts (room for {capacity}), "
            "{extra} extra. Book one more court before Friday 19:00.",
            "cancel": "{date}: only {players_label} for {courts} courts (room for {capacity}). "
            "Consider cancelling a court before Friday 19:00.",
        },
    )
}


def slot_date(t: PollTemplate, now: datetime) -> date:
    """The next game day on or after today (Warsaw)."""
    today = dates.today(now)
    return today + timedelta(days=(t.game_weekday - today.weekday()) % 7)


def build_poll(t: PollTemplate, slot: date, chat_id: int) -> dict:
    """The sendPoll body."""
    question = t.question.format(
        date=f"{slot:%d.%m}", start=f"{t.start:%H:%M}", end=f"{t.end:%H:%M}"
    )
    return {
        "chat_id": chat_id,
        "question": question,
        "options": [{"text": label} for label, _ in t.options],
        "is_anonymous": False,
        "allows_multiple_answers": False,
    }


def players(t: PollTemplate, counts: list[int]) -> int:
    return sum(n * weight for n, (_, weight) in zip(counts, t.options, strict=True))


def verdict(t: PollTemplate, players: int) -> str:
    extra = players - t.capacity
    if players < t.min_players:
        return "cancel"
    if extra >= t.book_extra:
        return "book"
    if extra >= t.borderline_extra:
        return "borderline"
    return "fits" if extra <= 0 else "ok"


def admin_text(t: PollTemplate, slot: date, players: int) -> str:
    return t.texts[verdict(t, players)].format(
        date=f"{slot:%d.%m}",
        players=players,
        players_label=f"{players} player" + ("" if players == 1 else "s"),
        courts=t.courts_booked,
        capacity=t.capacity,
        extra=players - t.capacity,
    )
