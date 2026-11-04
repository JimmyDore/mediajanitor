"""Media news: what is available on Jellyfin, reported to the Hub after a sync.

Media Janitor reports facts and the Hub decides what is news. The Hub rejects a whole
report (422) over one bad row, so a row that can't obey its rules stays out rather than
risking the others: every key present, `null` only where allowed, seasons from 1. Every
date carries an offset.
"""

import unicodedata
from collections import Counter
from datetime import UTC, datetime
from typing import Any, TypedDict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import CachedJellyseerrRequest
from app.services.content_analysis import parse_jellyfin_datetime

MEDIA_STATUS_AVAILABLE = 5  # media.status, not the request's status
MEDIA_TITLE_MAX = 500
GENRE_MAX = 100


class MovieRow(TypedDict):
    tmdb_id: int
    title: str
    year: int | None
    genre: str | None
    available_at: str | None


class EpisodeRow(TypedDict):
    tmdb_id: int
    title: str
    genre: str | None
    season: int
    episode: int
    added_at: str


class MediaReport(TypedDict):
    """The body of PUT /api/media-arrivals/{app}."""

    movies: list[MovieRow]
    episodes: list[EpisodeRow]
    season_totals: dict[str, dict[str, int]]


def _is_visible(text: str) -> bool:
    return any(not c.isspace() and unicodedata.category(c) != "Cf" for c in text)


def _title(request: CachedJellyseerrRequest) -> str | None:
    """The French title, else the title. None when the sync only has the placeholder it
    falls back on (`TMDB-<id>`), which must never reach a message."""
    for title in (request.title_fr, request.title):
        if title and title != f"TMDB-{request.tmdb_id}" and _is_visible(title):
            return title[:MEDIA_TITLE_MAX]
    return None


def _first_genre(media: dict[str, Any]) -> str | None:
    genres = media.get("genres") or []
    name = genres[0].get("name") if genres else None
    return name[:GENRE_MAX] if name else None


def _year(release_date: str | None) -> int | None:
    try:
        year = int((release_date or "")[:4])
    except ValueError:
        return None
    return year if year >= 1 else None


def _parse_date(text: str | None) -> datetime | None:
    at = parse_jellyfin_datetime(text)
    if at is None:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _media(request: CachedJellyseerrRequest) -> dict[str, Any]:
    media: dict[str, Any] = (request.raw_data or {}).get("media") or {}
    return media


def _movies(requests: list[CachedJellyseerrRequest]) -> list[MovieRow]:
    rows: dict[int, MovieRow] = {}
    for request in requests:
        media = _media(request)
        tmdb_id = request.tmdb_id
        if request.media_type != "movie" or media.get("status") != MEDIA_STATUS_AVAILABLE:
            continue
        title = _title(request)
        if not tmdb_id or tmdb_id < 1 or tmdb_id in rows or title is None:
            continue
        available_at = _parse_date(media.get("mediaAddedAt"))
        rows[tmdb_id] = MovieRow(
            tmdb_id=tmdb_id,
            title=title,
            year=_year(request.release_date),
            genre=_first_genre(media),
            available_at=available_at.isoformat() if available_at else None,
        )
    return list(rows.values())


def _shows(requests: list[CachedJellyseerrRequest]) -> dict[int, list[CachedJellyseerrRequest]]:
    """Each show's requests, by TMDB id: every one of them holds the same Sonarr window."""
    shows: dict[int, list[CachedJellyseerrRequest]] = {}
    for request in requests:
        if request.media_type == "tv" and request.tmdb_id and request.tmdb_id >= 1:
            shows.setdefault(request.tmdb_id, []).append(request)
    return shows


def _new_episodes(raw_data: dict[str, Any]) -> dict[tuple[int, int], datetime]:
    """(season, episode) -> first import, of the episodes with more imports than Upgrade
    deletions: as many of both means it already had a file before the window. Nothing when
    the deletions aren't known, as an upgrade would then pass for a new episode."""
    upgrades = raw_data.get("sonarr_upgrades")
    if upgrades is None:
        return {}
    deleted = Counter((u["season"], u["episode"]) for u in upgrades)
    imports: Counter[tuple[int, int]] = Counter()
    first_import: dict[tuple[int, int], datetime] = {}
    for entry in raw_data.get("sonarr_history") or []:
        key = (entry["season"], entry["episode"])
        at = _parse_date(entry["added_at"])
        if key[0] < 1 or key[1] < 0:
            continue
        imports[key] += 1
        if at is not None and (key not in first_import or at < first_import[key]):
            first_import[key] = at
    return {key: at for key, at in first_import.items() if imports[key] > deleted[key]}


def _episodes(shows: dict[int, list[CachedJellyseerrRequest]]) -> list[EpisodeRow]:
    rows: list[EpisodeRow] = []
    for tmdb_id, requests in shows.items():
        title = next(filter(None, map(_title, requests)), None)
        if title is None:
            continue
        genre = next(filter(None, (_first_genre(_media(r)) for r in requests)), None)
        new = _new_episodes(requests[0].raw_data or {})
        rows += [
            EpisodeRow(
                tmdb_id=tmdb_id,
                title=title,
                genre=genre,
                season=season,
                episode=episode,
                added_at=at.isoformat(),
            )
            for (season, episode), at in new.items()
        ]
    return rows


def _season_totals(
    shows: dict[int, list[CachedJellyseerrRequest]],
) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    for tmdb_id, requests in shows.items():
        counts = _media(requests[0]).get("season_episode_counts") or {}
        seasons = {season: n for season, n in counts.items() if int(season) >= 1}
        if seasons:
            totals[str(tmdb_id)] = seasons
    return totals


async def build_report(db: AsyncSession, user_id: int) -> MediaReport:
    """The report of a user's library, from the requests the last sync cached."""
    result = await db.execute(
        select(CachedJellyseerrRequest)
        .where(CachedJellyseerrRequest.user_id == user_id)
        .order_by(CachedJellyseerrRequest.id)
    )
    requests = list(result.scalars().all())
    shows = _shows(requests)
    return MediaReport(
        movies=_movies(requests), episodes=_episodes(shows), season_totals=_season_totals(shows)
    )
