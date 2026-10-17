import asyncio
from datetime import date, time, timedelta


def to_rows(resp: dict) -> list[dict]:
    """twojtenis_mcp get_club_schedule response → club_schedules rows."""
    data = resp["data"]
    day = date.fromisoformat(data["date"])
    return [
        {
            "club_id": data["club_id"],
            "sport": court["sport"],
            "date": day,
            "court": court["location_name"],
            "location_id": court["location_id"],
            "time_slot": time.fromisoformat(slot["start"]),
            "is_available": slot["available"],
        }
        for court in data["availability"]
        for slot in court["slots"]
    ]


async def refresh(db, fetch, today: date, *, days: int = 8, pause: float = 3.0) -> int:
    """Cache today..today+days-1 into club_schedules; drop past days."""
    written = 0
    for offset in range(days):
        if offset:
            await asyncio.sleep(pause)  # be gentle with TwojTenis, as n8n was
        rows = to_rows(await fetch(today + timedelta(days=offset)))
        await db.upsert_schedule(rows)
        written += len(rows)
    await db.delete_past_schedule(today)
    return written
