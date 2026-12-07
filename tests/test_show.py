from datetime import UTC, date, datetime

import pytest

from badminton_bot import show
from badminton_bot.i18n import t
from badminton_bot.schedule import to_rows

DAY = date(2026, 10, 8)


@pytest.fixture
def rows(schedule_response):
    """Fixture rows for 2026-10-08 shaped like Db.schedule_for output, keyed by sport."""
    out = {}
    for r in to_rows(schedule_response):
        out.setdefault(r["sport"], []).append(
            {
                "court": r["court"],
                "time_slot": r["time_slot"],
                "is_available": r["is_available"],
                "updated": datetime(2026, 10, 8, 8, 40, tzinfo=UTC),
                "bot_user_id": None,
                "bot_user_name": None,
                "bot_username": None,
            }
        )
    return out


class FakeDb:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    async def schedule_for(self, club_id, day, sport="badminton"):
        self.calls.append((day, sport))
        return self.rows.get(sport, []) if day == DAY else []


def grid(text):
    return text.split("<pre>")[1].split("</pre>")[0]


@pytest.mark.parametrize(
    ("arg", "expected"),
    [
        ("", (DAY, "badminton")),
        ("jutro", (date(2026, 10, 9), "badminton")),
        ("padel friday", (date(2026, 10, 9), "padel")),
        ("10.10 Tenis", (date(2026, 10, 10), "tennis")),
        ("05.10", (date(2026, 10, 5), "badminton")),  # ambiguous → DD.MM
        ("tennis", (DAY, "tennis")),
        ("someday", None),
    ],
)
def test_parse_args(arg, expected):
    assert show.parse_args(arg, DAY, "badminton") == expected


def test_render_grid(rows):
    text = show.render(rows["badminton"], DAY, "badminton", "en")
    lines = grid(text).splitlines()
    assert lines[0].endswith("#1 #2 #3 #4")
    assert lines[2].startswith("07:00  ")
    assert grid(text).count("✅") == sum(r["is_available"] for r in rows["badminton"])
    assert text.startswith(t("show_title", "en", date="08.10.2026"))
    assert t("show_legend", "en") in text
    assert text.endswith(t("show_updated", "en", time="08.10 10:40"))  # Warsaw time


def test_render_other_sport_sorts_courts_numerically(rows):
    text = show.render(rows["tennis"], DAY, "tennis", "en")
    assert grid(text).splitlines()[0].endswith("#1 #2 #3 #4 #5")
    assert "08.10.2026 · Tennis" in text


def test_render_bot_bookings_escaped(rows):
    day_rows = rows["badminton"]
    row = next(
        r for r in day_rows if r["court"] == "Badminton 2" and f"{r['time_slot']:%H}" == "18"
    )
    row.update(bot_user_id=5, bot_user_name="<Ola>", bot_username="ola")
    text = show.render(day_rows, DAY, "badminton", "en")
    assert "🏸" in grid(text)
    assert f"<b>&lt;Ola&gt; (@ola)</b>: #2 {row['time_slot']:%H:%M}" in text


async def test_reply_reads_cache_for_sport(rows):
    db = FakeDb(rows)
    text = await show.reply(db, "padel", "pl", DAY, "club", "badminton")
    assert db.calls == [(DAY, "padel")]
    assert text.startswith(t("show_title", "pl", date="08.10.2026 · Padel"))


async def test_reply_outside_cache():
    assert await show.reply(FakeDb({}), "24.12", "en", DAY, "club", "badminton") == t(
        "show_empty", "en", date="24.12.2026"
    )


async def test_reply_bad_date_is_escaped():
    assert await show.reply(FakeDb({}), "<b>", "en", DAY, "club", "badminton") == t(
        "show_bad_date", "en", arg="&lt;b&gt;"
    )
