"""Unit tests for tasks module functions (US-60.7).

Tests for:
- get_configured_user_ids() database query
- sync_user() exception handling
- what the sync tasks report to the Hub (App alerts, nightly ping)
"""

import asyncio
import json
from collections.abc import AsyncIterator, Generator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import respx
from httpx import Response
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.database import Base, User, UserSettings
from app.services.encryption import encrypt_value
from tests.conftest import HUB_USER_EMAIL, TestingAsyncSessionLocal
from tests.test_sync_mocked_integration import (
    CLEAN_LIBRARY,
    HUB_JELLYFIN,
    alerts_by_key,
    assert_pinged_once,
    hub_library,
    mock_hub,
    mock_hub_jellyfin,
    sent_snapshot,
)


class TestGetConfiguredUserIds:
    """Tests for get_configured_user_ids function."""

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_users_configured(self) -> None:
        """Should return empty list when no users have Jellyfin configured."""
        async with TestingAsyncSessionLocal() as session:
            # Create user without Jellyfin settings
            user = User(
                email="no_jellyfin@example.com",
                hashed_password="fakehash",
            )
            session.add(user)
            await session.commit()

        # Test the query logic directly
        async with TestingAsyncSessionLocal() as test_session:
            from sqlalchemy import select

            result = await test_session.execute(
                select(UserSettings.user_id).where(
                    UserSettings.jellyfin_server_url.isnot(None),
                    UserSettings.jellyfin_api_key_encrypted.isnot(None),
                )
            )
            user_ids = [row[0] for row in result.fetchall()]

            assert user_ids == []

    @pytest.mark.asyncio
    async def test_returns_user_ids_with_jellyfin_configured(self) -> None:
        """Should return user IDs that have both server URL and API key configured."""
        async with TestingAsyncSessionLocal() as session:
            # Create users
            user1 = User(
                email="configured1@example.com",
                hashed_password="fakehash",
            )
            user2 = User(
                email="configured2@example.com",
                hashed_password="fakehash",
            )
            user3 = User(
                email="not_configured@example.com",
                hashed_password="fakehash",
            )
            session.add_all([user1, user2, user3])
            await session.flush()

            # Configure Jellyfin for user1 and user2
            settings1 = UserSettings(
                user_id=user1.id,
                jellyfin_server_url="http://jellyfin1.local",
                jellyfin_api_key_encrypted="encrypted_key_1",
            )
            settings2 = UserSettings(
                user_id=user2.id,
                jellyfin_server_url="http://jellyfin2.local",
                jellyfin_api_key_encrypted="encrypted_key_2",
            )
            # user3 has no settings
            session.add_all([settings1, settings2])
            await session.commit()

            user1_id = user1.id
            user2_id = user2.id

        # Test the query logic directly
        async with TestingAsyncSessionLocal() as test_session:
            from sqlalchemy import select

            result = await test_session.execute(
                select(UserSettings.user_id).where(
                    UserSettings.jellyfin_server_url.isnot(None),
                    UserSettings.jellyfin_api_key_encrypted.isnot(None),
                )
            )
            user_ids = [row[0] for row in result.fetchall()]

            assert len(user_ids) == 2
            assert user1_id in user_ids
            assert user2_id in user_ids

    @pytest.mark.asyncio
    async def test_excludes_users_with_only_server_url(self) -> None:
        """Should exclude users who have server URL but no API key."""
        async with TestingAsyncSessionLocal() as session:
            user = User(
                email="only_url@example.com",
                hashed_password="fakehash",
            )
            session.add(user)
            await session.flush()

            # User has server URL but no API key
            settings = UserSettings(
                user_id=user.id,
                jellyfin_server_url="http://jellyfin.local",
                jellyfin_api_key_encrypted=None,
            )
            session.add(settings)
            await session.commit()

        async with TestingAsyncSessionLocal() as test_session:
            from sqlalchemy import select

            result = await test_session.execute(
                select(UserSettings.user_id).where(
                    UserSettings.jellyfin_server_url.isnot(None),
                    UserSettings.jellyfin_api_key_encrypted.isnot(None),
                )
            )
            user_ids = [row[0] for row in result.fetchall()]

            assert len(user_ids) == 0

    @pytest.mark.asyncio
    async def test_excludes_users_with_only_api_key(self) -> None:
        """Should exclude users who have API key but no server URL."""
        async with TestingAsyncSessionLocal() as session:
            user = User(
                email="only_key@example.com",
                hashed_password="fakehash",
            )
            session.add(user)
            await session.flush()

            # User has API key but no server URL
            settings = UserSettings(
                user_id=user.id,
                jellyfin_server_url=None,
                jellyfin_api_key_encrypted="encrypted_key",
            )
            session.add(settings)
            await session.commit()

        async with TestingAsyncSessionLocal() as test_session:
            from sqlalchemy import select

            result = await test_session.execute(
                select(UserSettings.user_id).where(
                    UserSettings.jellyfin_server_url.isnot(None),
                    UserSettings.jellyfin_api_key_encrypted.isnot(None),
                )
            )
            user_ids = [row[0] for row in result.fetchall()]

            assert len(user_ids) == 0


class TestSyncUserTaskLogic:
    """Tests for sync_user task exception handling logic."""

    @pytest.mark.asyncio
    async def test_run_sync_for_user_calls_service(self) -> None:
        """Should call run_user_sync with correct parameters."""
        from app.tasks import _run_sync_for_user

        expected_result = {"status": "success", "media_count": 50}

        with (
            patch("app.tasks.run_user_sync") as mock_run_sync,
            patch("app.tasks.async_session_maker") as mock_session_maker,
        ):
            # Set up mock session
            mock_session = AsyncMock()
            mock_session_maker.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_maker.return_value.__aexit__ = AsyncMock(return_value=None)

            mock_run_sync.return_value = expected_result

            result = await _run_sync_for_user(123)

            mock_run_sync.assert_called_once_with(mock_session, 123, scheduled=False)
            assert result == expected_result

    def test_sync_user_success_path(self) -> None:
        """Should return sync result on successful sync."""
        from app.tasks import sync_user

        expected_result = {
            "status": "success",
            "media_count": 100,
            "requests_count": 10,
        }

        with patch("app.tasks._run_sync_for_user", new_callable=AsyncMock) as mock_run_sync:
            mock_run_sync.return_value = expected_result

            result = sync_user(123)

            assert result == expected_result
            mock_run_sync.assert_called_once()

    def test_sync_user_failure_returns_error_dict(self) -> None:
        """Should return failed status dict when sync raises exception."""
        from app.tasks import sync_user

        with patch("app.tasks._run_sync_for_user", new_callable=AsyncMock) as mock_run_sync:
            mock_run_sync.side_effect = ValueError("Jellyfin connection failed")

            result = sync_user(456)

            assert result["status"] == "failed"
            assert "Jellyfin connection failed" in result["error"]
            assert result["user_id"] == 456

    def test_sync_user_failure_logs_error(self) -> None:
        """Should log error when sync fails."""
        from app.tasks import sync_user

        with (
            patch("app.tasks._run_sync_for_user", new_callable=AsyncMock) as mock_run_sync,
            patch("app.tasks.logger") as mock_logger,
        ):
            mock_run_sync.side_effect = Exception("Connection refused")

            sync_user(999)

            mock_logger.error.assert_called_once()
            error_message = mock_logger.error.call_args[0][0]
            assert "Sync failed for user 999" in error_message
            assert "Connection refused" in error_message

    def test_sync_user_logs_info_on_success(self) -> None:
        """Should log info when sync completes successfully."""
        from app.tasks import sync_user

        expected_result = {"status": "success"}

        with (
            patch("app.tasks._run_sync_for_user", new_callable=AsyncMock) as mock_run_sync,
            patch("app.tasks.logger") as mock_logger,
        ):
            mock_run_sync.return_value = expected_result

            sync_user(123)

            # Check that info was logged at start and completion
            info_calls = mock_logger.info.call_args_list
            assert len(info_calls) >= 2
            # First call: "Starting sync for user X"
            assert "Starting sync for user 123" in info_calls[0][0][0]
            # Second call: "Sync completed for user X"
            assert "Sync completed for user 123" in info_calls[1][0][0]


class TestSyncAllUsersTask:
    """Tests for sync_all_users task."""

    def test_sync_all_users_queues_each_user(self) -> None:
        """Should queue sync for each configured user."""
        from app.celery_app import celery_app
        from app.tasks import sync_all_users, sync_user

        # Set eager mode for testing
        celery_app.conf.task_always_eager = True
        celery_app.conf.task_eager_propagates = True

        try:
            with (
                patch("app.tasks.get_configured_user_ids") as mock_get_users,
                patch.object(sync_user, "delay") as mock_sync,
            ):
                mock_get_users.return_value = [1, 2, 3]

                result = sync_all_users()

                assert mock_sync.call_count == 3
                mock_sync.assert_any_call(1, scheduled=True)
                mock_sync.assert_any_call(2, scheduled=True)
                mock_sync.assert_any_call(3, scheduled=True)
                assert result == {"users_synced": 3, "status": "completed"}
        finally:
            celery_app.conf.task_always_eager = False
            celery_app.conf.task_eager_propagates = False

    def test_sync_all_users_handles_empty_list(self) -> None:
        """Should handle case when no users are configured."""
        from app.celery_app import celery_app
        from app.tasks import sync_all_users, sync_user

        celery_app.conf.task_always_eager = True
        celery_app.conf.task_eager_propagates = True

        try:
            with (
                patch("app.tasks.get_configured_user_ids") as mock_get_users,
                patch.object(sync_user, "delay") as mock_sync,
            ):
                mock_get_users.return_value = []

                result = sync_all_users()

                mock_sync.assert_not_called()
                assert result == {"users_synced": 0, "status": "completed"}
        finally:
            celery_app.conf.task_always_eager = False
            celery_app.conf.task_eager_propagates = False

    def test_sync_all_users_logs_info_messages(self) -> None:
        """Should log info about starting and number of users."""
        from app.celery_app import celery_app
        from app.tasks import sync_all_users, sync_user

        celery_app.conf.task_always_eager = True
        celery_app.conf.task_eager_propagates = True

        try:
            with (
                patch("app.tasks.get_configured_user_ids") as mock_get_users,
                patch.object(sync_user, "delay"),
                patch("app.tasks.logger") as mock_logger,
            ):
                mock_get_users.return_value = [1, 2]

                sync_all_users()

                info_calls = mock_logger.info.call_args_list
                assert len(info_calls) >= 2
                # First call: "Starting daily sync for all users"
                assert "Starting daily sync" in info_calls[0][0][0]
                # Second call: "Found X users"
                assert "Found 2 users" in info_calls[1][0][0]
        finally:
            celery_app.conf.task_always_eager = False
            celery_app.conf.task_eager_propagates = False


class TestTestTask:
    """Tests for test_task."""

    def test_test_task_returns_success_with_input(self) -> None:
        """Should return success status with input value."""
        from app.tasks import test_task

        result = test_task("my_test_value")

        assert result == {"status": "success", "input": "my_test_value"}

    def test_test_task_handles_empty_string(self) -> None:
        """Should handle empty string input."""
        from app.tasks import test_task

        result = test_task("")

        assert result == {"status": "success", "input": ""}

    def test_test_task_handles_special_characters(self) -> None:
        """Should handle special characters in input."""
        from app.tasks import test_task

        result = test_task("test@#$%^&*()")

        assert result == {"status": "success", "input": "test@#$%^&*()"}


@pytest.fixture
def celery_eager() -> Generator[None, None, None]:
    from app.celery_app import celery_app

    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = True
    yield
    celery_app.conf.task_always_eager = False
    celery_app.conf.task_eager_propagates = False


@pytest.fixture
def worker_engine(tmp_path: Path) -> Generator[AsyncEngine, None, None]:
    """A pooled aiosqlite engine on a file, built like app.database's, for the
    Celery task wrappers.

    Each task runs in its own event loop, like in the worker. The in-memory
    StaticPool test engine shares one connection with the test's loop, which
    production never does (the API and the worker are separate processes).
    """
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
    )
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    with (
        patch("app.tasks.async_engine", engine),
        patch("app.tasks.async_session_maker", session_maker),
    ):
        yield engine
    asyncio.run(engine.dispose())


async def _create_worker_user(engine: AsyncEngine, email: str) -> int:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        user = User(email=email, hashed_password="fakehash")
        session.add(user)
        await session.flush()
        session.add(
            UserSettings(
                user_id=user.id,
                jellyfin_server_url=HUB_JELLYFIN,
                jellyfin_api_key_encrypted=encrypt_value("jellyfin-key"),
            )
        )
        await session.commit()
        return user.id


async def create_worker_users(engine: AsyncEngine, *emails: str) -> list[int]:
    """Create users in the worker database, from a loop of their own."""
    return await asyncio.to_thread(
        lambda: [asyncio.run(_create_worker_user(engine, email)) for email in emails]
    )


@pytest.mark.usefixtures("hub_configured", "celery_eager")
class TestSyncUserReportsToHub:
    """What the Celery wrappers send to the Hub: the unhandled-exception path and the
    nightly ping. The run_user_sync cases are in test_sync_mocked_integration.py."""

    @respx.mock
    async def test_unhandled_exception_sends_sync_failed_with_cached_categories(
        self, worker_engine: AsyncEngine
    ) -> None:
        from app.tasks import sync_user

        mock_hub_jellyfin(hub_library())
        alerts, _ = mock_hub()
        (user_id,) = await create_worker_users(worker_engine, HUB_USER_EMAIL)
        await asyncio.to_thread(sync_user, user_id)  # fills the cache

        with patch("app.tasks.run_user_sync", side_effect=RuntimeError("worker exploded")):
            result = await asyncio.to_thread(sync_user, user_id)

        assert result["status"] == "failed"
        assert alerts.call_count == 2
        by_key = alerts_by_key(json.loads(alerts.calls.last.request.content))
        assert set(by_key) == {"old", "large", "language", "sync-failed"}
        assert by_key["sync-failed"]["context"] == "Sync: worker exploded"

    @respx.mock
    async def test_unhandled_exception_for_another_user_sends_nothing(
        self, worker_engine: AsyncEngine
    ) -> None:
        from app.tasks import sync_user

        alerts, ping = mock_hub()
        (user_id,) = await create_worker_users(worker_engine, "someone-else@example.com")

        with patch("app.tasks.run_user_sync", side_effect=RuntimeError("worker exploded")):
            result = await asyncio.to_thread(sync_user, user_id, scheduled=True)

        assert result["status"] == "failed"
        assert alerts.call_count == 0
        assert ping.call_count == 0

    @respx.mock
    async def test_another_account_that_raises_pushes_once_and_is_recorded_as_failed(
        self, worker_engine: AsyncEngine
    ) -> None:
        from app.tasks import sync_user

        mock_hub_jellyfin(CLEAN_LIBRARY)
        alerts, _ = mock_hub()
        me, other_id = await create_worker_users(
            worker_engine, HUB_USER_EMAIL, "someone-else@example.com"
        )

        with patch("app.tasks.run_user_sync", side_effect=RuntimeError("worker exploded")):
            result = await asyncio.to_thread(sync_user, other_id)

        assert result["status"] == "failed"
        first = sent_snapshot(alerts)
        assert first["push"] is True
        [alert] = first["alerts"]
        assert alert["key"] == f"sync-failed-user-{other_id}"
        assert alert["context"] == "Sync: worker exploded"

        # the alert stays in the following lists, and raising again no longer pushes
        await asyncio.to_thread(sync_user, me)
        kept = json.loads(alerts.calls.last.request.content)
        assert [a["key"] for a in kept["alerts"]] == [f"sync-failed-user-{other_id}"]
        assert kept["alerts"][0]["context"] == "Sync: worker exploded"

        with patch("app.tasks.run_user_sync", side_effect=RuntimeError("worker exploded")):
            await asyncio.to_thread(sync_user, other_id)
        again = json.loads(alerts.calls.last.request.content)
        assert again["push"] is False
        assert [a["key"] for a in again["alerts"]] == [f"sync-failed-user-{other_id}"]

    @respx.mock
    async def test_a_reporting_account_that_raises_is_recorded_as_failed_too(
        self, worker_engine: AsyncEngine
    ) -> None:
        from app.tasks import sync_user

        mock_hub_jellyfin(CLEAN_LIBRARY)
        alerts, _ = mock_hub()
        me, other_id = await create_worker_users(
            worker_engine, HUB_USER_EMAIL, "someone-else@example.com"
        )
        with patch("app.tasks.run_user_sync", side_effect=RuntimeError("worker exploded")):
            await asyncio.to_thread(sync_user, me)

        # another account's failure now carries my stored failure in the same list
        respx.get(f"{HUB_JELLYFIN}/Users").mock(return_value=Response(401, json={"error": "no"}))
        await asyncio.to_thread(sync_user, other_id)

        snapshot = json.loads(alerts.calls.last.request.content)
        assert [a["key"] for a in snapshot["alerts"]] == [
            "sync-failed",
            f"sync-failed-user-{other_id}",
        ]
        assert snapshot["alerts"][0]["context"] == "Sync: worker exploded"

    @respx.mock
    async def test_nightly_fan_out_pings_once(self, worker_engine: AsyncEngine) -> None:
        from app.tasks import sync_all_users

        mock_hub_jellyfin(CLEAN_LIBRARY)
        _, ping = mock_hub()
        user_ids = await create_worker_users(worker_engine, HUB_USER_EMAIL)

        with patch("app.tasks.get_configured_user_ids", return_value=user_ids):
            await asyncio.to_thread(sync_all_users)

        assert_pinged_once(ping)

    @respx.mock
    async def test_manual_sync_task_sends_no_ping(self, worker_engine: AsyncEngine) -> None:
        from app.tasks import sync_user

        mock_hub_jellyfin(CLEAN_LIBRARY)
        _, ping = mock_hub()
        (user_id,) = await create_worker_users(worker_engine, HUB_USER_EMAIL)

        result = await asyncio.to_thread(sync_user.delay, user_id)

        assert result.get()["status"] == "success"
        assert ping.call_count == 0

    @respx.mock
    async def test_unhandled_exception_in_scheduled_sync_pings_once(
        self, worker_engine: AsyncEngine
    ) -> None:
        from app.tasks import sync_user

        _, ping = mock_hub()
        (user_id,) = await create_worker_users(worker_engine, HUB_USER_EMAIL)

        with patch("app.tasks.run_user_sync", side_effect=RuntimeError("worker exploded")):
            result = await asyncio.to_thread(sync_user, user_id, scheduled=True)

        assert result["status"] == "failed"
        assert_pinged_once(ping)

    @respx.mock
    async def test_unhandled_exception_in_manual_sync_sends_no_ping(
        self, worker_engine: AsyncEngine
    ) -> None:
        from app.tasks import sync_user

        _, ping = mock_hub()
        (user_id,) = await create_worker_users(worker_engine, HUB_USER_EMAIL)

        with patch("app.tasks.run_user_sync", side_effect=RuntimeError("worker exploded")):
            result = await asyncio.to_thread(sync_user, user_id)

        assert result["status"] == "failed"
        assert ping.call_count == 0

    @respx.mock
    async def test_exception_after_the_sync_reported_sends_no_second_report(
        self, worker_engine: AsyncEngine
    ) -> None:
        from app.tasks import sync_user

        worker_sessions = async_sessionmaker(worker_engine, expire_on_commit=False)

        @asynccontextmanager
        async def session_lost_on_close() -> AsyncIterator[AsyncSession]:
            async with worker_sessions() as session:
                yield session
            raise RuntimeError("connection lost on close")

        mock_hub_jellyfin(CLEAN_LIBRARY)
        alerts, ping = mock_hub()
        (user_id,) = await create_worker_users(worker_engine, HUB_USER_EMAIL)

        with (
            patch("app.tasks.async_session_maker", session_lost_on_close),
        ):
            result = await asyncio.to_thread(sync_user, user_id, scheduled=True)

        assert result["status"] == "failed"
        assert sent_snapshot(alerts)["alerts"] == []
        assert_pinged_once(ping)


@pytest.mark.usefixtures("hub_configured", "celery_eager")
class TestSyncTasksInOneWorker:
    """Celery runs each task in a new event loop, in the same process: every task
    must reach the database and the Hub whatever tasks ran before it."""

    @respx.mock
    async def test_two_sync_tasks_in_a_row_both_report(self, worker_engine: AsyncEngine) -> None:
        from app.tasks import sync_user

        mock_hub_jellyfin(hub_library())
        alerts, _ = mock_hub()
        (user_id,) = await create_worker_users(worker_engine, HUB_USER_EMAIL)

        with patch("app.services.app_alerts.logger") as alerts_logger:
            first = await asyncio.to_thread(sync_user, user_id)
            second = await asyncio.to_thread(sync_user, user_id)

        assert first["status"] == "success"
        assert second["status"] == "success"
        alerts_logger.warning.assert_not_called()
        assert alerts.call_count == 2
        for call in alerts.calls:
            assert set(alerts_by_key(json.loads(call.request.content))) == {
                "old",
                "large",
                "language",
            }

    @respx.mock
    async def test_nightly_fan_out_reports_every_night(self, worker_engine: AsyncEngine) -> None:
        from app.tasks import sync_all_users

        mock_hub_jellyfin(hub_library())
        alerts, ping = mock_hub()
        user_ids = await create_worker_users(
            worker_engine, "first@example.com", HUB_USER_EMAIL, "last@example.com"
        )

        with (
            patch("app.tasks.get_configured_user_ids", return_value=user_ids),
            patch("app.services.app_alerts.logger") as alerts_logger,
        ):
            await asyncio.to_thread(sync_all_users)
            await asyncio.to_thread(sync_all_users)

        alerts_logger.warning.assert_not_called()
        assert alerts.call_count == 2
        assert ping.call_count == 2
