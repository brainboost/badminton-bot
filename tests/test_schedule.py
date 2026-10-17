from datetime import date, time, timedelta

from badminton_bot.schedule import refresh, to_rows

CLUB = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"


def test_to_rows_flattens_every_court_and_slot(schedule_response):
    rows = to_rows(schedule_response)
    assert len(rows) == 14 * 32
    first = rows[0]
    assert first == {
        "club_id": CLUB,
        "sport": "badminton",
        "date": date(2026, 10, 8),
        "court": "Badminton 1",
        "location_id": "8b23bc3b-14c4-4855-ac8d-a5db4f0d6c4b",
        "time_slot": time(7, 0),
        "is_available": False,
    }
    badminton = [r for r in rows if r["sport"] == "badminton"]
    assert {r["court"] for r in badminton} == {f"Badminton {n}" for n in range(1, 5)}
    assert sum(r["is_available"] for r in badminton) == 16 + 18 + 12 + 16


class RecordingDb:
    def __init__(self):
        self.upserts, self.deleted_before = [], None

    async def upsert_schedule(self, rows):
        self.upserts.append(rows)

    async def delete_past_schedule(self, today):
        self.deleted_before = today


async def test_refresh_fetches_today_plus_seven_days(schedule_response):
    db, asked = RecordingDb(), []

    async def fetch(day):
        asked.append(day)
        return schedule_response

    today = date(2026, 10, 8)
    written = await refresh(db, fetch, today, pause=0)
    assert asked == [today + timedelta(days=i) for i in range(8)]
    assert written == 8 * 14 * 32
    assert len(db.upserts) == 8
    assert db.deleted_before == today
