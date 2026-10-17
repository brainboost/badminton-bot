import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

WARSAW = ZoneInfo("Europe/Warsaw")

_OFFSETS = {
    **dict.fromkeys(("today", "dziś", "dzis", "dzisiaj", "сегодня"), 0),
    **dict.fromkeys(("tomorrow", "jutro", "завтра"), 1),
    **dict.fromkeys(("pojutrze", "послезавтра"), 2),
}
_WEEKDAYS = [  # Monday first
    {"monday", "mon", "poniedziałek", "poniedzialek", "pon", "понедельник", "пн"},
    {"tuesday", "tue", "wtorek", "wt", "вторник", "вт"},
    {"wednesday", "wed", "środa", "sroda", "śr", "sr", "среда", "ср"},
    {"thursday", "thu", "czwartek", "czw", "четверг", "чт"},
    {"friday", "fri", "piątek", "piatek", "pt", "пятница", "пт"},
    {"saturday", "sat", "sobota", "sob", "суббота", "сб"},
    {"sunday", "sun", "niedziela", "nd", "ndz", "воскресенье", "вс"},
]
_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_NUM = re.compile(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{4}|\d{2}))?")


def today(now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(WARSAW).date()


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def parse(arg: str, today: date) -> list[date]:
    s = arg.strip().lower()
    if not s:
        return [today]
    if s in _OFFSETS:
        return [today + timedelta(days=_OFFSETS[s])]
    for weekday, names in enumerate(_WEEKDAYS):
        if s in names:
            return [today + timedelta(days=(weekday - today.weekday()) % 7)]
    if m := _ISO.fullmatch(s):
        d = _date(*map(int, m.groups()))
        return [d] if d else []
    if not (m := _NUM.fullmatch(s)):
        return []
    a, b, c = m.groups()
    year = today.year if c is None else int(c) + (2000 if len(c) == 2 else 0)
    candidates = [_date(year, int(b), int(a)), _date(year, int(a), int(b))]  # DD.MM, MM.DD
    return [d for d in dict.fromkeys(candidates) if d]
