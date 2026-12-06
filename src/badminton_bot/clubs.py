"""Clubs the bot knows by name. One entry today; the ids are what TwojTenis and the DB use."""

from dataclasses import dataclass

DEFAULT_CLUB_ID = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"  # Błonia Sport, Kraków
DEFAULT_SPORT = "badminton"


@dataclass(frozen=True)
class Club:
    id: str
    name: str
    aliases: tuple[str, ...]


CLUBS: dict[str, Club] = {
    DEFAULT_CLUB_ID: Club(DEFAULT_CLUB_ID, "Błonia Sport", ("blonia", "błonia", "blonia sport")),
}


def club_name(club_id: str) -> str:
    return CLUBS[club_id].name if club_id in CLUBS else club_id


def resolve_club(word: str) -> str | None:
    """The club id a user's word names ("Błonia"), or None."""
    word = word.casefold()
    return next((c.id for c in CLUBS.values() if word in c.aliases), None)
