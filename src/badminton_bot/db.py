from datetime import date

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
