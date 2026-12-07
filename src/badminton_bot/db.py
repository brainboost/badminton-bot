from datetime import date, datetime, time

from psycopg import AsyncConnection
from psycopg.rows import dict_row

_UPSERT_USER = """
INSERT INTO users (id, chat_id, user_name, full_name, lang)
VALUES (%(id)s, %(chat_id)s, %(user_name)s, %(full_name)s, %(lang)s)
ON CONFLICT (id) DO UPDATE SET
    chat_id = COALESCE(EXCLUDED.chat_id, users.chat_id),
    user_name = EXCLUDED.user_name,
    full_name = EXCLUDED.full_name,
    updated = now()
RETURNING *
"""

_SCHEDULE_FOR = """
SELECT cs.court, cs.time_slot, cs.is_available, cs.updated,
       r.user_id AS bot_user_id, u.full_name AS bot_user_name, u.user_name AS bot_username
FROM club_schedules cs
LEFT JOIN reservations r
       ON r.club_id = cs.club_id AND r.date = cs.date AND r.court = cs.court
      AND cs.time_slot >= r.time_start AND cs.time_slot < r.time_end
      AND r.status <> 'cancelled'
LEFT JOIN users u ON u.id = r.user_id
WHERE cs.club_id = %(club_id)s AND cs.date = %(day)s AND cs.sport = %(sport)s
ORDER BY cs.time_slot, cs.court
"""

_UPSERT_SLOT = """
INSERT INTO club_schedules (club_id, sport, date, court, location_id, time_slot, is_available)
VALUES (%(club_id)s, %(sport)s, %(date)s, %(court)s, %(location_id)s, %(time_slot)s,
        %(is_available)s)
ON CONFLICT (club_id, date, location_id, time_slot) DO UPDATE SET
    sport = EXCLUDED.sport, court = EXCLUDED.court,
    is_available = EXCLUDED.is_available, updated = now()
"""


_ADD_RESERVATION = """
INSERT INTO reservations (reservation_id, user_id, club_id, sport, location_id, court, date,
                          time_start, time_end)
VALUES (%(reservation_id)s, %(user_id)s, %(club_id)s, %(sport)s, %(location_id)s, %(court)s,
        %(date)s, %(time_start)s, %(time_end)s)
ON CONFLICT (reservation_id) DO NOTHING
"""

_CANCEL_RESERVATION = """
UPDATE reservations SET status = 'cancelled', updated = now() WHERE reservation_id = %s
"""

_CANCEL_MISSING = """
UPDATE reservations SET status = 'cancelled', updated = now()
WHERE user_id = %s AND status = 'active' AND date BETWEEN %s AND %s
  AND NOT (reservation_id = ANY(%s::text[]))
"""

_PROFILE_FIELDS = ("memory_consent", "preferred_name", "level", "onboarding")

_BOOKING_SUMMARY = """
SELECT count(*) OVER () AS count, date, court, sport, time_start
FROM reservations
WHERE user_id = %s AND status <> 'cancelled'
ORDER BY date DESC, time_start DESC
LIMIT 1
"""

# A session: the organizer's active rows with the same club, sport, date and start time.
# `id` is the anchor: lowest id of all the rows, cancelled too, so it never moves.
# `players` counts confirmed registrations on any row.
_SESSION_COLUMNS = """
SELECT (SELECT min(a.id) FROM reservations a
         WHERE (a.user_id, a.club_id, a.sport, a.date, a.time_start)
             = (r.user_id, r.club_id, r.sport, r.date, r.time_start)) AS id,
       r.user_id AS organizer_id, u.full_name AS organizer_name,
       u.user_name AS organizer_username, u.lang AS organizer_lang, r.club_id, r.sport, r.date,
       r.time_start, max(r.time_end) AS time_end, array_agg(r.court ORDER BY r.court) AS courts,
       (SELECT count(*) FROM match_registrations mr
          JOIN reservations x ON x.id = mr.reservation_id
         WHERE mr.status = 'confirmed' AND x.user_id = r.user_id AND x.club_id = r.club_id
           AND x.sport = r.sport AND x.date = r.date AND x.time_start = r.time_start) AS players
FROM reservations r JOIN users u ON u.id = r.user_id
"""
_SESSION_GROUP = """
GROUP BY r.user_id, u.full_name, u.user_name, u.lang, r.club_id, r.sport, r.date, r.time_start
"""

_SESSIONS = (
    _SESSION_COLUMNS
    + """
WHERE r.status = 'active' AND r.club_id = %(club_id)s AND r.sport = %(sport)s
  AND r.date >= %(from_day)s
  AND (%(day)s::date IS NULL OR r.date = %(day)s)
  AND (%(start)s::time IS NULL OR r.time_start = %(start)s)
  AND (%(organizer)s::text IS NULL OR lower(u.user_name) = lower(%(organizer)s))
"""
    + _SESSION_GROUP
    + """
HAVING %(court)s::text IS NULL OR bool_or(r.court ILIKE '%% ' || %(court)s)
ORDER BY r.date, r.time_start, u.full_name
"""
)

_SAME_SESSION = """
(r.user_id, r.club_id, r.sport, r.date, r.time_start) =
    (SELECT user_id, club_id, sport, date, time_start FROM reservations WHERE id = %s)
"""

_SESSION_OF = _SESSION_COLUMNS + "WHERE r.status = 'active' AND " + _SAME_SESSION + _SESSION_GROUP
_SESSION_OF_BOOKING = (
    _SESSION_COLUMNS
    + "WHERE r.status = 'active' AND "
    + _SAME_SESSION.replace("WHERE id = %s", "WHERE reservation_id = %s")
    + _SESSION_GROUP
)

# ids of every row of the session a reservation belongs to, whatever its status
_SESSION_ROWS = """
SELECT r.id FROM reservations r WHERE
    (r.user_id, r.club_id, r.sport, r.date, r.time_start) =
    (SELECT user_id, club_id, sport, date, time_start FROM reservations WHERE id = %s)
"""

_REGISTERED = (
    "SELECT 1 FROM match_registrations mr WHERE mr.status = 'confirmed' AND mr.player_id = %s"
    " AND mr.reservation_id IN (" + _SESSION_ROWS + ")"
)
# the placeholders of _REGISTERED are (player_id, reservation_id); callers pass them that way
_REGISTER = """
INSERT INTO match_registrations (reservation_id, player_id) VALUES (%s, %s)
ON CONFLICT (reservation_id, player_id)
DO UPDATE SET status = 'confirmed', registered_at = now()
"""
_WITHDRAW = (
    "UPDATE match_registrations SET status = 'cancelled'"
    " WHERE status = 'confirmed' AND player_id = %s AND reservation_id IN (" + _SESSION_ROWS + ")"
)
_SESSION_PLAYERS = (
    "SELECT DISTINCT u.id, u.full_name, u.user_name FROM match_registrations mr"
    " JOIN users u ON u.id = mr.player_id WHERE mr.status = 'confirmed'"
    " AND mr.reservation_id IN (" + _SESSION_ROWS + ") ORDER BY u.full_name, u.id"
)
_REGISTRATIONS_OF = (
    _SESSION_COLUMNS
    + """
WHERE r.status = 'active' AND (r.user_id, r.club_id, r.sport, r.date, r.time_start) IN (
    SELECT x.user_id, x.club_id, x.sport, x.date, x.time_start
    FROM match_registrations mr JOIN reservations x ON x.id = mr.reservation_id
    WHERE mr.player_id = %s AND mr.status = 'confirmed' AND x.date >= %s)
"""
    + _SESSION_GROUP
    + " ORDER BY r.date, r.time_start"
)

BM25_INDEX = "chunks_bm25"  # spelled the same in migrations/003_rag.sql

_INSERT_DOCUMENT = """
INSERT INTO documents (name, sha256, s3_key, kind, title, language, topics, chunks)
VALUES (%(name)s, %(sha256)s, %(s3_key)s, %(kind)s, %(title)s, %(language)s, %(topics)s,
        %(chunks)s)
RETURNING id
"""

_INSERT_CHUNK = """
INSERT INTO chunks (document_id, ord, text, context, section, page, tsv, embedding, embed_model)
SELECT %(document_id)s, %(ord)s, %(text)s, %(context)s, %(section)s, %(page)s,
       to_tsvector('english', %(title)s || ' ' || coalesce(%(section)s, '') || ' '
                              || coalesce(%(context)s, '') || ' ' || %(text)s),
       %(embedding)s::vector, %(embed_model)s
"""

# Reciprocal rank fusion (k = 60) of a vector list and a BM25 list, CANDIDATES deep each.
# lakebase_bm25 scores are negative (lower = better); 0 means no word matched.
_HYBRID_SEARCH = f"""
WITH vector_ranked AS (
    SELECT id, row_number() OVER (ORDER BY dist) AS rank
    FROM (
        SELECT id, embedding <=> %(emb)s::vector AS dist
        FROM chunks
        WHERE embed_model = %(model)s AND %(emb)s::vector IS NOT NULL
        ORDER BY dist
        LIMIT %(limit)s
    ) nearest
), keyword_ranked AS (
    SELECT id, row_number() OVER (ORDER BY score) AS rank
    FROM (
        SELECT id, tsv <@> to_bm25query(to_tsvector('english', %(q)s), '{BM25_INDEX}') AS score
        FROM chunks
        ORDER BY score
        LIMIT %(limit)s
    ) best
    WHERE score < 0
)
SELECT c.id, c.document_id, d.name, c.text, c.context, c.section, c.page, d.title,
       (coalesce(1.0 / (60 + v.rank), 0) + coalesce(1.0 / (60 + k.rank), 0))::float AS rrf
FROM chunks c
JOIN documents d ON d.id = c.document_id
LEFT JOIN vector_ranked v ON v.id = c.id
LEFT JOIN keyword_ranked k ON k.id = c.id
WHERE v.id IS NOT NULL OR k.id IS NOT NULL
ORDER BY rrf DESC, c.id
LIMIT %(pool)s
"""

_RAG_EVAL_COLUMNS = (
    "chunk_ids",
    "context_relevance",
    "groundedness",
    "answer_relevance",
    "top_relevance",
    "retried",
    "status",
    "answer_model",
    "judge_model",
    "latency_ms",
)


def _vector(values: list[float] | None) -> str | None:
    """pgvector text literal; avoids the pgvector Python package."""
    return None if values is None else "[" + ",".join(map(str, values)) + "]"


class PerCallDb:
    """A fresh connection for every call, closed after it. For long jobs (ingestion): minutes of
    LLM calls between two queries leave a held connection idle, and Neon drops it ("SSL
    connection has been closed unexpectedly"). Offers whatever `Db` offers."""

    def __init__(self, url: str):
        self.url = url

    def __getattr__(self, name: str):
        async def call(*args, **kwargs):
            db = await Db.connect(self.url)
            try:
                return await getattr(db, name)(*args, **kwargs)
            finally:
                await db.close()

        return call


class Db:
    def __init__(self, conn: AsyncConnection):
        self.conn = conn

    @classmethod
    async def connect(cls, url: str) -> "Db":
        # prepare_threshold=None: Neon's pooled endpoint is PgBouncer in transaction mode.
        conn = await AsyncConnection.connect(
            url, autocommit=True, row_factory=dict_row, prepare_threshold=None
        )
        return cls(conn)

    async def close(self) -> None:
        await self.conn.close()

    async def upsert_user(
        self, *, id: int, chat_id: int | None, user_name: str | None, full_name: str, lang: str
    ) -> dict:
        cur = await self.conn.execute(
            _UPSERT_USER,
            {
                "id": id,
                "chat_id": chat_id,
                "user_name": user_name,
                "full_name": full_name,
                "lang": lang,
            },
        )
        return await cur.fetchone()

    async def schedule_for(self, club_id: str, day: date, sport: str = "badminton") -> list[dict]:
        cur = await self.conn.execute(
            _SCHEDULE_FOR, {"club_id": club_id, "day": day, "sport": sport}
        )
        return await cur.fetchall()

    async def upsert_schedule(self, rows: list[dict]) -> None:
        if rows:
            async with self.conn.cursor() as cur:
                await cur.executemany(_UPSERT_SLOT, rows)

    async def delete_past_schedule(self, today: date) -> None:
        await self.conn.execute("DELETE FROM club_schedules WHERE date < %s", (today,))

    async def update_user(self, user_id: int, **fields) -> dict:
        """Set profile fields (consent, name, level, onboarding); no fields just returns the row."""
        if unknown := fields.keys() - set(_PROFILE_FIELDS):
            raise ValueError(f"not a profile field: {sorted(unknown)}")
        # Column names come from the whitelist above, never from input.
        sets = "".join(f"{name} = %({name})s, " for name in fields)
        cur = await self.conn.execute(
            f"UPDATE users SET {sets}updated = now() WHERE id = %(id)s RETURNING *",
            {**fields, "id": user_id},
        )
        return await cur.fetchone()

    async def add_activity(
        self, user_id: int, chat_id: int, kind: str, content: str, reply: str | None = None
    ) -> None:
        await self.conn.execute(
            "INSERT INTO user_activity (user_id, chat_id, kind, content, reply)"
            " VALUES (%s, %s, %s, %s, %s)",
            (user_id, chat_id, kind, content, reply),
        )

    async def activity(
        self,
        user_id: int,
        chat_id: int,
        kind: str,
        *,
        since: datetime | None = None,
        limit: int = 5,
    ) -> list[dict]:
        """Newest first. With `since`: every row from then on; otherwise the last `limit`."""
        where = "user_id = %s AND chat_id = %s AND kind = %s"
        if since is not None:
            cur = await self.conn.execute(
                f"SELECT * FROM user_activity WHERE {where} AND created >= %s"
                " ORDER BY created DESC, id DESC",
                (user_id, chat_id, kind, since),
            )
        else:
            cur = await self.conn.execute(
                f"SELECT * FROM user_activity WHERE {where}"
                " ORDER BY created DESC, id DESC LIMIT %s",
                (user_id, chat_id, kind, limit),
            )
        return await cur.fetchall()

    async def activity_count(self, user_id: int) -> int:
        cur = await self.conn.execute(
            "SELECT count(*) AS n FROM user_activity WHERE user_id = %s", (user_id,)
        )
        return (await cur.fetchone())["n"]

    async def add_reservation(self, **row) -> None:
        """Mirror a booking made through the bot (/show marks it 🏸)."""
        await self.conn.execute(_ADD_RESERVATION, row)

    async def cancel_reservation(self, reservation_id: str) -> None:
        await self.conn.execute(_CANCEL_RESERVATION, (reservation_id,))

    async def cancel_missing_reservations(
        self, user_id: int, first: date, last: date, live_ids: list[str]
    ) -> None:
        """Mirror cancellations made outside the bot."""
        await self.conn.execute(_CANCEL_MISSING, (user_id, first, last, live_ids))

    async def delete_reservations(self, user_id: int) -> None:
        await self.conn.execute("DELETE FROM reservations WHERE user_id = %s", (user_id,))

    async def booking_summary(self, user_id: int) -> dict | None:
        """Bookings made through the bot: count and the latest one; None if there are none."""
        cur = await self.conn.execute(_BOOKING_SUMMARY, (user_id,))
        return await cur.fetchone()

    async def forget_user(self, user_id: int) -> None:
        async with self.conn.transaction():
            await self.conn.execute("DELETE FROM user_activity WHERE user_id = %s", (user_id,))
            await self.update_user(
                user_id, memory_consent=False, preferred_name=None, level=None, onboarding=None
            )

    async def delete_old_activity(self, before: datetime) -> None:
        await self.conn.execute("DELETE FROM user_activity WHERE created < %s", (before,))

    async def documents(self) -> list[dict]:
        cur = await self.conn.execute(
            "SELECT name, title, kind, language, chunks, created FROM documents "
            "ORDER BY created DESC, name"
        )
        return await cur.fetchall()

    async def document_exists(self, sha256: str) -> bool:
        cur = await self.conn.execute("SELECT 1 FROM documents WHERE sha256 = %s", (sha256,))
        return await cur.fetchone() is not None

    async def replace_document(
        self, doc: dict, chunks: list[dict], replaces: str | None = None
    ) -> int:
        """Swap in a document (and its chunks) by name, in one transaction. `replaces` also
        drops an older version stored under a different name."""
        async with self.conn.transaction():
            await self.conn.execute(
                "DELETE FROM documents WHERE name = %s OR name = %s", (doc["name"], replaces)
            )
            cur = await self.conn.execute(_INSERT_DOCUMENT, {**doc, "chunks": len(chunks)})
            doc_id = (await cur.fetchone())["id"]
            async with self.conn.cursor() as cur:
                await cur.executemany(
                    _INSERT_CHUNK,
                    [
                        {
                            **c,
                            "document_id": doc_id,
                            "title": doc["title"],
                            "embedding": _vector(c["embedding"]),
                        }
                        for c in chunks
                    ],
                )
        return doc_id

    async def hybrid_search(
        self,
        query: str,
        embedding: list[float] | None,
        embed_model: str,
        limit: int = 20,
        pool: int | None = None,
    ) -> list[dict]:
        """RRF of vector and BM25 rankings, best first. `limit` is the depth of each list; `pool`
        caps the fused rows returned (default: both lists whole, so up to 2 x limit)."""
        cur = await self.conn.execute(
            _HYBRID_SEARCH,
            {
                "q": query,
                "emb": _vector(embedding),
                "model": embed_model,
                "limit": limit,
                "pool": pool or 2 * limit,
            },
        )
        return await cur.fetchall()

    async def vacuum_chunks(self) -> None:
        # lakebase_bm25 refreshes corpus statistics only on VACUUM.
        await self.conn.execute("VACUUM ANALYZE chunks")

    async def add_rag_eval(self, row: dict) -> None:
        cols = ", ".join(_RAG_EVAL_COLUMNS)
        marks = ", ".join(f"%({c})s" for c in _RAG_EVAL_COLUMNS)
        await self.conn.execute(f"INSERT INTO rag_evals ({cols}) VALUES ({marks})", row)

    async def delete_old_rag_evals(self, before: datetime) -> None:
        await self.conn.execute("DELETE FROM rag_evals WHERE created < %s", (before,))

    async def weekly_poll_exists(self, poll_id: str, slot: date) -> bool:
        cur = await self.conn.execute(
            "SELECT 1 FROM weekly_polls WHERE poll_id = %s AND slot_date = %s", (poll_id, slot)
        )
        return await cur.fetchone() is not None

    async def add_weekly_poll(
        self, poll_id: str, slot: date, chat_id: int, message_id: int
    ) -> None:
        await self.conn.execute(
            "INSERT INTO weekly_polls (poll_id, slot_date, chat_id, message_id)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (poll_id, slot_date) DO NOTHING",
            (poll_id, slot, chat_id, message_id),
        )

    async def weekly_poll(self, poll_id: str, slot: date) -> dict | None:
        """The row for this game day, open (`closed_at` is None) or closed; None if never posted."""
        cur = await self.conn.execute(
            "SELECT * FROM weekly_polls WHERE poll_id = %s AND slot_date = %s", (poll_id, slot)
        )
        return await cur.fetchone()

    async def close_weekly_poll(self, row_id: int, players: int | None) -> None:
        await self.conn.execute(
            "UPDATE weekly_polls SET closed_at = now(), players = %s WHERE id = %s",
            (players, row_id),
        )

    # --- booking polls and the roster (spec 2026-12-06-play-noshow-polls-design.md)
    # A session is one organizer's active reservation rows at the same club, sport, date and start
    # time (a bulk booking is several rows). Its anchor is the lowest id; registrations may sit on
    # any row of the session, so every roster query goes through the session key.

    async def sessions(
        self,
        *,
        club_id: str,
        sport: str,
        from_day: date,
        day: date | None = None,
        start: time | None = None,
        organizer: str | None = None,
        court: str | None = None,
    ) -> list[dict]:
        params = dict(
            club_id=club_id,
            sport=sport,
            from_day=from_day,
            day=day,
            start=start,
            organizer=organizer,
            court=court,
        )
        cur = await self.conn.execute(_SESSIONS, params)
        return await cur.fetchall()

    async def session_of(self, reservation_id: int) -> dict | None:
        """The session this reservation row belongs to; None if it is cancelled or unknown."""
        cur = await self.conn.execute(_SESSION_OF, (reservation_id,))
        return await cur.fetchone()

    async def session_of_booking(self, booking_id: str) -> dict | None:
        """The session a TwojTenis booking id belongs to (as /book stored it)."""
        cur = await self.conn.execute(_SESSION_OF_BOOKING, (booking_id,))
        return await cur.fetchone()

    async def register_player(self, reservation_id: int, player_id: int) -> bool:
        """False if the player is already confirmed for the session (on any of its rows)."""
        async with self.conn.transaction():
            cur = await self.conn.execute(_REGISTERED, (player_id, reservation_id))
            if await cur.fetchone():
                return False
            await self.conn.execute(_REGISTER, (reservation_id, player_id))
            return True

    async def withdraw_player(self, reservation_id: int, player_id: int) -> bool:
        cur = await self.conn.execute(_WITHDRAW, (player_id, reservation_id))
        return cur.rowcount > 0

    async def registrations_of(self, player_id: int, from_day: date) -> list[dict]:
        """The sessions the player is confirmed for, from `from_day`; `reservation_id` = anchor."""
        cur = await self.conn.execute(_REGISTRATIONS_OF, (player_id, from_day))
        return [{**row, "reservation_id": row["id"]} for row in await cur.fetchall()]

    async def session_players(self, reservation_id: int) -> list[dict]:
        cur = await self.conn.execute(_SESSION_PLAYERS, (reservation_id,))
        return await cur.fetchall()

    async def add_booking_poll(
        self,
        *,
        telegram_poll_id: str,
        reservation_id: int,
        organizer_id: int,
        chat_id: int,
        message_id: int,
        club_id: str,
        sport: str,
        close_at: datetime,
    ) -> bool:
        """False if the booking already has a poll."""
        cur = await self.conn.execute(
            "INSERT INTO booking_polls (telegram_poll_id, reservation_id, organizer_id, chat_id,"
            " message_id, club_id, sport, close_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (
                telegram_poll_id,
                reservation_id,
                organizer_id,
                chat_id,
                message_id,
                club_id,
                sport,
                close_at,
            ),
        )
        return cur.rowcount == 1

    async def booking_poll_by_telegram_id(self, telegram_poll_id: str) -> dict | None:
        cur = await self.conn.execute(
            "SELECT * FROM booking_polls WHERE telegram_poll_id = %s", (telegram_poll_id,)
        )
        return await cur.fetchone()

    async def booking_poll_for_reservation(self, reservation_id: int) -> dict | None:
        cur = await self.conn.execute(
            "SELECT * FROM booking_polls WHERE reservation_id = %s", (reservation_id,)
        )
        return await cur.fetchone()

    async def upsert_poll_vote(
        self, poll_id: int, voter_id: int, voter_name: str, option_ids: list[int]
    ) -> None:
        """A retracted vote (no options) deletes the row."""
        if not option_ids:
            await self.conn.execute(
                "DELETE FROM poll_votes WHERE poll_id = %s AND voter_id = %s", (poll_id, voter_id)
            )
            return
        await self.conn.execute(
            "INSERT INTO poll_votes (poll_id, voter_id, voter_name, option_ids)"
            " VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (poll_id, voter_id) DO UPDATE SET"
            " voter_name = EXCLUDED.voter_name, option_ids = EXCLUDED.option_ids, updated = now()",
            (poll_id, voter_id, voter_name, option_ids),
        )

    async def poll_votes(self, poll_id: int) -> list[dict]:
        cur = await self.conn.execute(
            "SELECT voter_id, voter_name, option_ids FROM poll_votes WHERE poll_id = %s"
            " ORDER BY updated, voter_id",
            (poll_id,),
        )
        return await cur.fetchall()

    async def due_booking_polls(self, now: datetime) -> list[dict]:
        cur = await self.conn.execute(
            "SELECT * FROM booking_polls WHERE closed_at IS NULL AND close_at <= %s"
            " ORDER BY close_at",
            (now,),
        )
        return await cur.fetchall()

    async def close_booking_poll(self, poll_id: int, players: int) -> bool:
        """False if it was already closed."""
        cur = await self.conn.execute(
            "UPDATE booking_polls SET closed_at = now(), players = %s"
            " WHERE id = %s AND closed_at IS NULL",
            (players, poll_id),
        )
        return cur.rowcount == 1

    async def delete_player_data(self, user_id: int) -> None:
        """Votes, registrations and the polls this user organized (/forgetme)."""
        async with self.conn.transaction():
            await self.conn.execute("DELETE FROM poll_votes WHERE voter_id = %s", (user_id,))
            await self.conn.execute(
                "DELETE FROM match_registrations WHERE player_id = %s", (user_id,)
            )
            await self.conn.execute("DELETE FROM booking_polls WHERE organizer_id = %s", (user_id,))
