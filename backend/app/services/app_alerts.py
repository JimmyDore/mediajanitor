"""App alerts: what Media Janitor reports to the Hub after a sync or an action.

One App alert per non-empty issue category (old, large, language, requests),
plus `sync-failed` when the sync failed or was partial. The categories come
from the same per-user computation as the dashboard summary and issue lists.

The Hub replaces all of an app's App alerts with each list it gets, so one list
holds them all: the reporting account's, plus `sync-failed-user-<id>` per other
account whose last sync failed or was partial. Another account's sync sends that
same list when its failure starts, goes on or ends.
"""

import logging
import re
from dataclasses import dataclass
from typing import TypedDict, cast

from fastapi import BackgroundTasks
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.database import SyncStatus, User, UserSettings
from app.services.content_queries import (
    get_content_issues,
    get_content_summary,
    get_unavailable_requests,
)
from app.services.hub import send_app_alerts, send_media_arrivals, send_ping
from app.services.media_news import build_report

logger = logging.getLogger(__name__)

APP_SLUG = "mediajanitor"
APP_NAME = "Media Janitor"
NIGHTLY_SYNC_TASK = "mediajanitor-sync"
TITLES_SHOWN = 3
ALERT_TITLE_MAX = 80
CONTEXT_MAX = 300
ERROR_MAX = 200
ALERTS_MAX = 20
FAILING_STATUSES = ("failed", "partial")


@dataclass(frozen=True)
class SyncFailure:
    """The service that made a sync fail or end partial, and its error."""

    service: str
    error: str


class AppAlert(TypedDict):
    """One App alert, as the Hub's PUT /api/app-alerts/{app} takes it."""

    key: str
    title: str
    context: str
    url: str


class Snapshot(TypedDict):
    """Every App alert Media Janitor has open now: the body of PUT /api/app-alerts/{app}."""

    name: str
    url: str
    push: bool
    alerts: list[AppAlert]


def _hub_settings() -> Settings | None:
    """The settings when the Hub URL and the reporting email are set. Each caller
    still checks its own token."""
    settings = get_settings()
    if not (settings.hub_base_url and settings.hub_alert_user_email):
        return None
    return settings


def _reporting_email(settings: Settings) -> str:
    return settings.hub_alert_user_email.strip().lower()


def _is_reporting_account(settings: Settings, user_email: str) -> bool:
    return user_email.strip().lower() == _reporting_email(settings)


def _hub_settings_for(user_email: str) -> Settings | None:
    """The settings when they are set and `user_email` is the reporting account (any case)."""
    settings = _hub_settings()
    if settings is None or not _is_reporting_account(settings, user_email):
        return None
    return settings


def _titles_context(titles: list[str], total: int, size: str | None = None) -> str:
    shown = titles[:TITLES_SHOWN]
    parts = list(shown)
    if total > len(shown):
        parts.append(f"+{total - len(shown)}")
    text = ", ".join(parts)
    if size:
        text = f"{size} · {text}" if text else size
    return text[:CONTEXT_MAX]


async def build_snapshot(
    db: AsyncSession,
    user_id: int,
    frontend_url: str,
    failure: SyncFailure | None = None,
    *,
    push: bool | None = None,
) -> Snapshot:
    """Build the App alerts snapshot of the reporting account from the cached data:
    its own alerts first, then the other accounts' failures, up to what the Hub takes.

    Unless `push` says otherwise, it pushes only when the account has alerts of its own:
    another account's failure pushes once, when it starts, from that account's sync.
    """
    home = f"{frontend_url.rstrip('/')}/"
    summary = await get_content_summary(db, user_id)
    issues = await get_content_issues(db, user_id)

    alerts: list[AppAlert] = []

    for key, label, category in (
        ("old", "Old content", summary.old_content),
        ("large", "Large content", summary.large_movies),
        ("language", "Language issues", summary.language_issues),
    ):
        if category.count == 0:
            continue
        titles = [item.name for item in issues.items if key in item.issues]
        alerts.append(
            AppAlert(
                key=key,
                title=f"{label} · {category.count}",
                context=_titles_context(titles, category.count, size=category.total_size_formatted),
                url=f"{home}issues?filter={key}",
            )
        )

    if summary.unavailable_requests.count:
        requests = await get_unavailable_requests(db, user_id)
        count = summary.unavailable_requests.count
        alerts.append(
            AppAlert(
                key="requests",
                title=f"Unavailable requests · {count}",
                context=_titles_context([r.title for r in requests], count),
                url=f"{home}issues?filter=requests",
            )
        )

    if failure:
        alerts.append(
            AppAlert(
                key="sync-failed",
                title="Media Janitor sync failed",
                context=_failure_context(failure),
                url=home,
            )
        )

    others = await _other_accounts_alerts(db, user_id, home)
    return Snapshot(
        name=APP_NAME,
        url=home,
        push=bool(alerts) if push is None else push,
        alerts=[*alerts, *others][:ALERTS_MAX],
    )


def _failure_context(failure: SyncFailure) -> str:
    return f"{failure.service}: {failure.error[:ERROR_MAX]}"[:CONTEXT_MAX]


async def _other_accounts_alerts(
    db: AsyncSession, reporting_user_id: int, home: str
) -> list[AppAlert]:
    """One App alert per other account whose last sync failed or ended partial. An account
    without Jellyfin configured never syncs again, so nothing would ever clear its alert."""
    result = await db.execute(
        select(User.id, User.email, SyncStatus.last_sync_status, SyncStatus.last_sync_error)
        .join(SyncStatus, SyncStatus.user_id == User.id)
        .join(UserSettings, UserSettings.user_id == User.id)
        .where(
            User.id != reporting_user_id,
            SyncStatus.last_sync_status.in_(FAILING_STATUSES),
            UserSettings.jellyfin_server_url != "",
            UserSettings.jellyfin_api_key_encrypted != "",
        )
        .order_by(User.id)
    )
    alerts: list[AppAlert] = []
    for user_id, email, status, error in result.all():
        alerts.append(
            AppAlert(
                key=f"sync-failed-user-{user_id}",
                title=f"Sync failed · {email}"[:ALERT_TITLE_MAX],
                # the query keeps FAILING_STATUSES only: a status is always there
                context=_failure_context(_stored_failure(cast(str, status), error)),
                url=home,
            )
        )
    return alerts


async def report_sync_end(
    db: AsyncSession,
    user_id: int,
    user_email: str,
    failure: SyncFailure | None = None,
    *,
    scheduled: bool = False,
    was_failing: bool = False,
) -> None:
    """Report the end of a user's sync to the Hub: the App alerts snapshot, the Media
    news report, then, for a scheduled sync, the ping of the Hub's `mediajanitor-sync` Task.

    Called once per sync that reached the sync proper. The snapshot goes for the
    account matching HUB_ALERT_USER_EMAIL, or for another account whose sync failed
    or was failing (`was_failing`, read with last_sync_failed before the sync
    overwrote its status), and only when its token is set. The ping is for the
    reporting account only and goes whatever the outcome: a failure is reported by
    the App alert, never by the ping. Never raises: the sync must not depend on the
    Hub. The Media news report is for the reporting account only.
    """
    await _send_snapshot(db, user_id, user_email, failure, was_failing)
    await _send_media_report(db, user_id, user_email)
    if scheduled:
        await _ping_nightly_sync(user_email)


async def _send_snapshot(
    db: AsyncSession,
    user_id: int,
    user_email: str,
    failure: SyncFailure | None,
    was_failing: bool,
) -> None:
    try:
        settings = _hub_settings()
        if settings is None or not settings.hub_app_alert_token:
            return
        snapshot: Snapshot | None
        if _is_reporting_account(settings, user_email):
            snapshot = await build_snapshot(db, user_id, settings.frontend_url, failure)
        else:
            snapshot = await _snapshot_for_other_account(db, settings, failure, was_failing)
        if snapshot is None:
            return
        await send_app_alerts(
            settings.hub_base_url, APP_SLUG, settings.hub_app_alert_token, snapshot
        )
    except Exception as e:
        logger.warning(f"Failed to report sync of user {user_id} to the Hub: {e!r}")


async def _send_media_report(db: AsyncSession, user_id: int, user_email: str) -> None:
    """The reporting account's library only: nobody else's reaches the Hub."""
    try:
        settings = _hub_settings_for(user_email)
        if settings is None or not settings.hub_app_alert_token:
            return
        report = await build_report(db, user_id)
        await send_media_arrivals(
            settings.hub_base_url, APP_SLUG, settings.hub_app_alert_token, report
        )
    except Exception as e:
        logger.warning(f"Failed to send the Media news report of user {user_id}: {e!r}")


async def _snapshot_for_other_account(
    db: AsyncSession, settings: Settings, failure: SyncFailure | None, was_failing: bool
) -> Snapshot | None:
    """The reporting account's list after another account's sync: None when that account
    neither fails nor was failing, or when there is no reporting account. It pushes only
    when the failure starts."""
    if failure is None and not was_failing:
        return None
    reporting_user_id = await _reporting_user_id(db, settings)
    if reporting_user_id is None:
        return None
    own_failure = await _last_sync_failure(db, reporting_user_id)
    return await build_snapshot(
        db,
        reporting_user_id,
        settings.frontend_url,
        own_failure,
        push=failure is not None and not was_failing,
    )


async def _reporting_user_id(db: AsyncSession, settings: Settings) -> int | None:
    result = await db.execute(
        select(User.id)
        .where(func.lower(User.email) == _reporting_email(settings))
        .order_by(User.id)
    )
    return result.scalars().first()


async def _ping_nightly_sync(user_email: str) -> None:
    try:
        settings = _hub_settings_for(user_email)
        if settings is None or not settings.hub_ping_token:
            return
        await send_ping(settings.hub_base_url, NIGHTLY_SYNC_TASK, settings.hub_ping_token)
    except Exception as e:
        logger.warning(f"Failed to ping the Hub's {NIGHTLY_SYNC_TASK} Task: {e!r}")


_STORED_FAILURE = re.compile(r"^(?P<service>\w+) sync failed: (?P<error>.*)$", re.DOTALL)


def _stored_failure(status: str, error: str | None) -> SyncFailure:
    """A failure read back from a stored sync status, one of FAILING_STATUSES, and error."""
    text = error or status
    match = _STORED_FAILURE.match(text)
    if match:
        return SyncFailure(match["service"], match["error"])
    return SyncFailure("Sync", text)


async def _last_sync_failure(db: AsyncSession, user_id: int) -> SyncFailure | None:
    """The failure of the user's last sync, when it failed or ended partial. A running
    sync leaves the stored status as it was, so this holds until that sync ends."""
    result = await db.execute(
        select(SyncStatus.last_sync_status, SyncStatus.last_sync_error).where(
            SyncStatus.user_id == user_id
        )
    )
    row = result.one_or_none()
    if row is None or row.last_sync_status not in FAILING_STATUSES:
        return None
    return _stored_failure(row.last_sync_status, row.last_sync_error)


async def last_sync_failed(db: AsyncSession, user_id: int) -> bool:
    """Whether the user's last sync failed or ended partial. Read before a sync
    overwrites the stored status, it tells whether that account was failing."""
    return await _last_sync_failure(db, user_id) is not None


async def refresh_app_alerts(
    background_tasks: BackgroundTasks, db: AsyncSession, user_id: int, user_email: str
) -> None:
    """Send the App alerts snapshot again after an action that can change a category
    (a whitelist, a deletion, a threshold), without waiting for the next sync.

    The snapshot is built now, from the request's session so it sees the action,
    and sent after the response with `push: false`. It keeps `sync-failed` when the
    last sync failed or ended partial, and the other accounts' failures. Only for the
    account matching
    HUB_ALERT_USER_EMAIL with the App alert token set. Never raises.
    """
    try:
        settings = _hub_settings_for(user_email)
        if settings is None or not settings.hub_app_alert_token:
            return
        failure = await _last_sync_failure(db, user_id)
        snapshot = await build_snapshot(db, user_id, settings.frontend_url, failure, push=False)
        background_tasks.add_task(
            send_app_alerts,
            settings.hub_base_url,
            APP_SLUG,
            settings.hub_app_alert_token,
            snapshot,
        )
    except Exception as e:
        logger.warning(f"Failed to refresh the App alerts of user {user_id}: {e!r}")
