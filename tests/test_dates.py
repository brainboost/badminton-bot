from datetime import UTC, date, datetime

import pytest

from badminton_bot.dates import parse, today

WED = date(2026, 10, 7)  # a Wednesday


@pytest.mark.parametrize(
    ("arg", "expected"),
    [
        ("", [WED]),
        ("today", [WED]),
        ("Dziś", [WED]),
        ("сегодня", [WED]),
        ("jutro", [date(2026, 10, 8)]),
        ("tomorrow", [date(2026, 10, 8)]),
        ("послезавтра", [date(2026, 10, 9)]),
        ("friday", [date(2026, 10, 9)]),
        ("Piątek", [date(2026, 10, 9)]),
        ("środa", [WED]),
        ("пн", [date(2026, 10, 12)]),
        ("2026-10-25", [date(2026, 10, 25)]),
        ("25.10", [date(2026, 10, 25)]),
        ("10/25", [date(2026, 10, 25)]),
        ("5.5", [date(2026, 5, 5)]),
        ("05.10", [date(2026, 10, 5), date(2026, 5, 10)]),
        ("25.10.27", [date(2027, 10, 25)]),
        ("25-10-2027", [date(2027, 10, 25)]),
        ("31.02", []),
        ("2026-02-30", []),
        ("xyz", []),
        ("1.2.3.4", []),
    ],
)
def test_parse(arg, expected):
    assert parse(arg, WED) == expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 10, 7, 22, 30, tzinfo=UTC), date(2026, 10, 8)),  # 00:30 CEST
        (datetime(2026, 1, 10, 23, 30, tzinfo=UTC), date(2026, 1, 11)),  # 00:30 CET
        (datetime(2026, 1, 10, 22, 30, tzinfo=UTC), date(2026, 1, 10)),  # 23:30 CET
    ],
)
def test_today_is_warsaw_date(now, expected):
    assert today(now) == expected
