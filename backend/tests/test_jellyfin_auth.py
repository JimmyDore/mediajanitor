"""Every Jellyfin call must authenticate in a way Jellyfin 12 still accepts.

Jellyfin 12 ships with EnableLegacyAuthorization=false, which rejects X-Emby-Token,
X-Emby-Authorization and ?api_key= with a 401 even when the key is valid.
"""

from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
import respx

from app.services.jellyfin import (
    delete_jellyfin_item,
    get_active_viewers,
    jellyfin_auth_headers,
    validate_jellyfin_connection,
)
from app.services.sync import (
    fetch_jellyfin_users,
    fetch_season_episodes,
    fetch_series_episodes,
    fetch_series_seasons,
    fetch_user_items,
    trigger_jellyfin_library_refresh,
    wait_for_jellyfin_scan_completion,
)

BASE = "https://jellyfin.example.com"
KEY = "0123456789abcdef0123456789abcdef"


def jellyfin_12(request: httpx.Request) -> httpx.Response:
    """Answer the way Jellyfin 12 does: only the Authorization header gets through."""
    if request.headers.get("Authorization") != f'MediaBrowser Token="{KEY}"':
        return httpx.Response(401)
    if request.method == "DELETE" or request.url.path == "/Library/Refresh":
        return httpx.Response(204)
    if request.url.path == "/ScheduledTasks":
        return httpx.Response(200, json=[{"Key": "RefreshLibrary", "State": "Idle"}])
    if request.url.path == "/Users":
        return httpx.Response(200, json=[])
    if request.url.path == "/Sessions":
        return httpx.Response(200, json=[{"NowPlayingItem": {"Id": "id"}, "UserName": "alice"}])
    return httpx.Response(200, json={"Items": []})


async def _with_client(call: Callable[[httpx.AsyncClient], Awaitable[Any]]) -> Any:
    async with httpx.AsyncClient() as client:
        return await call(client)


CALLS: dict[str, tuple[Callable[[], Awaitable[Any]], Any]] = {
    "validate_connection": (lambda: validate_jellyfin_connection(BASE, KEY), True),
    "active_viewers": (lambda: get_active_viewers(BASE, KEY, 1, {"id"}), ["alice"]),
    "delete_item": (lambda: delete_jellyfin_item(BASE, KEY, "id"), True),
    "library_refresh": (lambda: trigger_jellyfin_library_refresh(BASE, KEY), True),
    "scan_completion": (lambda: wait_for_jellyfin_scan_completion(BASE, KEY), True),
    "users": (lambda: fetch_jellyfin_users(BASE, KEY), []),
    "user_items": (
        lambda: _with_client(lambda c: fetch_user_items(c, BASE, KEY, "u", "name", 0, 1)),
        [],
    ),
    "series_seasons": (lambda: _with_client(lambda c: fetch_series_seasons(c, BASE, KEY, "s")), []),
    "season_episodes": (
        lambda: _with_client(lambda c: fetch_season_episodes(c, BASE, KEY, "s")),
        [],
    ),
    "series_episodes": (
        lambda: _with_client(lambda c: fetch_series_episodes(c, BASE, KEY, "s")),
        [],
    ),
}


class TestJellyfinAuth:
    def test_builds_the_mediabrowser_authorization_header(self) -> None:
        assert jellyfin_auth_headers(KEY) == {"Authorization": f'MediaBrowser Token="{KEY}"'}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", CALLS)
    @respx.mock
    async def test_call_is_accepted_by_jellyfin_12(self, name: str) -> None:
        respx.route(url__startswith=BASE).mock(side_effect=jellyfin_12)
        call, expected = CALLS[name]

        assert await call() == expected
