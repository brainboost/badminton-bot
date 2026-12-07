from datetime import date, timedelta

import pytest

from badminton_bot import clubs, twojtenis


@pytest.mark.live
async def test_live_schedule_has_badminton_courts():
    resp = await twojtenis.schedule_fetcher(clubs.DEFAULT_CLUB_ID)(date.today() + timedelta(days=1))
    sports = {court["sport"] for court in resp["data"]["availability"]}
    assert "badminton" in sports
