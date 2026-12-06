from badminton_bot import clubs

BLONIA_ID = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"


def test_resolve_club_matches_aliases_case_insensitively():
    assert clubs.resolve_club("Błonia") == BLONIA_ID
    assert clubs.resolve_club("BLONIA") == BLONIA_ID


def test_resolve_club_unknown_is_none():
    assert clubs.resolve_club("fame") is None


def test_club_name_falls_back_to_the_id():
    assert clubs.club_name(BLONIA_ID) == "Błonia Sport"
    assert clubs.club_name("x") == "x"


def test_defaults():
    assert clubs.DEFAULT_CLUB_ID == BLONIA_ID
    assert clubs.DEFAULT_SPORT == "badminton"
