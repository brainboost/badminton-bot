import base64
import hashlib
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import date
from urllib.parse import urlencode

import httpx
from twojtenis_mcp.client import ApiClient
from twojtenis_mcp.endpoints.reservations import ReservationsEndpoint
from twojtenis_mcp.endpoints.schedules import SchedulesEndpoint
from twojtenis_mcp.locations import LocationsService
from twojtenis_mcp.models import ApiErrorException
from twojtenis_mcp.router import ApiRouter
from twojtenis_mcp.tech_group import TechGroupResolver

CLUB_ID = "958662f0-0bd2-4fdc-8bef-bb2d69761adb"  # Błonia Sport, Kraków
CATALOG_URL = "https://app-twojtenis-api-p-weu.azurewebsites.net"
# Auth0 settings of app.twojtenis.pl. The audience typo ("twoje") is theirs: keep it.
AUTH0 = "https://twojtenis.eu.auth0.com"
CLIENT_ID = "86BsGMVf8imqTkuKVkxeW2FalNALsO4y"
AUDIENCE = "https://api.twojetenis.pl"
REDIRECT_URI = "https://app.twojtenis.pl"


def login_link() -> tuple[str, str, str]:
    """PKCE /authorize link the user opens in their own browser: (url, verifier, state)."""
    verifier, state = secrets.token_urlsafe(32), secrets.token_urlsafe(16)
    digest = hashlib.sha256(verifier.encode()).digest()
    query = urlencode(
        {
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "audience": AUDIENCE,
            "scope": "openid profile email",
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    return f"{AUTH0}/authorize?{query}", verifier, state


async def exchange_code(code: str, verifier: str) -> tuple[str, int]:
    """The pasted one-time code for (access token, expiry epoch)."""
    body = {
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": REDIRECT_URI,
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(f"{AUTH0}/oauth/token", data=body)
    except httpx.RequestError as e:
        raise ApiErrorException("REQUEST_FAILED", f"network error: {e}") from e
    if resp.status_code != 200:
        try:  # the error fields only: never log a success body
            error = resp.json()
            why = f"{error.get('error')}: {error.get('error_description')}"
        except (ValueError, AttributeError):
            why = ""
        raise ApiErrorException("OAUTH_FAILED", f"HTTP {resp.status_code} {why}".strip())
    token = resp.json()
    return token["access_token"], int(time.time()) + int(token["expires_in"])


class _DescribingClient(ApiClient):
    """The library always books with an empty description and takes none: set it on the way out.
    ponytail: tied to the request body's shape; drop once the library accepts a description.
    """

    def __init__(self, description: str) -> None:
        super().__init__(main_base=CATALOG_URL)
        self.description = description

    async def post(self, url, *, access_token, json=None):
        if self.description and isinstance(json, dict) and "requests" in json:
            json = {**json, "description": self.description}
        return await super().post(url, access_token=access_token, json=json)


def reservations_api(description: str = "") -> ReservationsEndpoint:
    client = _DescribingClient(description)
    return ReservationsEndpoint(
        client, ApiRouter(catalog_base=CATALOG_URL, resolver=TechGroupResolver(client))
    )


def schedule_fetcher() -> Callable[[date], Awaitable[dict]]:
    """Public schedule (no auth). Build once per refresh so club details are cached across days."""
    client = ApiClient(main_base=CATALOG_URL)
    router = ApiRouter(catalog_base=CATALOG_URL, resolver=TechGroupResolver(client))
    endpoint = SchedulesEndpoint(client, router, LocationsService(client, router))

    async def fetch(day: date) -> dict:
        return await endpoint.get_club_schedule(club_id=CLUB_ID, date=day.isoformat())

    return fetch
