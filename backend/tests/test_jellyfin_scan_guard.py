"""A sync never cancels a running library scan, and an unreachable Jellyfin keeps the cache."""

from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from sqlalchemy import func, select

from app.database import CachedMediaItem, SyncStatus, User, UserSettings
from app.services.sync import run_user_sync, trigger_jellyfin_library_refresh
from tests.conftest import TestingAsyncSessionLocal

URL = "http://jellyfin.local"


@pytest.mark.asyncio
@respx.mock
async def test_an_idle_jellyfin_gets_a_scan() -> None:
    respx.get(f"{URL}/ScheduledTasks").mock(
        return_value=httpx.Response(200, json=[{"Key": "RefreshLibrary", "State": "Idle"}])
    )
    refresh = respx.post(f"{URL}/Library/Refresh").mock(return_value=httpx.Response(204))

    assert await trigger_jellyfin_library_refresh(URL, "key") is True
    assert refresh.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["Running", "Cancelling"])
@respx.mock
async def test_a_scan_under_way_is_left_alone(state: str) -> None:
    """POST /Library/Refresh cancels a running scan on Jellyfin 12."""
    respx.get(f"{URL}/ScheduledTasks").mock(
        return_value=httpx.Response(200, json=[{"Key": "RefreshLibrary", "State": state}])
    )
    refresh = respx.post(f"{URL}/Library/Refresh").mock(return_value=httpx.Response(204))

    assert await trigger_jellyfin_library_refresh(URL, "key") is True
    assert refresh.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [httpx.Response(500), httpx.ReadTimeout("slow")],
)
@respx.mock
async def test_no_scan_when_its_state_cant_be_read(answer: object) -> None:
    respx.get(f"{URL}/ScheduledTasks").mock(side_effect=[answer])
    refresh = respx.post(f"{URL}/Library/Refresh").mock(return_value=httpx.Response(204))

    await trigger_jellyfin_library_refresh(URL, "key")
    assert refresh.call_count == 0


async def _user_with_cached_item(session: object) -> int:
    user = User(email="test@example.com", hashed_password="fakehash")
    session.add(user)  # type: ignore[attr-defined]
    await session.flush()  # type: ignore[attr-defined]
    session.add(  # type: ignore[attr-defined]
        UserSettings(
            user_id=user.id, jellyfin_server_url=URL, jellyfin_api_key_encrypted="encrypted-key"
        )
    )
    session.add(  # type: ignore[attr-defined]
        CachedMediaItem(user_id=user.id, jellyfin_id="kept", name="Kept", media_type="Movie")
    )
    await session.commit()  # type: ignore[attr-defined]
    return int(user.id)


async def _sync(session: object, user_id: int, fetch: AsyncMock) -> dict[str, object]:
    with (
        patch("app.services.sync.decrypt_value", return_value="key"),
        patch("app.services.sync.trigger_jellyfin_library_refresh", AsyncMock(return_value=True)),
        patch("app.services.sync.wait_for_jellyfin_scan_completion", AsyncMock(return_value=True)),
        patch(
            "app.services.sync.fetch_jellyfin_users",
            AsyncMock(return_value=[{"Id": "a", "Name": "A"}, {"Id": "b", "Name": "B"}]),
        ),
        patch("app.services.sync.fetch_user_items", fetch),
    ):
        return await run_user_sync(session, user_id)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_every_user_failing_keeps_the_cache_and_fails_the_sync() -> None:
    async with TestingAsyncSessionLocal() as session:
        user_id = await _user_with_cached_item(session)

        result = await _sync(session, user_id, AsyncMock(side_effect=httpx.ReadTimeout("slow")))

        assert result["status"] == "failed"
        count = await session.scalar(
            select(func.count())
            .select_from(CachedMediaItem)
            .where(CachedMediaItem.user_id == user_id)
        )
        assert count == 1
        status = await session.scalar(select(SyncStatus).where(SyncStatus.user_id == user_id))
        assert status is not None
        assert status.last_sync_status == "failed"


@pytest.mark.asyncio
async def test_one_user_failing_still_refreshes_the_cache() -> None:
    item = {"Id": "new", "Name": "New", "Type": "Movie", "UserData": {}}
    async with TestingAsyncSessionLocal() as session:
        user_id = await _user_with_cached_item(session)

        result = await _sync(
            session, user_id, AsyncMock(side_effect=[[item], httpx.ReadTimeout("slow")])
        )

        assert result["status"] == "success"
        assert result["media_items_synced"] == 1
