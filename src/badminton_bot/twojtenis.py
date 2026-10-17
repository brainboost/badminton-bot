from collections.abc import Awaitable, Callable
from datetime import date

from twojtenis_mcp.client import ApiClient
from twojtenis_mcp.endpoints.schedules import SchedulesEndpoint
from twojtenis_mcp.locations import LocationsService
from twojtenis_mcp.router import ApiRouter
from twojtenis_mcp.tech_group import TechGroupResolver

CLUB_ID = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"  # Błonia Sport, Kraków
CATALOG_URL = "https://app-twojtenis-api-p-weu.azurewebsites.net"


def schedule_fetcher() -> Callable[[date], Awaitable[dict]]:
    """Public schedule (no auth). Build once per refresh so club details are cached across days."""
    client = ApiClient(main_base=CATALOG_URL)
    router = ApiRouter(catalog_base=CATALOG_URL, resolver=TechGroupResolver(client))
    endpoint = SchedulesEndpoint(client, router, LocationsService(client, router))

    async def fetch(day: date) -> dict:
        return await endpoint.get_club_schedule(club_id=CLUB_ID, date=day.isoformat())

    return fetch
