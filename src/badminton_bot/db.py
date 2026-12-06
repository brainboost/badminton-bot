from datetime import date, datetime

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
