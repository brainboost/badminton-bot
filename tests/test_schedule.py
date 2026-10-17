from datetime import date, time

from badminton_bot.schedule import to_rows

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
