import os
import uuid
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from badminton_bot.db import Db
from badminton_bot.schedule import to_rows

pytestmark = pytest.mark.integration
CLUB = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"
DAY = date(2026, 10, 8)


@pytest.fixture
async def db():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    schema = f"test_{uuid.uuid4().hex[:8]}"
    conn = await psycopg.AsyncConnection.connect(
        url, autocommit=True, row_factory=dict_row, prepare_threshold=None
    )
    await conn.execute(f"CREATE SCHEMA {schema}")
    await conn.execute(f"SET search_path TO {schema}")
    for migration in sorted(Path("migrations").glob("*.sql")):
        await conn.execute(migration.read_text("utf-8"))
    yield Db(conn)
    await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    await conn.close()


async def test_upsert_user_keeps_lang_and_chat_id(db):
    row = await db.upsert_user(id=1, chat_id=1, user_name="anna", full_name="Anna", lang="pl")
    assert row["lang"] == "pl"
    row = await db.upsert_user(id=1, chat_id=None, user_name="anna2", full_name="Anna K", lang="en")
    assert (row["lang"], row["chat_id"], row["user_name"]) == ("pl", 1, "anna2")


async def test_group_members_do_not_collide(db):
    await db.upsert_user(id=1, chat_id=None, user_name="a", full_name="A", lang="en")
    await db.upsert_user(id=2, chat_id=None, user_name="b", full_name="B", lang="en")
    row = await db.upsert_user(id=2, chat_id=2, user_name="b", full_name="B", lang="en")
    assert row["chat_id"] == 2


async def test_schedule_upsert_is_idempotent_and_marks_bot_bookings(db, schedule_response):
    rows = to_rows(schedule_response)
    await db.upsert_schedule(rows)
    await db.upsert_schedule(rows)
    await db.upsert_user(id=5, chat_id=5, user_name="ola", full_name="Ola", lang="pl")
    await db.conn.execute(
        "INSERT INTO reservations"
        " (reservation_id, user_id, club_id, date, time_start, time_end, court)"
        " VALUES ('r1', 5, %s, %s, '18:00', '19:30', 'Badminton 2')",
        (CLUB, DAY),
    )
    result = await db.schedule_for(CLUB, DAY)
    assert len(result) == 4 * 32
    booked = {(r["court"], r["time_slot"]) for r in result if r["bot_user_id"]}
    assert booked == {
        ("Badminton 2", time(18, 0)),
        ("Badminton 2", time(18, 30)),
        ("Badminton 2", time(19, 0)),
    }
    assert next(r for r in result if r["bot_user_id"])["bot_user_name"] == "Ola"


async def test_delete_past_schedule(db, schedule_response):
    await db.upsert_schedule(to_rows(schedule_response))
    await db.delete_past_schedule(date(2026, 10, 9))
    assert await db.schedule_for(CLUB, DAY) == []


async def test_activity_newest_first_and_since(db):
    await db.upsert_user(id=1, chat_id=1, user_name="ola", full_name="Ola", lang="pl")
    for i in range(7):
        await db.add_activity(1, 1, "chat", f"q{i}", f"a{i}")
    await db.add_activity(1, 1, "command", "/show jutro")
    await db.add_activity(1, 99, "chat", "other chat", "x")
    rows = await db.activity(1, 1, "chat")
    assert [r["content"] for r in rows] == ["q6", "q5", "q4", "q3", "q2"]
    future = datetime.now(UTC) + timedelta(minutes=1)
    assert await db.activity(1, 1, "chat", since=future) == []
    assert len(await db.activity(1, 1, "chat", since=datetime(2000, 1, 1, tzinfo=UTC))) == 7
    assert await db.activity_count(1) == 9


async def test_update_user_profile_and_level_check(db):
    await db.upsert_user(id=2, chat_id=2, user_name="k", full_name="Kasia", lang="pl")
    row = await db.update_user(2, memory_consent=True, preferred_name="Kasia", level=3)
    assert (row["memory_consent"], row["preferred_name"], row["level"]) == (True, "Kasia", 3)
    with pytest.raises(psycopg.errors.CheckViolation):
        await db.update_user(2, level=6)
    with pytest.raises(ValueError):
        await db.update_user(2, lang="en")


async def test_forget_user_wipes_activity_and_profile(db):
    await db.upsert_user(id=3, chat_id=3, user_name="m", full_name="M", lang="en")
    await db.update_user(3, memory_consent=True, preferred_name="Max", level=4, onboarding="name")
    await db.add_activity(3, 3, "chat", "q", "a")
    await db.forget_user(3)
    row = await db.update_user(3)
    assert (row["memory_consent"], row["preferred_name"], row["level"], row["onboarding"]) == (
        False,
        None,
        None,
        None,
    )
    assert await db.activity_count(3) == 0


async def test_booking_summary(db):
    await db.upsert_user(id=4, chat_id=4, user_name="b", full_name="B", lang="en")
    assert await db.booking_summary(4) is None
    for rid, day, status in [
        ("r1", DAY, "active"),
        ("r2", DAY + timedelta(days=1), "cancelled"),
        ("r3", DAY - timedelta(days=3), "active"),
    ]:
        await db.conn.execute(
            "INSERT INTO reservations"
            " (reservation_id, user_id, club_id, date, time_start, time_end, court, status)"
            " VALUES (%s, 4, %s, %s, '18:00', '19:30', 'Badminton 2', %s)",
            (rid, CLUB, day, status),
        )
    summary = await db.booking_summary(4)
    assert summary["count"] == 2
    assert (summary["date"], summary["court"], summary["sport"], summary["time_start"]) == (
        DAY,
        "Badminton 2",
        "badminton",
        time(18, 0),
    )


async def test_delete_old_activity(db):
    await db.upsert_user(id=5, chat_id=5, user_name="o", full_name="O", lang="en")
    await db.add_activity(5, 5, "chat", "old", "a")
    await db.conn.execute("UPDATE user_activity SET created = now() - interval '31 days'")
    await db.add_activity(5, 5, "chat", "new", "a")
    await db.delete_old_activity(datetime.now(UTC) - timedelta(days=30))
    assert [r["content"] for r in await db.activity(5, 5, "chat")] == ["new"]


async def test_deleting_user_cascades_to_activity(db):
    await db.upsert_user(id=6, chat_id=6, user_name="d", full_name="D", lang="en")
    await db.add_activity(6, 6, "command", "/show")
    await db.conn.execute("DELETE FROM users WHERE id = 6")
    assert await db.activity_count(6) == 0
