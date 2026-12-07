"""/show [date] [sport]: one day's court grid from the club_schedules cache (never live)."""

import html
import re
from datetime import date

from . import dates
from .i18n import t

SPORTS = {
    **dict.fromkeys(("badminton", "бадминтон"), "badminton"),
    **dict.fromkeys(("tennis", "tenis", "теннис"), "tennis"),
    **dict.fromkeys(("padel", "падел"), "padel"),
}


def parse_args(arg: str, today: date, default_sport: str) -> tuple[date, str] | None:
    """Date and sport words in any order; today and the default sport when omitted."""
    sport, rest = default_sport, []
    for word in arg.split():
        if word.lower() in SPORTS:
            sport = SPORTS[word.lower()]
        else:
            rest.append(word)
    days = dates.parse(" ".join(rest), today)
    # ponytail: ambiguous 05.10 means DD.MM; add n8n's date-choice keyboard if users trip on it
    return (days[0], sport) if days else None


async def reply(db, arg: str, lang: str, today: date, club_id: str, default_sport: str) -> str:
    if not (parsed := parse_args(arg, today, default_sport)):
        return t("show_bad_date", lang, arg=html.escape(arg))
    day, sport = parsed
    return render(await db.schedule_for(club_id, day, sport), day, sport, lang)


def _court_key(court: str) -> tuple[int, str]:
    m = re.search(r"\d+$", court)
    return (int(m.group()) if m else 0, court)


def _short(court: str) -> str:
    m = re.search(r"\d+$", court)
    return f"#{m.group()}" if m else court


def render(rows: list[dict], day: date, sport: str, lang: str) -> str:
    label = f"{day:%d.%m.%Y}" + ("" if sport == "badminton" else f" · {sport.capitalize()}")
    if not rows:
        return t("show_empty", lang, date=label)
    courts = sorted({r["court"] for r in rows}, key=_court_key)
    slots = sorted({r["time_slot"] for r in rows})
    cells = {(r["time_slot"], r["court"]): r for r in rows}

    lines = ["🕓     " + " ".join(_short(c) for c in courts), "─" * 7 + "────" * len(courts)]
    for slot in slots:
        marks = []
        for court in courts:
            r = cells.get((slot, court))
            if r is None:
                marks.append("⬜")
            elif r["bot_user_id"]:  # bot booking wins: covers the window before the next refresh
                marks.append("🏸")
            else:
                marks.append("✅" if r["is_available"] else "❌")
        lines.append(f"{slot:%H:%M}  " + " ".join(marks))

    text = (
        t("show_title", lang, date=label)
        + "\n<pre>"
        + "\n".join(lines)
        + "</pre>\n"
        + t("show_legend", lang)
    )

    bookings: dict[int, tuple[str, list[str]]] = {}
    for r in rows:
        if r["bot_user_id"]:
            name = r["bot_user_name"] or r["bot_username"] or f"user {r['bot_user_id']}"
            if r["bot_username"]:
                name += f" (@{r['bot_username']})"
            bookings.setdefault(r["bot_user_id"], (name, []))[1].append(
                f"{_short(r['court'])} {r['time_slot']:%H:%M}"
            )
    if bookings:
        text += "\n\n" + t("show_bot_bookings", lang)
        text += "".join(
            f"\n• <b>{html.escape(name)}</b>: {', '.join(cells_)}"
            for name, cells_ in bookings.values()
        )

    updated = max(r["updated"] for r in rows).astimezone(dates.WARSAW)
    return text + "\n\n" + t("show_updated", lang, time=f"{updated:%d.%m %H:%M}")
