"""Sync service for fetching and caching data from Jellyfin and Jellyseerr."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, TypedDict, cast

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import (
    CachedJellyseerrRequest,
    CachedMediaItem,
    SyncStatus,
    User,
    UserNickname,
    UserSettings,
)
from app.services.app_alerts import SyncFailure, report_sync_end
from app.services.encryption import decrypt_value
from app.services.jellyfin import jellyfin_auth_headers
from app.services.retry import retry_with_backoff
from app.services.slack import send_slack_message
from app.services.sonarr import (
    SonarrUpgrade,
    get_decrypted_sonarr_api_key,
    get_sonarr_complete_seasons,
    get_sonarr_history_since,
    get_sonarr_upgrades_since,
)
from app.services.ultra import fetch_ultra_stats, get_decrypted_ultra_api_key

logger = logging.getLogger(__name__)


async def trigger_jellyfin_library_refresh(server_url: str, api_key: str) -> bool:
    """
    Trigger a Jellyfin library refresh/scan.

    Calls POST {server_url}/Library/Refresh.
    Returns True on 204 response, False on failure.
    Failures are logged as warnings (not exceptions) - non-blocking.

    Args:
        server_url: Jellyfin server URL
        api_key: Jellyfin API key

    Returns:
        True if refresh was triggered successfully, False otherwise
    """
    server_url = server_url.rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{server_url}/Library/Refresh",
                headers=jellyfin_auth_headers(api_key),
            )

            if response.status_code == 204:
                logger.info("Jellyfin library refresh triggered successfully")
                return True
            else:
                logger.warning(
                    f"Failed to trigger Jellyfin library refresh: " f"status={response.status_code}"
                )
                return False

    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Failed to trigger Jellyfin library refresh: {e}")
        return False


async def trigger_jellyseerr_library_sync(server_url: str, api_key: str) -> bool:
    """
    Trigger a Jellyseerr library sync.

    Calls POST {server_url}/api/v1/settings/jellyfin/sync with X-Api-Key header
    and body {"start": true}. Returns True on 200 response with running: true,
    False on failure.
    Failures are logged as warnings (not exceptions) - non-blocking.

    Args:
        server_url: Jellyseerr server URL
        api_key: Jellyseerr API key

    Returns:
        True if sync was triggered successfully (running: true), False otherwise
    """
    server_url = server_url.rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{server_url}/api/v1/settings/jellyfin/sync",
                headers={
                    "X-Api-Key": api_key,
                    "Content-Type": "application/json",
                },
                json={"start": True},
            )

            if response.status_code == 200:
                data = response.json()
                if data.get("running") is True:
                    logger.info("Jellyseerr library sync triggered successfully")
                    return True
                else:
                    logger.warning("Jellyseerr library sync did not start (running: false)")
                    return False
            else:
                logger.warning(
                    f"Failed to trigger Jellyseerr library sync: status={response.status_code}"
                )
                return False

    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Failed to trigger Jellyseerr library sync: {e}")
        return False


async def wait_for_jellyseerr_sync_completion(
    server_url: str,
    api_key: str,
    timeout_seconds: int = 300,
    poll_interval_seconds: int = 5,
) -> bool:
    """
    Wait for Jellyseerr library sync to complete by polling the sync status endpoint.

    Polls GET {server_url}/api/v1/settings/jellyfin/sync with X-Api-Key header
    every poll_interval_seconds until running == false or timeout is reached.

    Args:
        server_url: Jellyseerr server URL
        api_key: Jellyseerr API key
        timeout_seconds: Maximum time to wait for sync completion (default: 300s/5min)
        poll_interval_seconds: Time between poll attempts (default: 5s)

    Returns:
        True if sync completed successfully, False if timed out or error occurred
    """
    server_url = server_url.rstrip("/")
    max_polls = timeout_seconds // poll_interval_seconds
    poll_count = 0

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            while poll_count < max_polls:
                response = await client.get(
                    f"{server_url}/api/v1/settings/jellyfin/sync",
                    headers={"X-Api-Key": api_key},
                )

                if response.status_code != 200:
                    logger.warning(
                        f"Failed to get Jellyseerr sync status: status={response.status_code}"
                    )
                    return False

                data = response.json()
                running = data.get("running", False)
                progress = data.get("progress", 0)
                total = data.get("total", 0)

                logger.info(
                    f"Jellyseerr sync status: {progress}/{total} items "
                    f"(poll {poll_count + 1}/{max_polls})"
                )

                if not running:
                    logger.info("Jellyseerr library sync completed successfully")
                    return True

                poll_count += 1
                if poll_count < max_polls:
                    await asyncio.sleep(poll_interval_seconds)

            # Timeout reached
            logger.warning(f"Jellyseerr library sync timed out after {timeout_seconds} seconds")
            return False

    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Failed to check Jellyseerr sync status: {e}")
        return False


async def wait_for_jellyfin_scan_completion(
    server_url: str,
    api_key: str,
    timeout_seconds: int = 300,
    poll_interval_seconds: int = 5,
) -> bool:
    """
    Wait for Jellyfin library scan to complete by polling the ScheduledTasks endpoint.

    Polls GET {server_url}/ScheduledTasks every poll_interval_seconds
    until the RefreshLibrary task has State == "Idle" or timeout is reached.

    IMPORTANT: Finds task by Key="RefreshLibrary", not Name (Name is localized).

    Args:
        server_url: Jellyfin server URL
        api_key: Jellyfin API key
        timeout_seconds: Maximum time to wait for scan completion (default: 300s/5min)
        poll_interval_seconds: Time between poll attempts (default: 5s)

    Returns:
        True if scan completed successfully, False if timed out or error occurred
    """
    server_url = server_url.rstrip("/")
    max_polls = timeout_seconds // poll_interval_seconds
    poll_count = 0

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            while poll_count < max_polls:
                response = await client.get(
                    f"{server_url}/ScheduledTasks",
                    headers=jellyfin_auth_headers(api_key),
                )

                if response.status_code != 200:
                    logger.warning(
                        f"Failed to get Jellyfin scheduled tasks: status={response.status_code}"
                    )
                    return False

                tasks = response.json()

                # Find the RefreshLibrary task by Key (not Name - Name is localized)
                refresh_task = None
                for task in tasks:
                    if task.get("Key") == "RefreshLibrary":
                        refresh_task = task
                        break

                if refresh_task is None:
                    logger.warning("RefreshLibrary task not found in Jellyfin scheduled tasks")
                    return False

                state = refresh_task.get("State", "Unknown")
                logger.info(
                    f"Jellyfin library scan status: {state} " f"(poll {poll_count + 1}/{max_polls})"
                )

                if state == "Idle":
                    logger.info("Jellyfin library scan completed successfully")
                    return True

                poll_count += 1
                if poll_count < max_polls:
                    await asyncio.sleep(poll_interval_seconds)

            # Timeout reached
            logger.warning(f"Jellyfin library scan timed out after {timeout_seconds} seconds")
            return False

    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Failed to check Jellyfin scan status: {e}")
        return False


async def send_sync_failure_notification(
    user_email: str,
    service: str,
    error_message: str,
) -> None:
    """
    Send a Slack notification about a sync failure.

    This is a fire-and-forget function - it logs errors but never raises.

    Args:
        user_email: Email of the user whose sync failed
        service: Name of the service that failed (e.g., "Jellyfin", "Jellyseerr")
        error_message: The error message describing the failure
    """
    settings = get_settings()
    webhook_url = settings.slack_webhook_sync_failures

    if not webhook_url:
        # Webhook not configured, silently skip
        return

    failure_time = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")

    # Create message in Slack Block Kit format
    message = {
        "blocks": [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"⚠️ {service} Sync Failed",
                    "emoji": True,
                },
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*User:*\n{user_email}"},
                    {"type": "mrkdwn", "text": f"*Service:*\n{service}"},
                ],
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Time:*\n{failure_time}"},
                    {"type": "mrkdwn", "text": f"*Error:*\n```{error_message[:200]}```"},
                ],
            },
        ],
        "text": f"Sync failed for {user_email}: {service} - {error_message}",  # Fallback text
    }

    try:
        await send_slack_message(webhook_url, message)
    except Exception as e:
        # Log but don't raise - this is fire-and-forget
        logger.warning(f"Failed to send sync failure notification for {user_email}: {e}")


class AggregatedWatchData(TypedDict):
    """Aggregated watch data from multiple users."""

    played: bool
    play_count: int
    last_played_date: str | None


def aggregate_user_watch_data(user_data_list: list[dict[str, Any]]) -> AggregatedWatchData:
    """
    Aggregate watch data from multiple Jellyfin users.

    Args:
        user_data_list: List of UserData dicts from different users

    Returns:
        AggregatedWatchData with:
        - played: True if ANY user has watched
        - play_count: Sum of all users' play counts
        - last_played_date: Most recent date across all users
    """
    played = False
    total_play_count = 0
    latest_played_date: str | None = None

    for user_data in user_data_list:
        if user_data.get("Played", False):
            played = True

        play_count = user_data.get("PlayCount", 0)
        total_play_count += play_count

        last_played = user_data.get("LastPlayedDate")
        if last_played:
            if latest_played_date is None or last_played > latest_played_date:
                latest_played_date = last_played

    return {
        "played": played,
        "play_count": total_play_count,
        "last_played_date": latest_played_date,
    }


async def fetch_jellyfin_users(server_url: str, api_key: str) -> list[dict[str, Any]]:
    """
    Fetch all users from Jellyfin API with retry on transient failures.

    Returns list of user dicts with Id and Name.
    """
    server_url = server_url.rstrip("/")

    async def _fetch() -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{server_url}/Users",
                headers=jellyfin_auth_headers(api_key),
            )
            response.raise_for_status()
            users: list[dict[str, Any]] = response.json()
            return users

    return await retry_with_backoff(_fetch, "Jellyfin")


async def fetch_jellyseerr_users(server_url: str, api_key: str) -> list[dict[str, Any]]:
    """
    Fetch all users from Jellyseerr API.

    Returns list of user dicts with id, displayName, email.
    Returns empty list on error (graceful degradation).
    """
    server_url = server_url.rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{server_url}/api/v1/user",
                headers={"X-Api-Key": api_key},
            )
            response.raise_for_status()
            data = response.json()
            # Jellyseerr returns {pageInfo, results} for paginated endpoints
            # The /user endpoint returns results array
            if isinstance(data, dict) and "results" in data:
                results: list[dict[str, Any]] = data["results"]
                return results
            elif isinstance(data, list):
                return list(data)
            return []
    except (httpx.RequestError, httpx.TimeoutException, httpx.HTTPStatusError) as e:
        logger.warning(f"Failed to fetch Jellyseerr users: {e}")
        return []


async def fetch_user_items(
    client: httpx.AsyncClient,
    server_url: str,
    api_key: str,
    user_id: str,
    user_name: str,
    user_index: int,
    total_users: int,
) -> list[dict[str, Any]]:
    """
    Fetch all movies and series for a specific Jellyfin user with retry on transient failures.

    Args:
        client: Shared httpx client
        server_url: Jellyfin server URL
        api_key: Jellyfin API key
        user_id: User's Jellyfin ID
        user_name: User's display name (for logging)
        user_index: 1-based index of user being processed
        total_users: Total number of users

    Returns list of media items with UserData for this user.
    """
    logger.info(f"Fetching user {user_index}/{total_users}: {user_name}")

    fields = ",".join(
        [
            "DateCreated",
            "DateLastSaved",
            "UserData",
            "Path",
            "Overview",
            "Genres",
            "Studios",
            "People",
            "ProductionYear",
            "DateLastMediaAdded",
            "MediaSources",
            "ProviderIds",
        ]
    )
    params: dict[str, str | int] = {
        "UserId": user_id,
        "IncludeItemTypes": "Movie,Series",
        "Recursive": "true",
        "Fields": fields,
        "SortBy": "SortName",
        "SortOrder": "Ascending",
        "StartIndex": 0,
        "Limit": 10000,
    }

    async def _fetch() -> list[dict[str, Any]]:
        response = await client.get(
            f"{server_url}/Users/{user_id}/Items",
            headers=jellyfin_auth_headers(api_key),
            params=params,
        )
        response.raise_for_status()
        data = response.json()
        items: list[dict[str, Any]] = data.get("Items", [])
        return items

    items = await retry_with_backoff(_fetch, "Jellyfin")
    logger.info(f"User {user_name}: {len(items)} items")
    return items


async def fetch_all_users_media(server_url: str, api_key: str) -> list[dict[str, Any]]:
    """
    Fetch media from all Jellyfin users and aggregate watch data.

    Uses asyncio.gather() to parallelize user fetches (6-15 users expected).

    Watch data aggregation:
    - played = True if ANY user has watched
    - last_played_date = most recent date across all users
    - play_count = sum of all users' play counts

    Returns list of media items with aggregated UserData.
    """
    server_url = server_url.rstrip("/")

    # Fetch list of users
    users = await fetch_jellyfin_users(server_url, api_key)

    if not users:
        logger.warning("No users found in Jellyfin")
        return []

    logger.info(f"Found {len(users)} Jellyfin users, fetching items for each...")

    # Dictionary to store items by ID with watch data from all users
    items_dict: dict[str, dict[str, Any]] = {}

    async with httpx.AsyncClient(timeout=60.0) as client:
        # Create tasks for all users
        tasks = [
            fetch_user_items(
                client,
                server_url,
                api_key,
                user["Id"],
                user.get("Name", "Unknown"),
                idx + 1,
                len(users),
            )
            for idx, user in enumerate(users)
        ]

        # Execute all user fetches in parallel
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Process results from each user
        for user, result in zip(users, results):
            if isinstance(result, Exception):
                logger.warning(
                    f"Failed to fetch items for user {user.get('Name', 'Unknown')}: {result}"
                )
                continue

            user_items = cast(list[dict[str, Any]], result)

            for item in user_items:
                item_id = item.get("Id")
                if not item_id:
                    continue

                # First time seeing this item - store it
                if item_id not in items_dict:
                    # Create a copy without UserData (we'll aggregate UserData separately)
                    item_copy = item.copy()
                    item_copy.pop("UserData", None)
                    items_dict[item_id] = {
                        "item": item_copy,
                        "user_data_list": [],
                    }

                # Add this user's watch data
                user_data = item.get("UserData", {})
                if user_data.get("PlayCount", 0) > 0 or user_data.get("Played", False):
                    items_dict[item_id]["user_data_list"].append(user_data)

    # Convert back to list with aggregated UserData
    result_items: list[dict[str, Any]] = []
    for item_id, data in items_dict.items():
        item = data["item"].copy()
        user_data_list = data["user_data_list"]

        # Aggregate watch data from all users
        aggregated = aggregate_user_watch_data(user_data_list)

        # Create aggregated UserData in Jellyfin format
        item["UserData"] = {
            "Played": aggregated["played"],
            "PlayCount": aggregated["play_count"],
            "LastPlayedDate": aggregated["last_played_date"],
        }

        result_items.append(item)

    logger.info(f"Aggregated {len(result_items)} media items from {len(users)} users")
    return result_items


async def fetch_media_details(
    client: httpx.AsyncClient,
    server_url: str,
    api_key: str,
    tmdb_id: int,
    media_type: str,
    language: str = "en",
) -> dict[str, Any]:
    """
    Fetch media details (including title) from Jellyseerr API.

    Args:
        client: httpx client to reuse connection
        server_url: Jellyseerr server URL
        api_key: Jellyseerr API key
        tmdb_id: TMDB ID of the media
        media_type: "movie" or "tv"
        language: Language code for titles (default: "en")

    Returns dict with title and other media info, or empty dict on failure.
    """
    endpoint = "movie" if media_type == "movie" else "tv"

    try:
        response = await client.get(
            f"{server_url}/api/v1/{endpoint}/{tmdb_id}",
            headers={"X-Api-Key": api_key},
            params={"language": language},
        )
        if response.status_code == 200:
            data: dict[str, Any] = response.json()
            return data
        else:
            logger.warning(f"Failed to fetch {media_type} TMDB {tmdb_id}: {response.status_code}")
            return {}
    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(
            f"Error fetching {media_type} details for TMDB {tmdb_id} (language={language}): {e}"
        )
        return {}


async def fetch_jellyfin_media(server_url: str, api_key: str) -> list[dict[str, Any]]:
    """
    Fetch all movies and series from Jellyfin API with multi-user watch data.

    This function fetches items from ALL Jellyfin users and aggregates watch data:
    - played = True if ANY user has watched
    - last_played_date = most recent date across all users
    - play_count = sum of all users' play counts

    Based on original_script.py:aggregate_all_user_data
    """
    try:
        return await fetch_all_users_media(server_url, api_key)
    except httpx.HTTPStatusError as e:
        logger.error(f"Jellyfin API error: {e.response.status_code}")
        raise
    except httpx.RequestError as e:
        logger.error(f"Jellyfin connection error: {e}")
        raise


async def fetch_jellyfin_media_with_progress(
    server_url: str, api_key: str, db: AsyncSession, user_id: int
) -> list[dict[str, Any]]:
    """
    Fetch all movies and series from Jellyfin API with progress updates.

    Same as fetch_jellyfin_media but updates sync progress in database
    for frontend polling.
    """
    server_url = server_url.rstrip("/")

    try:
        # Fetch list of users
        users = await fetch_jellyfin_users(server_url, api_key)

        if not users:
            logger.warning("No users found in Jellyfin")
            return []

        total_users = len(users)
        logger.info(f"Found {total_users} Jellyfin users, fetching items for each...")

        # Update progress with total user count
        await update_sync_progress(
            db,
            user_id,
            current_step="syncing_media",
            current_step_progress=0,
            current_step_total=total_users,
            current_user_name=None,
        )

        # Dictionary to store items by ID with watch data from all users
        items_dict: dict[str, dict[str, Any]] = {}

        async with httpx.AsyncClient(timeout=60.0) as client:
            # Process users sequentially to update progress (with some parallelism)
            # Batch users in groups of 3 for better progress visibility
            batch_size = 3
            for batch_start in range(0, total_users, batch_size):
                batch_end = min(batch_start + batch_size, total_users)
                batch_users = users[batch_start:batch_end]

                # Update progress to show first user in current batch
                first_user_name = batch_users[0].get("Name", "Unknown")
                await update_sync_progress(
                    db,
                    user_id,
                    current_step_progress=batch_start + 1,
                    current_user_name=first_user_name,
                )

                # Create tasks for this batch
                tasks = [
                    fetch_user_items(
                        client,
                        server_url,
                        api_key,
                        user["Id"],
                        user.get("Name", "Unknown"),
                        batch_start + idx + 1,
                        total_users,
                    )
                    for idx, user in enumerate(batch_users)
                ]

                # Execute batch in parallel
                results = await asyncio.gather(*tasks, return_exceptions=True)

                # Process results from this batch
                for user, result in zip(batch_users, results):
                    if isinstance(result, Exception):
                        user_name = user.get("Name", "Unknown")
                        logger.warning(f"Failed to fetch items for {user_name}: {result}")
                        continue

                    user_items = cast(list[dict[str, Any]], result)

                    for item in user_items:
                        item_id = item.get("Id")
                        if not item_id:
                            continue

                        # First time seeing this item - store it
                        if item_id not in items_dict:
                            # Create a copy without UserData (we'll aggregate UserData separately)
                            item_copy = item.copy()
                            item_copy.pop("UserData", None)
                            items_dict[item_id] = {
                                "item": item_copy,
                                "user_data_list": [],
                            }

                        # Add this user's watch data
                        user_data = item.get("UserData", {})
                        if user_data.get("PlayCount", 0) > 0 or user_data.get("Played", False):
                            items_dict[item_id]["user_data_list"].append(user_data)

        # Convert back to list with aggregated UserData
        result_items: list[dict[str, Any]] = []
        for item_id, data in items_dict.items():
            item = data["item"].copy()
            user_data_list = data["user_data_list"]

            # Aggregate watch data from all users
            aggregated = aggregate_user_watch_data(user_data_list)

            # Create aggregated UserData in Jellyfin format
            item["UserData"] = {
                "Played": aggregated["played"],
                "PlayCount": aggregated["play_count"],
                "LastPlayedDate": aggregated["last_played_date"],
            }

            result_items.append(item)

        logger.info(f"Aggregated {len(result_items)} media items from {total_users} users")
        return result_items

    except httpx.HTTPStatusError as e:
        logger.error(f"Jellyfin API error: {e.response.status_code}")
        raise
    except httpx.RequestError as e:
        logger.error(f"Jellyfin connection error: {e}")
        raise


async def fetch_jellyseerr_season_episodes(
    client: httpx.AsyncClient,
    server_url: str,
    api_key: str,
    tmdb_id: int,
    season_number: int,
) -> list[dict[str, Any]]:
    """
    Fetch episode details for a TV season from Jellyseerr API.

    Args:
        client: httpx client to reuse connection
        server_url: Jellyseerr server URL
        api_key: Jellyseerr API key
        tmdb_id: TMDB ID of the TV show
        season_number: Season number to fetch episodes for

    Returns:
        List of episode dicts with {episodeNumber, name, airDate}.
        Returns empty list on error (graceful failure).
    """
    try:
        response = await client.get(
            f"{server_url}/api/v1/tv/{tmdb_id}/season/{season_number}",
            headers={"X-Api-Key": api_key},
        )
        if response.status_code == 200:
            data = response.json()
            episodes = data.get("episodes", [])
            # Extract only required fields
            return [
                {
                    "episodeNumber": ep.get("episodeNumber"),
                    "name": ep.get("name"),
                    "airDate": ep.get("airDate"),
                }
                for ep in episodes
            ]
        else:
            logger.warning(
                f"Failed to fetch season {season_number} episodes for TMDB {tmdb_id}: "
                f"{response.status_code}"
            )
            return []
    except (httpx.RequestError, httpx.TimeoutException) as e:
        logger.warning(f"Error fetching season {season_number} episodes for TMDB {tmdb_id}: {e}")
        return []


def extract_title_from_request(req: dict[str, Any]) -> str:
    """
    Extract title from a Jellyseerr request using embedded data.

    Uses fallback chain: title → name → originalTitle → originalName → tmdbId

    No separate API calls are made - all data comes from the request response.
    """
    media = req.get("media", {})

    # Try fields in order of preference
    # Movies typically have 'title' and 'originalTitle'
    # TV shows typically have 'name' and 'originalName'
    title = (
        media.get("title")
        or media.get("name")
        or media.get("originalTitle")
        or media.get("originalName")
    )

    if title:
        return str(title)

    # Last resort: use TMDB ID
    tmdb_id = media.get("tmdbId")
    if tmdb_id:
        return f"TMDB-{tmdb_id}"

    return "Unknown"


def extract_french_title_from_request(req: dict[str, Any]) -> str | None:
    """
    Extract French title from a Jellyseerr request using embedded data.

    Returns None if no French title is available.
    """
    media = req.get("media", {})

    # French titles are stored as title_fr (movies) or name_fr (TV)
    title_fr = media.get("title_fr") or media.get("name_fr")

    return str(title_fr) if title_fr else None


def extract_release_date_from_request(req: dict[str, Any]) -> str | None:
    """
    Extract release date from a Jellyseerr request using embedded data.

    For movies: uses media.releaseDate
    For TV shows: uses media.firstAirDate

    Returns date string in format stored by Jellyseerr (typically YYYY-MM-DD).
    """
    media = req.get("media", {})
    media_type = media.get("mediaType", "")

    release_date: str | None = None
    if media_type == "movie":
        release_date = media.get("releaseDate")
    elif media_type == "tv":
        release_date = media.get("firstAirDate")

    return release_date


async def fetch_jellyseerr_requests(server_url: str, api_key: str) -> list[dict[str, Any]]:
    """
    Fetch all requests from Jellyseerr API with pagination and retry on transient failures.

    Based on original_script.py:fetch_jellyseer_requests

    The /api/v1/request endpoint does not include titles in the media object,
    so we make additional calls to /api/v1/movie/{tmdbId} or /api/v1/tv/{tmdbId}
    to fetch the actual titles. Results are cached to avoid duplicate calls.
    """
    server_url = server_url.rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            all_requests: list[dict[str, Any]] = []
            page = 1
            take = 50

            while True:
                params = {
                    "take": take,
                    "skip": (page - 1) * take,
                }

                async def _fetch_page() -> dict[str, Any]:
                    response = await client.get(
                        f"{server_url}/api/v1/request",
                        headers={"X-Api-Key": api_key},
                        params=params,
                    )
                    response.raise_for_status()
                    result: dict[str, Any] = response.json()
                    return result

                data = await retry_with_backoff(_fetch_page, "Jellyseerr")
                page_results = data.get("results", [])
                page_info = data.get("pageInfo", {})

                all_requests.extend(page_results)

                total_pages = page_info.get("pages", 1)
                if page >= total_pages or len(page_results) == 0:
                    break

                page += 1

                if page > 100:  # Safety limit
                    break

            logger.info(f"Fetched {len(all_requests)} requests from Jellyseerr")

            # Enrich requests with titles from media detail endpoints
            # Use caches to avoid duplicate lookups for the same TMDB ID
            # Cache key format: (media_type, tmdb_id)
            title_cache_en: dict[tuple[str, int], dict[str, Any]] = {}
            title_cache_fr: dict[tuple[str, int], dict[str, Any]] = {}

            for req in all_requests:
                media = req.get("media", {})
                tmdb_id = media.get("tmdbId")
                media_type = media.get("mediaType", "")

                if not tmdb_id or not media_type:
                    continue

                cache_key = (media_type, tmdb_id)

                # Fetch English title (default)
                if cache_key not in title_cache_en:
                    details_en = await fetch_media_details(
                        client, server_url, api_key, tmdb_id, media_type, language="en"
                    )
                    title_cache_en[cache_key] = details_en

                # Fetch French title
                if cache_key not in title_cache_fr:
                    details_fr = await fetch_media_details(
                        client, server_url, api_key, tmdb_id, media_type, language="fr"
                    )
                    title_cache_fr[cache_key] = details_fr

                # Merge title info into the media object
                details_en = title_cache_en[cache_key]
                details_fr = title_cache_fr[cache_key]

                if details_en:
                    # Movies have 'title', TV shows have 'name'
                    if media_type == "movie":
                        media["title"] = details_en.get("title")
                        media["originalTitle"] = details_en.get("originalTitle")
                        media["releaseDate"] = details_en.get("releaseDate")
                    else:  # tv
                        media["name"] = details_en.get("name")
                        media["originalName"] = details_en.get("originalName")
                        media["firstAirDate"] = details_en.get("firstAirDate")

                # Add French titles (using same keys but with _fr suffix)
                if details_fr:
                    if media_type == "movie":
                        media["title_fr"] = details_fr.get("title")
                    else:  # tv
                        media["name_fr"] = details_fr.get("name")
                        # Not in media["seasons"]: that list is Jellyseerr's own, with its statuses
                        media["season_episode_counts"] = {
                            season["seasonNumber"]: season["episodeCount"]
                            for season in details_fr.get("seasons") or []
                            if season.get("seasonNumber") is not None
                            and season.get("episodeCount") is not None
                        }
                    media["genres"] = details_fr.get("genres")

                # Fetch episode details for partially available (status 4) TV shows
                if media_type == "tv" and media.get("status") == 4:
                    seasons = media.get("seasons", [])
                    for season in seasons:
                        season_number = season.get("seasonNumber")
                        # Skip specials (season 0) and missing season numbers
                        if season_number is None or season_number == 0:
                            continue

                        # Fetch episodes for this season
                        episodes = await fetch_jellyseerr_season_episodes(
                            client, server_url, api_key, tmdb_id, season_number
                        )
                        season["episodes"] = episodes

            logger.info(
                f"Enriched {len(title_cache_en)} unique media items with English and French titles"
            )
            return all_requests

    except httpx.HTTPStatusError as e:
        logger.error(f"Jellyseerr API error: {e.response.status_code}")
        raise
    except httpx.RequestError as e:
        logger.error(f"Jellyseerr connection error: {e}")
        raise


def extract_size_from_item(item: dict[str, Any]) -> int | None:
    """Extract total size in bytes from media sources."""
    media_sources = item.get("MediaSources", [])
    if not media_sources:
        return None

    total_size = 0
    for source in media_sources:
        size = source.get("Size")
        if size:
            total_size += size

    return total_size if total_size > 0 else None


# Language code variants recognized by the system
ENGLISH_CODES = {"eng", "en", "english"}
FRENCH_CODES = {"fre", "fr", "french", "fra"}


class LanguageCheckResult(TypedDict):
    """Result of language check for a media item or episode."""

    has_english: bool
    has_french: bool
    has_french_subs: bool
    missing_languages: list[str]


class ProblematicEpisode(TypedDict):
    """Episode with language issues."""

    identifier: str  # e.g., "S01E05"
    name: str
    season: int
    episode: int
    missing_languages: list[str]


class SeriesLanguageCheckResult(TypedDict):
    """Result of language check for an entire series."""

    language_check_result: LanguageCheckResult
    problematic_episodes: list[ProblematicEpisode]


def check_episode_audio_languages(episode: dict[str, Any]) -> LanguageCheckResult:
    """
    Check if an episode has English and French audio tracks.

    Args:
        episode: Episode dict with MediaSources containing MediaStreams

    Returns:
        LanguageCheckResult with has_english, has_french, has_french_subs, missing_languages
    """
    result: LanguageCheckResult = {
        "has_english": False,
        "has_french": False,
        "has_french_subs": False,
        "missing_languages": [],
    }

    media_sources = episode.get("MediaSources", [])
    if not media_sources:
        # No media sources - can't check, assume OK
        result["has_english"] = True
        result["has_french"] = True
        return result

    # Get the first media source
    media_source = media_sources[0]
    media_streams = media_source.get("MediaStreams", [])

    for stream in media_streams:
        stream_type = stream.get("Type", "").lower()
        language = stream.get("Language", "unknown").lower()

        if stream_type == "audio":
            if language in ENGLISH_CODES:
                result["has_english"] = True
            if language in FRENCH_CODES:
                result["has_french"] = True

        elif stream_type == "subtitle":
            if language in FRENCH_CODES:
                result["has_french_subs"] = True

    # Determine what's missing
    if not result["has_english"]:
        result["missing_languages"].append("missing_en_audio")
    if not result["has_french"]:
        result["missing_languages"].append("missing_fr_audio")

    return result


async def check_series_episodes_languages(
    client: httpx.AsyncClient,
    server_url: str,
    api_key: str,
    series_id: str,
    series_name: str,
    exempt_episodes: set[tuple[str, int, int]] | None = None,
) -> SeriesLanguageCheckResult:
    """
    Check language tracks for all episodes in a series.

    Args:
        client: httpx client for API calls
        server_url: Jellyfin server URL
        api_key: Jellyfin API key
        series_id: Jellyfin series ID
        series_name: Series name for logging
        exempt_episodes: Optional set of (jellyfin_id, season, episode) tuples
                        to skip from language checks

    Returns:
        SeriesLanguageCheckResult with aggregated language_check_result
        and problematic_episodes list
    """
    # Default result: assume OK if we can't check
    result: SeriesLanguageCheckResult = {
        "language_check_result": {
            "has_english": True,
            "has_french": True,
            "has_french_subs": False,
            "missing_languages": [],
        },
        "problematic_episodes": [],
    }

    # Fetch seasons for this series
    seasons = await fetch_series_seasons(client, server_url, api_key, series_id)

    if not seasons:
        logger.debug(f"No seasons found for series '{series_name}'")
        return result

    # Track aggregated state across all episodes
    all_have_english = True
    all_have_french = True
    any_have_french_subs = False
    problematic_episodes: list[ProblematicEpisode] = []

    for season in seasons:
        season_id = season.get("Id")
        if not season_id:
            continue

        # Fetch episodes for this season (with MediaStreams for language info)
        episodes = await fetch_season_episodes(client, server_url, api_key, season_id)

        for episode in episodes:
            season_num = episode.get("ParentIndexNumber", 0)
            episode_num = episode.get("IndexNumber", 0)

            # Skip exempt episodes
            if exempt_episodes and (series_id, season_num, episode_num) in exempt_episodes:
                logger.debug(
                    f"Skipping exempt episode {series_name} S{season_num:02d}E{episode_num:02d}"
                )
                continue

            lang_result = check_episode_audio_languages(episode)

            # Update aggregated state
            if not lang_result["has_english"]:
                all_have_english = False
            if not lang_result["has_french"]:
                all_have_french = False
            if lang_result["has_french_subs"]:
                any_have_french_subs = True

            # Track problematic episodes
            if lang_result["missing_languages"]:
                identifier = f"S{season_num:02d}E{episode_num:02d}"

                problematic_episodes.append(
                    {
                        "identifier": identifier,
                        "name": episode.get("Name", "Unknown"),
                        "season": season_num,
                        "episode": episode_num,
                        "missing_languages": lang_result["missing_languages"],
                    }
                )

    # Build aggregated result
    aggregated_missing: list[str] = []
    if not all_have_english:
        aggregated_missing.append("missing_en_audio")
    if not all_have_french:
        aggregated_missing.append("missing_fr_audio")

    result["language_check_result"] = {
        "has_english": all_have_english,
        "has_french": all_have_french,
        "has_french_subs": any_have_french_subs,
        "missing_languages": aggregated_missing,
    }
    result["problematic_episodes"] = problematic_episodes

    return result


async def fetch_series_seasons(
    client: httpx.AsyncClient,
    server_url: str,
    api_key: str,
    series_id: str,
) -> list[dict[str, Any]]:
    """
    Fetch all seasons for a series from Jellyfin API with retry on transient failures.

    Returns list of season dicts with Id and IndexNumber.
    """
    params = {
        "ParentId": series_id,
        "IncludeItemTypes": "Season",
    }

    async def _fetch() -> list[dict[str, Any]]:
        response = await client.get(
            f"{server_url}/Items",
            headers=jellyfin_auth_headers(api_key),
            params=params,
        )
        response.raise_for_status()
        data = response.json()
        seasons: list[dict[str, Any]] = data.get("Items", [])
        return seasons

    return await retry_with_backoff(_fetch, "Jellyfin")


async def fetch_season_episodes(
    client: httpx.AsyncClient,
    server_url: str,
    api_key: str,
    season_id: str,
    jellyfin_user_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    Fetch all episodes for a season from Jellyfin API with retry on transient failures.

    Args:
        client: httpx client
        server_url: Jellyfin server URL
        api_key: Jellyfin API key
        season_id: Jellyfin season ID
        jellyfin_user_id: Optional Jellyfin user ID for user-specific UserData

    Returns list of episode dicts with MediaSources for size calculation
    and UserData for watch status aggregation.
    """
    params: dict[str, str] = {
        "ParentId": season_id,
        "IncludeItemTypes": "Episode",
        "Fields": "MediaSources,UserData",
        "Recursive": "true",
    }

    # Add user ID to get user-specific watch data
    if jellyfin_user_id:
        params["UserId"] = jellyfin_user_id

    async def _fetch() -> list[dict[str, Any]]:
        response = await client.get(
            f"{server_url}/Items",
            headers=jellyfin_auth_headers(api_key),
            params=params,
        )
        response.raise_for_status()
        data = response.json()
        episodes: list[dict[str, Any]] = data.get("Items", [])
        return episodes

    return await retry_with_backoff(_fetch, "Jellyfin")


async def fetch_series_episodes(
    client: httpx.AsyncClient,
    server_url: str,
    api_key: str,
    series_id: str,
    jellyfin_user_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    Fetch ALL episodes for a series from Jellyfin API with retry on transient failures.

    This fetches all episodes across all seasons in a single API call, which is more
    efficient than calling fetch_season_episodes() for each season individually when
    aggregating watch data across users.

    Args:
        client: httpx client
        server_url: Jellyfin server URL
        api_key: Jellyfin API key
        series_id: Jellyfin series ID
        jellyfin_user_id: Optional Jellyfin user ID for user-specific UserData

    Returns list of episode dicts with MediaSources for size calculation
    and UserData for watch status aggregation.
    """
    params: dict[str, str] = {
        "ParentId": series_id,
        "IncludeItemTypes": "Episode",
        "Fields": "MediaSources,UserData",
        "Recursive": "true",
    }

    # Add user ID to get user-specific watch data
    if jellyfin_user_id:
        params["UserId"] = jellyfin_user_id

    async def _fetch() -> list[dict[str, Any]]:
        response = await client.get(
            f"{server_url}/Items",
            headers=jellyfin_auth_headers(api_key),
            params=params,
        )
        response.raise_for_status()
        data = response.json()
        episodes: list[dict[str, Any]] = data.get("Items", [])
        return episodes

    return await retry_with_backoff(_fetch, "Jellyfin")


def calculate_season_total_size(episodes: list[dict[str, Any]]) -> int:
    """Calculate total size of all episodes in a season."""
    total_size = 0
    for episode in episodes:
        size = extract_size_from_item(episode)
        if size:
            total_size += size
    return total_size


def get_most_recent_episode_played_date(episodes: list[dict[str, Any]]) -> str | None:
    """
    Get the most recent LastPlayedDate from a list of episodes.

    Args:
        episodes: List of episode dicts with UserData

    Returns:
        Most recent LastPlayedDate string, or None if no episodes were played
    """
    most_recent: str | None = None

    for episode in episodes:
        user_data = episode.get("UserData", {})
        last_played = user_data.get("LastPlayedDate")

        if last_played:
            if most_recent is None or last_played > most_recent:
                most_recent = last_played

    return most_recent


def check_episodes_languages(
    episodes: list[dict[str, Any]],
    series_id: str,
    exempt_episodes: set[tuple[str, int, int]] | None = None,
) -> SeriesLanguageCheckResult:
    """
    Check language tracks for a list of episodes.

    This is an inline version of check_series_episodes_languages() that works
    on already-fetched episode data, avoiding duplicate API calls.

    Args:
        episodes: List of episode dicts with MediaSources/MediaStreams
        series_id: Jellyfin series ID (for exempt episode matching)
        exempt_episodes: Optional set of (jellyfin_id, season, episode) tuples
                        to skip from language checks

    Returns:
        SeriesLanguageCheckResult with aggregated language_check_result
        and problematic_episodes list
    """
    # Default result: assume OK if no episodes
    result: SeriesLanguageCheckResult = {
        "language_check_result": {
            "has_english": True,
            "has_french": True,
            "has_french_subs": False,
            "missing_languages": [],
        },
        "problematic_episodes": [],
    }

    if not episodes:
        return result

    # Track aggregated state across all episodes
    all_have_english = True
    all_have_french = True
    any_have_french_subs = False
    problematic_episodes: list[ProblematicEpisode] = []

    for episode in episodes:
        season_num = episode.get("ParentIndexNumber", 0)
        episode_num = episode.get("IndexNumber", 0)

        # Skip exempt episodes
        if exempt_episodes and (series_id, season_num, episode_num) in exempt_episodes:
            continue

        lang_result = check_episode_audio_languages(episode)

        # Update aggregated state
        if not lang_result["has_english"]:
            all_have_english = False
        if not lang_result["has_french"]:
            all_have_french = False
        if lang_result["has_french_subs"]:
            any_have_french_subs = True

        # Track problematic episodes
        if lang_result["missing_languages"]:
            identifier = f"S{season_num:02d}E{episode_num:02d}"

            problematic_episodes.append(
                {
                    "identifier": identifier,
                    "name": episode.get("Name", "Unknown"),
                    "season": season_num,
                    "episode": episode_num,
                    "missing_languages": lang_result["missing_languages"],
                }
            )

    # Build aggregated result
    aggregated_missing: list[str] = []
    if not all_have_english:
        aggregated_missing.append("missing_en_audio")
    if not all_have_french:
        aggregated_missing.append("missing_fr_audio")

    result["language_check_result"] = {
        "has_english": all_have_english,
        "has_french": all_have_french,
        "has_french_subs": any_have_french_subs,
        "missing_languages": aggregated_missing,
    }
    result["problematic_episodes"] = problematic_episodes

    return result


async def calculate_season_sizes(
    db: AsyncSession,
    user_id: int,
    server_url: str,
    api_key: str,
) -> None:
    """
    Calculate and store season sizes, total series size, last_played_date,
    and language check results for all series in user's cache.

    Optimized (US-59.4): Fetches episode data once and reuses for:
    - Size calculation
    - Language check
    - Watch data aggregation (one batch call per user per series)

    This function:
    1. Fetches all series from cached_media_items for the user
    2. Fetches all Jellyfin users (to aggregate watch data across users)
    3. For each series:
       a. Fetches seasons once (reused for size + language)
       b. Fetches episodes once per season (reused for size + language)
       c. Fetches episodes once per user (batched at series level)
    4. Stores largest_season_size_bytes, size_bytes, last_played_date,
       language_check_result, problematic_episodes

    Args:
        db: Database session
        user_id: User ID
        server_url: Jellyfin server URL
        api_key: Decrypted Jellyfin API key
    """
    server_url = server_url.rstrip("/")

    # Fetch all series from cache
    result = await db.execute(
        select(CachedMediaItem).where(
            CachedMediaItem.user_id == user_id,
            CachedMediaItem.media_type == "Series",
        )
    )
    series_items = result.scalars().all()

    if not series_items:
        logger.info("No series found for user, skipping season size calculation")
        return

    # Fetch exempt episodes for language checks (US-52.3)
    from app.services.content import get_episode_exempt_set

    exempt_episodes = await get_episode_exempt_set(db, user_id)
    if exempt_episodes:
        logger.debug(f"Found {len(exempt_episodes)} exempt episodes for user {user_id}")

    # Fetch Jellyfin users to aggregate watch data
    jellyfin_users = await fetch_jellyfin_users(server_url, api_key)
    if not jellyfin_users:
        logger.warning("No Jellyfin users found, episode watch data will not be aggregated")

    logger.info(f"Calculating season sizes for {len(series_items)} series...")

    async with httpx.AsyncClient(timeout=60.0) as client:
        for series in series_items:
            try:
                # Fetch seasons for this series (ONCE - reused for size + language)
                seasons = await fetch_series_seasons(
                    client, server_url, api_key, series.jellyfin_id
                )

                if not seasons:
                    logger.debug(f"No seasons found for series '{series.name}'")
                    continue

                # Collect all episodes per season (ONCE - reused for size + language)
                largest_season_size = 0
                total_series_size = 0
                all_episodes: list[dict[str, Any]] = []

                for season in seasons:
                    season_id = season.get("Id")
                    if not season_id:
                        continue

                    # Fetch episodes ONCE per season (reused for size AND language)
                    episodes = await fetch_season_episodes(client, server_url, api_key, season_id)
                    all_episodes.extend(episodes)

                    # Calculate season size from fetched data
                    season_size = calculate_season_total_size(episodes)
                    total_series_size += season_size

                    if season_size > largest_season_size:
                        largest_season_size = season_size

                # Check language tracks using already-fetched episode data (no extra API calls)
                lang_result = check_episodes_languages(
                    all_episodes,
                    series.jellyfin_id,
                    exempt_episodes=exempt_episodes if exempt_episodes else None,
                )
                series.language_check_result = dict(lang_result["language_check_result"])
                series.problematic_episodes = [
                    dict(ep) for ep in lang_result["problematic_episodes"]
                ]

                if lang_result["problematic_episodes"]:
                    logger.debug(
                        f"Series '{series.name}': {len(lang_result['problematic_episodes'])} "
                        f"episodes with language issues"
                    )

                # Fetch episode watch data from each Jellyfin user
                # OPTIMIZED: One call per user per series (not per season per user)
                all_episodes_watch_data: list[dict[str, Any]] = []
                for jf_user in jellyfin_users:
                    jf_user_id = jf_user.get("Id")
                    if not jf_user_id:
                        continue

                    # Fetch ALL episodes for this user at series level (1 call instead of N)
                    user_episodes = await fetch_series_episodes(
                        client, server_url, api_key, series.jellyfin_id, jf_user_id
                    )
                    all_episodes_watch_data.extend(user_episodes)

                # Update the series with sizes
                if largest_season_size > 0:
                    series.largest_season_size_bytes = largest_season_size
                if total_series_size > 0:
                    series.size_bytes = total_series_size
                    logger.debug(
                        f"Series '{series.name}': total = "
                        f"{total_series_size / (1024**3):.2f} GB, "
                        f"largest season = {largest_season_size / (1024**3):.2f} GB"
                    )

                # Aggregate last_played_date from all users' episode data
                series_last_played = get_most_recent_episode_played_date(all_episodes_watch_data)
                if series_last_played:
                    series.last_played_date = series_last_played
                    logger.debug(f"Series '{series.name}': last_played_date = {series_last_played}")

            except (httpx.RequestError, httpx.HTTPStatusError) as e:
                logger.warning(f"Failed to calculate season sizes for series '{series.name}': {e}")
                # Continue to next series on error
                continue

    # Commit to release database locks
    await db.commit()


def check_movie_audio_languages(item: dict[str, Any]) -> LanguageCheckResult:
    """
    Check if a movie has English and French audio tracks from raw_data.

    Args:
        item: Media item dict with MediaSources containing MediaStreams

    Returns:
        LanguageCheckResult with has_english, has_french, has_french_subs, missing_languages
    """
    # Reuse the episode check function since structure is identical
    return check_episode_audio_languages(item)


async def cache_media_items(db: AsyncSession, user_id: int, items: list[dict[str, Any]]) -> int:
    """Cache media items in database, replacing old data.

    Commits immediately after caching to release database locks.
    For movies, also checks and stores language_check_result from raw_data.MediaSources.
    """
    # Delete existing cached items for this user
    await db.execute(delete(CachedMediaItem).where(CachedMediaItem.user_id == user_id))

    # Insert new items
    cached_count = 0
    for item in items:
        user_data = item.get("UserData", {})
        media_type = item.get("Type", "Unknown")

        # For movies, check language tracks from raw_data.MediaSources
        language_check_result = None
        if media_type == "Movie":
            language_check_result = check_movie_audio_languages(item)

        cached_item = CachedMediaItem(
            user_id=user_id,
            jellyfin_id=item.get("Id", ""),
            name=item.get("Name", "Unknown"),
            media_type=media_type,
            production_year=item.get("ProductionYear"),
            date_created=item.get("DateCreated"),
            path=item.get("Path"),
            size_bytes=extract_size_from_item(item),
            played=user_data.get("Played", False),
            play_count=user_data.get("PlayCount", 0),
            last_played_date=user_data.get("LastPlayedDate"),
            raw_data=item,
            language_check_result=language_check_result,  # Store movie language check
        )
        db.add(cached_item)
        cached_count += 1

    # Commit to release database locks (important for SQLite concurrency)
    await db.commit()
    return cached_count


async def cache_jellyseerr_requests(
    db: AsyncSession,
    user_id: int,
    requests: list[dict[str, Any]],
    sonarr_history: dict[int, list[dict[str, Any]]] | None = None,
    sonarr_complete_seasons: dict[int, list[int]] | None = None,
    sonarr_upgrades: dict[int, list[SonarrUpgrade]] | None = None,
) -> int:
    """Cache Jellyseerr requests in database, replacing old data.

    Commits immediately after caching to release database locks.

    Args:
        db: Database session
        user_id: User ID
        requests: List of Jellyseerr request dicts
        sonarr_history: Optional dict mapping TMDB ID to list of episode additions.
            If provided, TV show requests will have sonarr_history added to raw_data.
        sonarr_complete_seasons: Optional dict mapping TMDB ID to the seasons Sonarr
            has every episode of. Stored in raw_data for TV requests.
        sonarr_upgrades: Optional dict mapping TMDB ID to the episodes Sonarr deleted
            for an upgrade. None means unknown: TV requests then hold no such key,
            where a show without any upgrade holds an empty list.
    """
    # Delete existing cached requests for this user
    await db.execute(
        delete(CachedJellyseerrRequest).where(CachedJellyseerrRequest.user_id == user_id)
    )

    # Insert new requests
    cached_count = 0
    for req in requests:
        media = req.get("media", {})
        requested_by = req.get("requestedBy", {})

        # Extract title using fallback chain (from embedded data, no extra API calls)
        title = extract_title_from_request(req)

        # Extract French title (may be None if not available)
        title_fr = extract_french_title_from_request(req)

        # Extract release date (movies: releaseDate, TV: firstAirDate)
        release_date = extract_release_date_from_request(req)

        # Build raw_data, optionally including Sonarr history for TV shows
        raw_data = req.copy() if req else {}
        tmdb_id = media.get("tmdbId")
        media_type = media.get("mediaType", "unknown")

        # Add Sonarr history for TV shows if available
        if sonarr_history and media_type == "tv" and tmdb_id and tmdb_id in sonarr_history:
            raw_data["sonarr_history"] = sonarr_history[tmdb_id]

        if (
            sonarr_complete_seasons
            and media_type == "tv"
            and tmdb_id
            and tmdb_id in sonarr_complete_seasons
        ):
            raw_data["sonarr_complete_seasons"] = sonarr_complete_seasons[tmdb_id]

        if sonarr_upgrades is not None and media_type == "tv" and tmdb_id:
            raw_data["sonarr_upgrades"] = sonarr_upgrades.get(tmdb_id, [])

        cached_request = CachedJellyseerrRequest(
            user_id=user_id,
            jellyseerr_id=req.get("id", 0),
            jellyseerr_media_id=media.get("id"),  # media.id for deletion (distinct from request.id)
            tmdb_id=tmdb_id,
            media_type=media_type,
            status=req.get("status", 0),
            title=title,
            title_fr=title_fr,
            requested_by=requested_by.get("displayName"),
            created_at_source=req.get("createdAt"),
            release_date=release_date,
            raw_data=raw_data,
        )
        db.add(cached_request)
        cached_count += 1

    # Commit to release database locks (important for SQLite concurrency)
    await db.commit()
    return cached_count


async def prefill_user_nicknames(
    db: AsyncSession,
    user_id: int,
    jellyfin_users: list[dict[str, Any]],
    jellyseerr_users: list[dict[str, Any]],
) -> int:
    """
    Prefill UserNickname records for Jellyfin users during sync.

    - Creates a nickname record for each Jellyfin user if it doesn't exist
    - Uses Jellyfin username as jellyseerr_username (assumption: same across systems)
    - Leaves display_name empty for user to fill in
    - Sets has_jellyseerr_account=True for users found in Jellyseerr

    Commits immediately after to release database locks.

    Args:
        db: Database session
        user_id: User ID
        jellyfin_users: List of Jellyfin user dicts with Name
        jellyseerr_users: List of Jellyseerr user dicts with displayName

    Returns:
        Number of new nickname records created
    """
    # Build set of Jellyseerr usernames for quick lookup
    jellyseerr_usernames = {
        user.get("displayName", "").lower() for user in jellyseerr_users if user.get("displayName")
    }

    created_count = 0
    for jf_user in jellyfin_users:
        username = jf_user.get("Name", "")
        if not username:
            continue

        # Check if nickname already exists for this user
        result = await db.execute(
            select(UserNickname).where(
                UserNickname.user_id == user_id,
                UserNickname.jellyseerr_username == username,
            )
        )
        existing = result.scalar_one_or_none()

        if existing:
            # Update has_jellyseerr_account if needed, but preserve display_name
            has_account = username.lower() in jellyseerr_usernames
            if existing.has_jellyseerr_account != has_account:
                existing.has_jellyseerr_account = has_account
            continue

        # Create new nickname record
        has_account = username.lower() in jellyseerr_usernames
        nickname = UserNickname(
            user_id=user_id,
            jellyseerr_username=username,
            display_name="",  # Empty for user to fill in
            has_jellyseerr_account=has_account,
        )
        db.add(nickname)
        created_count += 1

    # Commit to release database locks
    await db.commit()
    logger.info(f"Prefilled {created_count} new nickname records for user {user_id}")
    return created_count


async def update_sync_status(
    db: AsyncSession,
    user_id: int,
    status: str,
    error: str | None = None,
    media_count: int | None = None,
    requests_count: int | None = None,
    started: bool = False,
    current_step: str | None = None,
    total_steps: int | None = None,
    current_step_progress: int | None = None,
    current_step_total: int | None = None,
    current_user_name: str | None = None,
) -> None:
    """Update sync status for a user.

    Commits immediately to release database locks and make status visible to other connections.
    """
    result = await db.execute(select(SyncStatus).where(SyncStatus.user_id == user_id))
    sync_status = result.scalar_one_or_none()

    now = datetime.now(UTC)

    if sync_status:
        if started:
            sync_status.last_sync_started = now
            # Reset progress fields when starting
            sync_status.current_step = current_step
            sync_status.total_steps = total_steps
            sync_status.current_step_progress = None
            sync_status.current_step_total = None
            sync_status.current_user_name = None
        else:
            sync_status.last_sync_completed = now
            sync_status.last_sync_status = status
            sync_status.last_sync_error = error
            sync_status.media_items_count = media_count
            sync_status.requests_count = requests_count
            # Clear progress fields when complete
            sync_status.current_step = None
            sync_status.total_steps = None
            sync_status.current_step_progress = None
            sync_status.current_step_total = None
            sync_status.current_user_name = None
    else:
        sync_status = SyncStatus(
            user_id=user_id,
            last_sync_started=now if started else None,
            last_sync_completed=None if started else now,
            last_sync_status=None if started else status,
            last_sync_error=error,
            media_items_count=media_count,
            requests_count=requests_count,
            current_step=current_step if started else None,
            total_steps=total_steps if started else None,
            current_step_progress=None,
            current_step_total=None,
            current_user_name=None,
        )
        db.add(sync_status)

    # Commit to release database locks
    await db.commit()


async def update_sync_progress(
    db: AsyncSession,
    user_id: int,
    current_step: str | None = None,
    current_step_progress: int | None = None,
    current_step_total: int | None = None,
    current_user_name: str | None = None,
) -> None:
    """Update sync progress for a user (without changing overall status).

    Commits immediately to release database locks and make progress visible to other connections.
    """
    result = await db.execute(select(SyncStatus).where(SyncStatus.user_id == user_id))
    sync_status = result.scalar_one_or_none()

    if sync_status:
        if current_step is not None:
            sync_status.current_step = current_step
        if current_step_progress is not None:
            sync_status.current_step_progress = current_step_progress
        if current_step_total is not None:
            sync_status.current_step_total = current_step_total
        if current_user_name is not None:
            sync_status.current_user_name = current_user_name
        # Commit to release database locks
        await db.commit()


async def get_sync_status(db: AsyncSession, user_id: int) -> SyncStatus | None:
    """Get sync status for a user."""
    result = await db.execute(select(SyncStatus).where(SyncStatus.user_id == user_id))
    return result.scalar_one_or_none()


async def run_user_sync(db: AsyncSession, user_id: int, scheduled: bool = False) -> dict[str, Any]:
    """
    Run a full sync for a user.

    `scheduled` is True when the nightly schedule started it: a scheduled sync
    of the Hub user pings the Hub's `mediajanitor-sync` Task at the end.
    Every exit after the sync proper ends with report_sync_end, its last step:
    a sync that returns has reported to the Hub, one that raises hasn't, and
    app.tasks reports that one.

    Fetches data from Jellyfin and Jellyseerr (if configured),
    and caches it in the database.

    Updates progress in sync_status table for frontend polling.
    Sends Slack notifications on sync failures.
    """
    # Get user settings
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    settings = result.scalar_one_or_none()

    if not settings or not settings.jellyfin_server_url or not settings.jellyfin_api_key_encrypted:
        return {
            "status": "failed",
            "error": "Jellyfin not configured",
            "media_items_synced": 0,
            "requests_synced": 0,
        }

    # Get user email for notifications
    user_result = await db.execute(select(User).where(User.id == user_id))
    user = user_result.scalar_one_or_none()
    user_email = user.email if user else f"user_{user_id}"

    # Determine total steps:
    # 1. refreshing_libraries (always)
    # 2. syncing_media (always)
    # 3. syncing_requests (if Jellyseerr configured)
    has_jellyseerr = settings.jellyseerr_server_url and settings.jellyseerr_api_key_encrypted
    total_steps = 3 if has_jellyseerr else 2

    # Mark sync as started with initial progress (refreshing_libraries step)
    await update_sync_status(
        db,
        user_id,
        "in_progress",
        started=True,
        current_step="refreshing_libraries",
        total_steps=total_steps,
    )

    media_count = 0
    requests_count = 0
    error_message = None
    failure: SyncFailure | None = None

    # Step 1: Refresh libraries BEFORE fetching data
    # This ensures newly downloaded content is indexed before we fetch it
    jellyfin_api_key = decrypt_value(settings.jellyfin_api_key_encrypted)

    # Trigger Jellyfin library refresh and wait for completion
    await update_sync_progress(
        db,
        user_id,
        current_step="refreshing_libraries",
    )

    jellyfin_refresh_success = await trigger_jellyfin_library_refresh(
        settings.jellyfin_server_url, jellyfin_api_key
    )
    if jellyfin_refresh_success:
        # Wait for scan to complete (non-blocking on timeout)
        await wait_for_jellyfin_scan_completion(settings.jellyfin_server_url, jellyfin_api_key)
    else:
        logger.warning(f"Jellyfin library refresh failed for user {user_id}, continuing with sync")

    # Trigger Jellyseerr library sync if configured
    if has_jellyseerr and settings.jellyseerr_server_url and settings.jellyseerr_api_key_encrypted:
        jellyseerr_api_key = decrypt_value(settings.jellyseerr_api_key_encrypted)
        jellyseerr_sync_success = await trigger_jellyseerr_library_sync(
            settings.jellyseerr_server_url, jellyseerr_api_key
        )
        if jellyseerr_sync_success:
            # Wait for sync to complete (non-blocking on timeout)
            await wait_for_jellyseerr_sync_completion(
                settings.jellyseerr_server_url, jellyseerr_api_key
            )
        else:
            logger.warning(
                f"Jellyseerr library sync failed for user {user_id}, continuing with sync"
            )

    try:
        # Step 2: Fetch and cache Jellyfin data with progress updates
        await update_sync_progress(
            db,
            user_id,
            current_step="syncing_media",
        )
        items = await fetch_jellyfin_media_with_progress(
            settings.jellyfin_server_url, jellyfin_api_key, db, user_id
        )
        media_count = await cache_media_items(db, user_id, items)
        logger.info(f"Cached {media_count} media items for user {user_id}")

        # Calculate season sizes for series (background task after main sync)
        await update_sync_progress(
            db,
            user_id,
            current_step="calculating_sizes",
            current_step_progress=None,
            current_step_total=None,
            current_user_name=None,
        )
        await calculate_season_sizes(db, user_id, settings.jellyfin_server_url, jellyfin_api_key)

        # Prefill user nicknames from Jellyfin users
        jellyfin_users = await fetch_jellyfin_users(settings.jellyfin_server_url, jellyfin_api_key)

        # Fetch Jellyseerr users if configured (to mark has_jellyseerr_account)
        jellyseerr_users: list[dict[str, Any]] = []
        if settings.jellyseerr_server_url and settings.jellyseerr_api_key_encrypted:
            jellyseerr_api_key = decrypt_value(settings.jellyseerr_api_key_encrypted)
            jellyseerr_users = await fetch_jellyseerr_users(
                settings.jellyseerr_server_url, jellyseerr_api_key
            )

        await prefill_user_nicknames(db, user_id, jellyfin_users, jellyseerr_users)

    except Exception as e:
        error_message = f"Jellyfin sync failed: {str(e)}"
        logger.error(error_message)
        await update_sync_status(
            db, user_id, "failed", error=error_message, media_count=0, requests_count=0
        )
        # Send sync failure notification (fire-and-forget)
        try:
            await send_sync_failure_notification(
                user_email=user_email,
                service="Jellyfin",
                error_message=str(e),
            )
        except Exception:
            pass  # Don't let notification failure affect sync error handling
        await report_sync_end(db, user_id, user_email, SyncFailure("Jellyfin", str(e)), scheduled)
        return {
            "status": "failed",
            "error": error_message,
            "media_items_synced": 0,
            "requests_synced": 0,
        }

    try:
        # Fetch and cache Jellyseerr data (if configured)
        if settings.jellyseerr_server_url and settings.jellyseerr_api_key_encrypted:
            # Update progress to syncing requests
            await update_sync_progress(
                db,
                user_id,
                current_step="syncing_requests",
                current_step_progress=None,
                current_step_total=None,
                current_user_name=None,
            )

            jellyseerr_api_key = decrypt_value(settings.jellyseerr_api_key_encrypted)
            requests_data = await fetch_jellyseerr_requests(
                settings.jellyseerr_server_url, jellyseerr_api_key
            )

            # Fetch Sonarr history if Sonarr is configured (US-63.1)
            # This provides episode-level download dates for "Recently Available"
            sonarr_history: dict[int, list[dict[str, Any]]] | None = None
            sonarr_complete_seasons: dict[int, list[int]] | None = None
            sonarr_upgrades: dict[int, list[SonarrUpgrade]] | None = None
            if settings.sonarr_server_url and settings.sonarr_api_key_encrypted:
                try:
                    sonarr_api_key = get_decrypted_sonarr_api_key(settings)
                    if sonarr_api_key:
                        # Use recently_available_days setting, default to 7
                        days_back = settings.recently_available_days or 7
                        raw_history = await get_sonarr_history_since(
                            settings.sonarr_server_url, sonarr_api_key, days_back
                        )
                        # Cast TypedDict to dict for compatibility with raw_data storage
                        if raw_history:
                            sonarr_history = cast(dict[int, list[dict[str, Any]]], raw_history)
                            logger.info(
                                f"Fetched Sonarr history for {len(sonarr_history)} series "
                                f"(last {days_back} days) for user {user_id}"
                            )
                        # Seasons fully on disk, to catch requests Seerr never completes
                        sonarr_complete_seasons = await get_sonarr_complete_seasons(
                            settings.sonarr_server_url, sonarr_api_key
                        )
                        # What tells a new episode from an upgrade in the Media news report
                        sonarr_upgrades = await get_sonarr_upgrades_since(
                            settings.sonarr_server_url, sonarr_api_key, days_back
                        )
                except Exception as e:
                    # Sonarr history failure is not critical - continue without it
                    logger.warning(f"Failed to fetch Sonarr history for user {user_id}: {e}")

            requests_count = await cache_jellyseerr_requests(
                db,
                user_id,
                requests_data,
                sonarr_history=sonarr_history,
                sonarr_complete_seasons=sonarr_complete_seasons,
                sonarr_upgrades=sonarr_upgrades,
            )
            logger.info(f"Cached {requests_count} Jellyseerr requests for user {user_id}")

    except Exception as e:
        # Jellyseerr sync failure is not critical - we still have Jellyfin data
        error_message = f"Jellyseerr sync failed: {str(e)}"
        failure = SyncFailure("Jellyseerr", str(e))
        logger.warning(error_message)
        # Send sync failure notification (fire-and-forget)
        try:
            await send_sync_failure_notification(
                user_email=user_email,
                service="Jellyseerr",
                error_message=str(e),
            )
        except Exception:
            pass  # Don't let notification failure affect sync error handling

    # Fetch Ultra.cc stats (if configured) - non-blocking
    try:
        if settings.ultra_api_url and settings.ultra_api_key_encrypted:
            ultra_api_key = get_decrypted_ultra_api_key(settings)
            if ultra_api_key:
                ultra_stats = await fetch_ultra_stats(settings.ultra_api_url, ultra_api_key)
                if ultra_stats:
                    # Store stats in UserSettings
                    settings.ultra_free_storage_gb = ultra_stats["free_storage_gb"]
                    settings.ultra_traffic_available_percent = ultra_stats[
                        "traffic_available_percentage"
                    ]
                    settings.ultra_last_synced_at = datetime.now(UTC)
                    await db.commit()
                    logger.info(
                        f"Updated Ultra stats for user {user_id}: "
                        f"storage={ultra_stats['free_storage_gb']:.1f}GB, "
                        f"traffic={ultra_stats['traffic_available_percentage']:.1f}%"
                    )
                else:
                    logger.warning(f"Failed to fetch Ultra stats for user {user_id}")
    except Exception as e:
        # Ultra sync failure is not critical - we still have Jellyfin/Jellyseerr data
        logger.warning(f"Ultra.cc sync failed for user {user_id}: {str(e)}")
        # Don't update error_message - Ultra failure shouldn't affect overall sync status

    # Update sync status
    final_status = "success" if not error_message else "partial"
    await update_sync_status(
        db,
        user_id,
        final_status,
        error=error_message,
        media_count=media_count,
        requests_count=requests_count,
    )

    await report_sync_end(db, user_id, user_email, failure, scheduled)

    return {
        "status": final_status,
        "media_items_synced": media_count,
        "requests_synced": requests_count,
        "error": error_message,
    }
