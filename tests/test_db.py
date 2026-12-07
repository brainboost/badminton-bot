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
    await conn.execute(f"SET search_path TO {schema}, public")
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


def emb(i: int) -> list[float]:
    v = [0.0] * 1024
    v[i] = 1.0
    return v


def doc(name: str, sha: str = "s") -> dict:
    return {
        "name": name,
        "sha256": sha,
        "s3_key": f"k/{name}",
        "kind": "plain",
        "title": name.title(),
        "language": "en",
        "topics": ["rules"],
    }


def chunk(ord: int, text: str, i: int, model: str = "m1", **kw) -> dict:
    return {
        "ord": ord,
        "text": text,
        "context": None,
        "section": None,
        "page": None,
        "embedding": emb(i),
        "embed_model": model,
    } | kw


async def count(db, table: str) -> int:
    cur = await db.conn.execute(f"SELECT count(*) AS n FROM {table}")
    return (await cur.fetchone())["n"]


async def test_replace_document_inserts_and_replaces_by_name(db):
    first = await db.replace_document(doc("laws", "a"), [chunk(0, "one", 0), chunk(1, "two", 1)])
    second = await db.replace_document(doc("laws", "b"), [chunk(0, "three", 2)])
    assert first != second
    assert await count(db, "documents") == 1
    cur = await db.conn.execute("SELECT text FROM chunks")
    assert [r["text"] for r in await cur.fetchall()] == ["three"]
    cur = await db.conn.execute("SELECT chunks FROM documents")
    assert (await cur.fetchone())["chunks"] == 1


async def test_replace_document_replaces_a_differently_named_document(db):
    await db.replace_document(doc("laws-v1", "a"), [chunk(0, "one", 0)])
    await db.replace_document(doc("other", "c"), [chunk(0, "keep", 1)])
    await db.replace_document(doc("laws-v2", "b"), [chunk(0, "two", 2)], replaces="laws-v1")
    cur = await db.conn.execute("SELECT name FROM documents ORDER BY name")
    assert [r["name"] for r in await cur.fetchall()] == ["laws-v2", "other"]
    cur = await db.conn.execute("SELECT text FROM chunks ORDER BY text")
    assert [r["text"] for r in await cur.fetchall()] == ["keep", "two"]


async def test_document_exists_by_sha(db):
    assert not await db.document_exists("abc")
    await db.replace_document(doc("laws", "abc"), [chunk(0, "one", 0)])
    assert await db.document_exists("abc")
    assert not await db.document_exists("zzz")


async def test_hybrid_search_finds_exact_rule_number_via_bm25(db):
    await db.replace_document(
        doc("laws"),
        [
            chunk(0, "Scoring uses rally points to 21.", 0),
            chunk(1, "9.1.3 The server's racket shall be below the waist.", 1),
            chunk(2, "Courts are 13.4 metres long.", 2),
        ],
    )
    await db.vacuum_chunks()
    rows = await db.hybrid_search("9.1.3", None, "m1")
    assert rows[0]["text"].startswith("9.1.3")
    assert rows[0]["name"] == "laws"
    assert rows[0]["title"] == "Laws"


async def test_bm25_ranks_after_vacuum_on_index_built_empty(db):
    await db.replace_document(doc("a", "1"), [chunk(0, "shuttlecock feathers goose", 0)])
    await db.replace_document(
        doc("b", "2"), [chunk(0, "shuttlecock shuttlecock shuttlecock grip tape", 1)]
    )
    await db.vacuum_chunks()
    rows = await db.hybrid_search("shuttlecock", None, "m1")
    assert rows[0]["text"].startswith("shuttlecock shuttlecock")


async def test_hybrid_search_ignores_other_embed_model(db):
    await db.replace_document(doc("laws"), [chunk(0, "alpha", 0, "old"), chunk(1, "beta", 1, "m1")])
    await db.vacuum_chunks()
    rows = await db.hybrid_search("xyzzy", emb(0), "m1")
    assert [r["text"] for r in rows] == ["beta"]


async def test_hybrid_search_vector_only_when_no_word_matches(db):
    await db.replace_document(doc("laws"), [chunk(0, "alpha", 0), chunk(1, "bravo", 1)])
    await db.vacuum_chunks()
    rows = await db.hybrid_search("xyzzy", emb(1), "m1")
    assert rows[0]["text"] == "bravo"
    assert rows[0]["rrf"] > 0


async def test_hybrid_search_caps_results_at_limit(db):
    await db.replace_document(doc("laws"), [chunk(i, f"shuttle rule {i}", i) for i in range(30)])
    await db.vacuum_chunks()
    rows = await db.hybrid_search("shuttle", emb(0), "m1")
    assert len(rows) <= 20
    assert len(await db.hybrid_search("shuttle", emb(0), "m1", limit=5)) <= 5


async def test_hybrid_search_empty_base_returns_empty(db):
    assert await db.hybrid_search("anything", emb(0), "m1") == []
    assert await db.hybrid_search("anything", None, "m1") == []


async def test_rag_evals_insert_and_cleanup(db):
    row = {
        "chunk_ids": [1, 2],
        "context_relevance": 0.9,
        "groundedness": 0.8,
        "answer_relevance": 0.7,
        "top_relevance": 0.95,
        "retried": False,
        "status": "ok",
        "answer_model": "a",
        "judge_model": "j",
        "latency_ms": 120,
    }
    await db.add_rag_eval(row)
    await db.add_rag_eval(row | {"status": "skipped", "context_relevance": None})
    await db.conn.execute(
        "UPDATE rag_evals SET created = now() - interval '31 days'"
        " WHERE id = (SELECT min(id) FROM rag_evals)"
    )
    await db.delete_old_rag_evals(datetime.now(UTC) - timedelta(days=30))
    cur = await db.conn.execute("SELECT status, chunk_ids FROM rag_evals")
    assert await cur.fetchall() == [{"status": "skipped", "chunk_ids": [1, 2]}]
    with pytest.raises(psycopg.errors.CheckViolation):
        await db.add_rag_eval(row | {"status": "bogus"})


async def test_weekly_poll_lifecycle(db):
    assert not await db.weekly_poll_exists("p", DAY)
    assert await db.weekly_poll("p", DAY) is None
    await db.add_weekly_poll("p", DAY, -1, 10)
    await db.add_weekly_poll("p", DAY, -1, 99)  # same slot: ignored
    assert await db.weekly_poll_exists("p", DAY)
    row = await db.weekly_poll("p", DAY)
    assert (row["message_id"], row["closed_at"]) == (10, None)
    await db.close_weekly_poll(row["id"], 9)
    row = await db.weekly_poll("p", DAY)
    assert (row["closed_at"] is not None, row["players"]) == (True, 9)
    assert await db.weekly_poll("p", DAY + timedelta(days=7)) is None  # other weeks are not it


async def test_reservation_add_is_idempotent_and_cancel(db):
    await db.upsert_user(id=1, chat_id=1, user_name="anna", full_name="Anna", lang="pl")
    row = dict(
        reservation_id="r1",
        user_id=1,
        club_id="c",
        sport="badminton",
        location_id="loc1",
        court="Badminton 1",
        date="2026-12-08",
        time_start="08:00:00",
        time_end="09:00:00",
    )
    await db.add_reservation(**row)
    await db.add_reservation(**row)
    await db.cancel_reservation("r1")
    cur = await db.conn.execute("SELECT status FROM reservations")
    assert [r["status"] for r in await cur.fetchall()] == ["cancelled"]
    await db.add_reservation(**{**row, "reservation_id": "r2"})
    await db.add_reservation(**{**row, "reservation_id": "r3"})
    await db.cancel_missing_reservations(1, date(2026, 12, 1), date(2026, 12, 31), ["r3"])
    cur = await db.conn.execute("SELECT reservation_id FROM reservations WHERE status = 'active'")
    assert [r["reservation_id"] for r in await cur.fetchall()] == ["r3"]
    await db.delete_reservations(1)
    cur = await db.conn.execute("SELECT 1 FROM reservations")
    assert await cur.fetchall() == []


# --- booking polls and the roster (docs/superpowers/specs/2026-12-06-play-noshow-polls-design.md)

GAME = date(2026, 12, 12)


async def _user(db, id, name):
    await db.upsert_user(id=id, chat_id=id, user_name=name, full_name=name.title(), lang="en")


async def _book(db, organizer, rid, court, start="19:00", end="21:00", day=GAME, club=CLUB):
    await db.add_reservation(
        reservation_id=rid,
        user_id=organizer,
        club_id=club,
        sport="badminton",
        location_id="loc",
        court=court,
        date=day,
        time_start=start,
        time_end=end,
    )


async def _anchor(db, rid):
    cur = await db.conn.execute("SELECT id FROM reservations WHERE reservation_id = %s", (rid,))
    return (await cur.fetchone())["id"]


async def test_two_courts_of_one_booking_are_one_session(db):
    await _user(db, 1, "anna")
    await _book(db, 1, "r1", "Badminton 1")
    await _book(db, 1, "r2", "Badminton 2")
    found = await db.sessions(club_id=CLUB, sport="badminton", from_day=GAME)
    assert len(found) == 1
    s = found[0]
    assert (s["id"], s["courts"], s["players"], s["organizer_name"]) == (
        await _anchor(db, "r1"),
        ["Badminton 1", "Badminton 2"],
        0,
        "Anna",
    )
    assert await db.session_of(await _anchor(db, "r2")) == s  # any row of it finds the session
    assert await db.session_of_booking("r2") == s  # also by the TwojTenis booking id
    assert await db.session_of_booking("nope") is None


async def test_sessions_filters(db):
    await _user(db, 1, "anna")
    await _user(db, 2, "bob")
    await _book(db, 1, "r1", "Badminton 1")
    await _book(db, 2, "r2", "Badminton 2", start="18:00", end="19:00")
    kw = {"club_id": CLUB, "sport": "badminton", "from_day": GAME}
    assert len(await db.sessions(**kw)) == 2
    assert [s["organizer_name"] for s in await db.sessions(**kw, start=time(18, 0))] == ["Bob"]
    assert [s["organizer_name"] for s in await db.sessions(**kw, organizer="ANNA")] == ["Anna"]
    assert [s["organizer_name"] for s in await db.sessions(**kw, court="2")] == ["Bob"]
    assert await db.sessions(**kw, day=GAME + timedelta(days=1)) == []
    assert await db.sessions(club_id="other", sport="badminton", from_day=GAME) == []
    assert await db.sessions(**{**kw, "from_day": GAME + timedelta(days=1)}) == []


async def test_register_withdraw_and_count(db):
    await _user(db, 1, "anna")
    await _user(db, 2, "bob")
    await _book(db, 1, "r1", "Badminton 1")
    await _book(db, 1, "r2", "Badminton 2")
    anchor = await _anchor(db, "r1")
    assert await db.register_player(anchor, 2) is True
    assert await db.register_player(anchor, 2) is False
    assert await db.register_player(await _anchor(db, "r2"), 2) is False  # same session
    assert [p["user_name"] for p in await db.session_players(anchor)] == ["bob"]
    assert (await db.session_of(anchor))["players"] == 1
    assert [r["reservation_id"] for r in await db.registrations_of(2, GAME)] == [anchor]
    assert await db.withdraw_player(anchor, 2) is True
    assert await db.withdraw_player(anchor, 2) is False
    assert await db.session_players(anchor) == []
    assert await db.register_player(anchor, 2) is True  # re-confirmed


async def test_cancelled_reservations_are_not_sessions(db):
    await _user(db, 1, "anna")
    await _book(db, 1, "r1", "Badminton 1")
    await db.cancel_reservation("r1")
    assert await db.sessions(club_id=CLUB, sport="badminton", from_day=GAME) == []


def _poll_row(anchor, telegram_poll_id="tg1"):
    return dict(
        telegram_poll_id=telegram_poll_id,
        reservation_id=anchor,
        organizer_id=1,
        chat_id=-100,
        message_id=7,
        club_id=CLUB,
        sport="badminton",
        close_at=datetime(2026, 12, 11, 18, 30, tzinfo=UTC),
    )


async def test_booking_poll_lifecycle(db):
    await _user(db, 1, "anna")
    await _user(db, 2, "bob")
    await _book(db, 1, "r1", "Badminton 1")
    anchor = await _anchor(db, "r1")
    assert await db.add_booking_poll(**_poll_row(anchor)) is True
    assert await db.add_booking_poll(**_poll_row(anchor, "tg2")) is False  # one poll per booking
    row = await db.booking_poll_by_telegram_id("tg1")
    close_at = row["close_at"]
    assert (row["reservation_id"], row["closed_at"]) == (anchor, None)
    assert (await db.booking_poll_for_reservation(anchor))["id"] == row["id"]
    assert await db.booking_poll_by_telegram_id("nope") is None
    assert await db.due_booking_polls(close_at - timedelta(minutes=1)) == []
    assert [p["id"] for p in await db.due_booking_polls(close_at)] == [row["id"]]
    await db.upsert_poll_vote(row["id"], 2, "Bob", [0])
    await db.upsert_poll_vote(row["id"], 2, "Bob", [1])  # revote overwrites
    assert [(v["voter_id"], v["option_ids"]) for v in await db.poll_votes(row["id"])] == [(2, [1])]
    await db.upsert_poll_vote(row["id"], 2, "Bob", [])  # retracted
    assert await db.poll_votes(row["id"]) == []
    assert await db.close_booking_poll(row["id"], 5) is True
    assert await db.close_booking_poll(row["id"], 5) is False
    assert await db.due_booking_polls(close_at) == []


async def test_delete_player_data(db):
    await _user(db, 1, "anna")
    await _user(db, 2, "bob")
    await _book(db, 1, "r1", "Badminton 1")
    anchor = await _anchor(db, "r1")
    await db.add_booking_poll(**_poll_row(anchor))
    poll = await db.booking_poll_by_telegram_id("tg1")
    await db.register_player(anchor, 2)
    await db.upsert_poll_vote(poll["id"], 2, "Bob", [0])
    await db.delete_player_data(2)  # a player: votes and registrations go
    assert await db.poll_votes(poll["id"]) == []
    assert await db.session_players(anchor) == []
    assert await db.booking_poll_by_telegram_id("tg1") is not None
    await db.delete_player_data(1)  # the organizer: their polls go too
    assert await db.booking_poll_by_telegram_id("tg1") is None


async def test_the_anchor_does_not_move_when_its_court_is_cancelled(db):
    await _user(db, 1, "anna")
    await _book(db, 1, "r1", "Badminton 1")
    await _book(db, 1, "r2", "Badminton 2")
    anchor = await _anchor(db, "r1")
    assert await db.add_booking_poll(**_poll_row(anchor)) is True
    await db.cancel_reservation("r1")
    game = await db.session_of_booking("r2")
    assert (game["id"], game["courts"]) == (anchor, ["Badminton 2"])
    assert await db.booking_poll_for_reservation(game["id"]) is not None
