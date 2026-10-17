import os
import uuid
from datetime import date, time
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
    await conn.execute(Path("migrations/001_init.sql").read_text("utf-8"))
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
