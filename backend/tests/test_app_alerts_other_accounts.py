"""One list holds every account's failing sync: the Hub replaces all of an app's App alerts
with each list it gets, so another account's sync sends the reporting account's list.

Each test drives a real sync with respx mocking Jellyfin and the Hub, and checks what the
Hub receives. The Celery wrapper's raising sync is in test_tasks.py, the refresh after an
action in test_app_alerts_refresh.py.
"""

import json
from typing import Any

import pytest
import respx
from httpx import Response

from app.config import get_settings
from app.database import SyncStatus, User, UserSettings
from app.services.sync import update_sync_status
from tests.conftest import HUB_FRONTEND, TestingAsyncSessionLocal
from tests.test_sync_mocked_integration import (
    CLEAN_LIBRARY,
    HUB_JELLYFIN,
    create_hub_user,
    hub_library,
    hub_sync,
    mock_hub,
    mock_hub_jellyfin,
    mock_hub_jellyseerr_401,
)

OTHER_EMAIL = "someone-else@example.com"


def break_jellyfin() -> None:
    respx.get(f"{HUB_JELLYFIN}/Users").mock(return_value=Response(401, json={"error": "no"}))


def repair_jellyfin() -> None:
    mock_hub_jellyfin(CLEAN_LIBRARY)


def last_list(route: respx.Route) -> dict[str, Any]:
    body: dict[str, Any] = json.loads(route.calls.last.request.content)
    return body


def keys(snapshot: dict[str, Any]) -> list[str]:
    return [alert["key"] for alert in snapshot["alerts"]]


@pytest.mark.usefixtures("hub_configured")
class TestAnotherAccountGoesIntoFailure:
    @respx.mock
    async def test_its_sync_sends_the_list_with_one_push_and_its_alert(self) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub()
        await create_hub_user()
        other_id = await create_hub_user(email=OTHER_EMAIL)
        break_jellyfin()

        result = await hub_sync(other_id)

        assert result["status"] == "failed"
        assert alerts.call_count == 1
        snapshot = last_list(alerts)
        assert snapshot["push"] is True
        [alert] = snapshot["alerts"]
        assert alert["key"] == f"sync-failed-user-{other_id}"
        assert alert["title"] == f"Sync failed · {OTHER_EMAIL}"
        assert alert["context"].startswith("Jellyfin: ")
        assert "401" in alert["context"]
        assert alert["url"] == f"{HUB_FRONTEND}/"

    @respx.mock
    async def test_a_partial_sync_counts_as_a_failure(self) -> None:
        mock_hub_jellyseerr_401()
        repair_jellyfin()
        alerts, _ = mock_hub()
        await create_hub_user()
        other_id = await create_hub_user(email=OTHER_EMAIL, with_jellyseerr=True)

        result = await hub_sync(other_id)

        assert result["status"] == "partial"
        snapshot = last_list(alerts)
        assert snapshot["push"] is True
        [alert] = snapshot["alerts"]
        assert alert["key"] == f"sync-failed-user-{other_id}"
        assert alert["context"].startswith("Jellyseerr: ")

    @respx.mock
    async def test_a_long_email_is_cut_at_the_hubs_title_limit(self) -> None:
        email = f"{'x' * 90}@example.com"
        repair_jellyfin()
        break_jellyfin()
        alerts, _ = mock_hub()
        await create_hub_user()
        other_id = await create_hub_user(email=email)

        await hub_sync(other_id)

        [alert] = last_list(alerts)["alerts"]
        assert alert["title"] == f"Sync failed · {email}"[:80]
        assert len(alert["title"]) == 80


@pytest.mark.usefixtures("hub_configured")
class TestAnotherAccountOverTime:
    async def _failing_account(self, alerts: respx.Route) -> int:
        await create_hub_user()
        other_id = await create_hub_user(email=OTHER_EMAIL)
        break_jellyfin()
        await hub_sync(other_id)
        alerts.reset()
        return other_id

    @respx.mock
    async def test_while_it_keeps_failing_the_list_goes_without_a_push(self) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub()
        other_id = await self._failing_account(alerts)

        await hub_sync(other_id)

        assert alerts.call_count == 1
        snapshot = last_list(alerts)
        assert snapshot["push"] is False
        assert keys(snapshot) == [f"sync-failed-user-{other_id}"]

    @respx.mock
    async def test_when_it_works_again_the_list_goes_without_the_alert_or_a_push(self) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub()
        other_id = await self._failing_account(alerts)
        repair_jellyfin()

        result = await hub_sync(other_id)

        assert result["status"] == "success"
        assert alerts.call_count == 1
        snapshot = last_list(alerts)
        assert snapshot["push"] is False
        assert snapshot["alerts"] == []

    @respx.mock
    async def test_a_clean_sync_of_an_account_that_was_not_failing_sends_nothing(self) -> None:
        repair_jellyfin()
        alerts, ping = mock_hub()
        await create_hub_user()
        other_id = await create_hub_user(email=OTHER_EMAIL)

        await hub_sync(other_id, scheduled=True)
        await hub_sync(other_id, scheduled=True)

        assert alerts.call_count == 0
        assert ping.call_count == 0

    @respx.mock
    async def test_a_sync_started_by_the_endpoint_leaves_the_failure_in_place(self) -> None:
        """The API marks a sync as started before the worker runs it."""
        repair_jellyfin()
        alerts, _ = mock_hub()
        other_id = await self._failing_account(alerts)
        async with TestingAsyncSessionLocal() as session:
            await update_sync_status(session, other_id, status="syncing", started=True)

        await hub_sync(other_id)

        assert last_list(alerts)["push"] is False


async def store_last_sync(user_id: int, status: str | None, error: str | None) -> None:
    async with TestingAsyncSessionLocal() as session:
        session.add(SyncStatus(user_id=user_id, last_sync_status=status, last_sync_error=error))
        await session.commit()


async def store_last_sync_update(user_id: int, status: str, error: str) -> None:
    async with TestingAsyncSessionLocal() as session:
        await update_sync_status(session, user_id, status, error=error)


async def failing_accounts(count: int) -> list[int]:
    ids = [await create_hub_user(email=f"user{n}@example.com") for n in range(count)]
    for user_id in ids:
        await store_last_sync(user_id, "failed", "Jellyfin sync failed: 401")
    return ids


@pytest.mark.usefixtures("hub_configured")
class TestTheReportingAccountsOwnSync:
    @respx.mock
    async def test_a_list_holding_only_another_accounts_failure_stays_silent_and_keeps_it(
        self,
    ) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub()
        me = await create_hub_user()
        [other_id] = await failing_accounts(1)

        await hub_sync(me)

        snapshot = last_list(alerts)
        assert snapshot["push"] is False
        assert keys(snapshot) == [f"sync-failed-user-{other_id}"]
        assert snapshot["alerts"][0]["context"] == "Jellyfin: 401"

    @respx.mock
    async def test_its_own_alerts_push_and_come_first(self) -> None:
        mock_hub_jellyfin(hub_library())
        alerts, _ = mock_hub()
        me = await create_hub_user()
        [other_id] = await failing_accounts(1)

        await hub_sync(me)

        snapshot = last_list(alerts)
        assert snapshot["push"] is True
        assert keys(snapshot) == ["old", "large", "language", f"sync-failed-user-{other_id}"]

    @respx.mock
    async def test_its_own_failure_keeps_its_own_key_and_title(self) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub()
        me = await create_hub_user()
        await failing_accounts(1)
        break_jellyfin()

        await hub_sync(me)

        snapshot = last_list(alerts)
        assert snapshot["push"] is True
        assert snapshot["alerts"][0]["key"] == "sync-failed"
        assert snapshot["alerts"][0]["title"] == "Media Janitor sync failed"
        assert len(snapshot["alerts"]) == 2

    @respx.mock
    async def test_an_account_with_a_running_sync_keeps_its_alert(self) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub()
        me = await create_hub_user()
        [other_id] = await failing_accounts(1)
        async with TestingAsyncSessionLocal() as session:
            await update_sync_status(session, other_id, status="syncing", started=True)

        await hub_sync(me)

        assert keys(last_list(alerts)) == [f"sync-failed-user-{other_id}"]


@pytest.mark.usefixtures("hub_configured")
class TestAnotherAccountsSyncCarriesTheWholeList:
    @respx.mock
    async def test_it_holds_the_reporting_accounts_own_alerts_first(self) -> None:
        mock_hub_jellyfin(hub_library())
        alerts, _ = mock_hub()
        me = await create_hub_user()
        await hub_sync(me)
        await store_last_sync_update(me, "partial", "Jellyseerr sync failed: timed out")
        other_id = await create_hub_user(email=OTHER_EMAIL)
        break_jellyfin()

        await hub_sync(other_id)

        snapshot = last_list(alerts)
        assert snapshot["push"] is True
        assert keys(snapshot) == [
            "old",
            "large",
            "language",
            "sync-failed",
            f"sync-failed-user-{other_id}",
        ]
        by_key = {a["key"]: a for a in snapshot["alerts"]}
        assert by_key["sync-failed"]["context"] == "Jellyseerr: timed out"

    @respx.mock
    async def test_the_reporting_account_is_found_whatever_the_case_of_its_email(self) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub()
        await create_hub_user(email="Me@Example.com")
        other_id = await create_hub_user(email=OTHER_EMAIL)
        break_jellyfin()

        await hub_sync(other_id)

        assert keys(last_list(alerts)) == [f"sync-failed-user-{other_id}"]

    @respx.mock
    async def test_without_a_reporting_account_nothing_is_sent(self) -> None:
        repair_jellyfin()
        alerts, ping = mock_hub()
        other_id = await create_hub_user(email=OTHER_EMAIL)
        break_jellyfin()

        result = await hub_sync(other_id, scheduled=True)

        assert result["status"] == "failed"
        assert alerts.call_count == 0
        assert ping.call_count == 0

    @respx.mock
    async def test_the_nightly_ping_stays_for_the_reporting_account(self) -> None:
        repair_jellyfin()
        alerts, ping = mock_hub()
        await create_hub_user()
        other_id = await create_hub_user(email=OTHER_EMAIL)
        break_jellyfin()

        await hub_sync(other_id, scheduled=True)

        assert alerts.call_count == 1
        assert ping.call_count == 0

    @respx.mock
    async def test_an_unset_app_alert_token_sends_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HUB_APP_ALERT_TOKEN", "")
        get_settings.cache_clear()
        repair_jellyfin()
        alerts, _ = mock_hub()
        await create_hub_user()
        other_id = await create_hub_user(email=OTHER_EMAIL)
        break_jellyfin()

        await hub_sync(other_id)

        assert alerts.call_count == 0

    @respx.mock
    async def test_a_hub_failure_leaves_the_sync_alone(self) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub(alerts_response=Response(500))
        await create_hub_user()
        other_id = await create_hub_user(email=OTHER_EMAIL)
        break_jellyfin()

        result = await hub_sync(other_id)

        assert result["status"] == "failed"
        assert alerts.call_count == 1


@pytest.mark.usefixtures("hub_configured")
class TestWhichAccountsShow:
    @respx.mock
    async def test_an_account_without_jellyfin_configured_never_shows(self) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub()
        me = await create_hub_user()
        async with TestingAsyncSessionLocal() as session:
            no_settings = User(email="no-settings@example.com", hashed_password="fakehash")
            emptied = User(email="emptied@example.com", hashed_password="fakehash")
            session.add_all([no_settings, emptied])
            await session.flush()
            session.add(UserSettings(user_id=emptied.id))
            session.add(SyncStatus(user_id=no_settings.id, last_sync_status="failed"))
            session.add(SyncStatus(user_id=emptied.id, last_sync_status="failed"))
            await session.commit()

        await hub_sync(me)

        assert keys(last_list(alerts)) == []

    @respx.mock
    async def test_a_status_that_is_not_a_failure_does_not_show(self) -> None:
        repair_jellyfin()
        alerts, _ = mock_hub()
        me = await create_hub_user()
        await store_last_sync(await create_hub_user(email="fine@example.com"), "success", None)
        await store_last_sync(await create_hub_user(email="new@example.com"), None, None)

        await hub_sync(me)

        assert keys(last_list(alerts)) == []

    @respx.mock
    async def test_the_list_stops_at_twenty_with_the_reporting_accounts_own_first(self) -> None:
        mock_hub_jellyfin(hub_library())
        alerts, _ = mock_hub()
        me = await create_hub_user()
        await failing_accounts(25)

        await hub_sync(me)

        found = keys(last_list(alerts))
        assert len(found) == 20
        assert found[:3] == ["old", "large", "language"]
