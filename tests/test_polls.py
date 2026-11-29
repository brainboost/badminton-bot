from datetime import UTC, date, datetime

from badminton_bot import polls

T = polls.TEMPLATES["sat-badminton"]


def test_slot_date_from_sunday_evening():
    # Sunday 20:00 Warsaw (winter, UTC+1) and summer (UTC+2): the coming Saturday.
    assert polls.slot_date(T, datetime(2026, 11, 29, 19, 0, tzinfo=UTC)) == date(2026, 12, 5)
    assert polls.slot_date(T, datetime(2026, 7, 5, 18, 0, tzinfo=UTC)) == date(2026, 7, 11)


def test_slot_date_on_game_day_is_today():
    assert polls.slot_date(T, datetime(2026, 11, 28, 11, 0, tzinfo=UTC)) == date(2026, 11, 28)


def test_build_poll():
    body = polls.build_poll(T, date(2026, 11, 28), -100)
    assert body["chat_id"] == -100
    assert body["question"] == "Błonia Sport, two courts\n\n28.11 19:00-21:00"
    assert len(body["question"]) <= 300
    assert [o["text"] for o in body["options"]] == ["Yes ✅", "Yes +1 ✅✅", "No 😠"]
    assert body["is_anonymous"] is False
    assert body["allows_multiple_answers"] is False


def test_players_weights():
    assert polls.players(T, [7, 1, 3]) == 9
    assert polls.players(T, [0, 0, 0]) == 0


def test_verdict_thresholds():
    # Two courts: capacity 8.
    got = {n: polls.verdict(T, n) for n in (0, 4, 5, 7, 8, 10, 11, 12)}
    assert got == {
        0: "cancel",
        4: "cancel",
        5: "under",
        7: "under",
        8: "ok",
        10: "ok",
        11: "borderline",
        12: "book",
    }


def test_admin_text_under_capacity_has_no_negative_extra():
    text = polls.admin_text(T, date(2026, 11, 28), 6)
    assert text == T.texts["under"].format(date="28.11", players=6, courts=2, capacity=8, extra=-2)
    assert "-2" not in text and "6 players" in text


def test_admin_text_example():
    text = polls.admin_text(T, date(2026, 11, 28), 9)
    assert text == T.texts["ok"].format(date="28.11", players=9, courts=2, capacity=8, extra=1)
    assert "28.11" in text and "9" in text and "8" in text
