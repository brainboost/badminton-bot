from datetime import UTC, date, datetime, time, timedelta

from badminton_bot import history
from badminton_bot.history import UserContext

NOW = datetime(2026, 10, 28, 10, 0, tzinfo=UTC)  # 11:00 Warsaw (CET)
CONSENT = {"id": 1, "memory_consent": True, "preferred_name": None, "level": None}


class FakeDb:
    def __init__(self, rows=(), bookings=None):
        self.rows = list(rows)  # dicts with kind, content, reply, created
        self.bookings = bookings
        self.added, self.since_asked = [], []

    async def activity(self, user_id, chat_id, kind, *, since=None, limit=5):
        rows = [r for r in self.rows if r["kind"] == kind]
        rows.sort(key=lambda r: r["created"], reverse=True)
        if since is not None:
            self.since_asked.append(since)
            return [r for r in rows if r["created"] >= since]
        return rows[:limit]

    async def booking_summary(self, user_id):
        return self.bookings

    async def add_activity(self, user_id, chat_id, kind, content, reply=None):
        self.added.append((user_id, chat_id, kind, content, reply))


def chat(content, created, reply="a"):
    return {"kind": "chat", "content": content, "reply": reply, "created": created}


def test_stamp_is_warsaw_local_and_sortable():
    assert history.stamp(datetime(2026, 10, 28, 13, 5, tzinfo=UTC)) == "[2026-10-28 14:05]"  # CET
    assert history.stamp(datetime(2026, 7, 1, 12, 0, tzinfo=UTC)) == "[2026-07-01 14:00]"  # CEST


async def test_no_consent_loads_and_saves_nothing():
    db = FakeDb([chat("q", NOW)])
    for consent in (None, False):
        user = {"id": 1, "memory_consent": consent}
        assert await history.load(db, user, 1, NOW) == UserContext.empty()
        await history.save_turn(db, user, 1, "q", "a")
        await history.save_command(db, user, 1, "/show")
    assert db.added == []


async def test_today_turns_oldest_first():
    db = FakeDb(
        [
            chat("q2", datetime(2026, 10, 28, 8, 5, tzinfo=UTC), "a2"),
            chat("q1", datetime(2026, 10, 28, 8, 0, tzinfo=UTC), "a1"),
            chat("yesterday", datetime(2026, 10, 27, 12, 0, tzinfo=UTC)),
        ]
    )
    ctx = await history.load(db, CONSENT, 1, NOW)
    assert ctx.turns == [("[2026-10-28 09:00]", "q1", "a1"), ("[2026-10-28 09:05]", "q2", "a2")]


async def test_no_turns_today_falls_back_to_last_five():
    old = [chat(f"q{i}", NOW - timedelta(days=2, minutes=10 - i)) for i in range(7)]
    ctx = await history.load(FakeDb(old), CONSENT, 1, NOW)
    assert [q for _, q, _ in ctx.turns] == ["q2", "q3", "q4", "q5", "q6"]


async def test_warsaw_day_boundary():
    now = datetime(2026, 10, 27, 23, 30, tzinfo=UTC)  # 00:30 Warsaw on the 28th
    late = chat("23:30 Warsaw yesterday", datetime(2026, 10, 27, 22, 30, tzinfo=UTC))
    db = FakeDb([late])
    ctx = await history.load(db, CONSENT, 1, now)
    assert db.since_asked == [datetime(2026, 10, 27, 23, 0, tzinfo=UTC)]  # midnight Warsaw
    assert [q for _, q, _ in ctx.turns] == ["23:30 Warsaw yesterday"]  # via the last-5 fallback


async def test_commands_carry_stamps():
    cmd = {"kind": "command", "content": "/show jutro", "reply": None}
    db = FakeDb([{**cmd, "created": datetime(2026, 10, 28, 12, 50, tzinfo=UTC)}])
    ctx = await history.load(db, CONSENT, 1, NOW)
    assert ctx.commands == ["[2026-10-28 13:50] /show jutro"]


async def test_long_rows_are_cut():
    db = FakeDb([chat("q" * 3000, NOW, "a" * 3000)])
    ((_, question, reply),) = (await history.load(db, CONSENT, 1, NOW)).turns
    assert len(question) == len(reply) == history.MAX_CHARS


async def test_profile_and_bookings_line():
    user = {**CONSENT, "preferred_name": "Ola", "level": 2}
    bookings = {
        "count": 3,
        "date": date(2026, 10, 25),
        "court": "Badminton 2",
        "sport": "badminton",
        "time_start": time(18, 0),
    }
    ctx = await history.load(FakeDb(bookings=bookings), user, 1, NOW)
    assert (ctx.consent, ctx.name, ctx.level) == (True, "Ola", 2)
    assert ctx.bookings == "3 bookings via the bot, last: 2026-10-25 Badminton 2 18:00"
    assert (await history.load(FakeDb(), user, 1, NOW)).bookings is None


async def test_saves_with_consent():
    db = FakeDb()
    await history.save_turn(db, CONSENT, 7, "q", "a")
    await history.save_command(db, CONSENT, 7, "/show jutro")
    assert db.added == [(1, 7, "chat", "q", "a"), (1, 7, "command", "/show jutro", None)]


async def test_busy_day_is_capped():
    rows = [chat(f"q{i}", NOW - timedelta(minutes=60 - i)) for i in range(40)]
    ctx = await history.load(FakeDb(rows), CONSENT, 1, NOW)
    assert len(ctx.turns) == history.TODAY_MAX
    assert ctx.turns[-1][1] == "q39"  # the newest ones are kept
