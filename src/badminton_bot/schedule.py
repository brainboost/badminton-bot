from datetime import date, time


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
