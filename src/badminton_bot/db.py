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


_PROFILE_FIELDS = ("memory_consent", "preferred_name", "level", "onboarding")

_BOOKING_SUMMARY = """
SELECT count(*) OVER () AS count, date, court, sport, time_start
FROM reservations
WHERE user_id = %s AND status <> 'cancelled'
ORDER BY date DESC, time_start DESC
LIMIT 1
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
