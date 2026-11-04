"""Tests for the Media news report: what a sync of the Hub account sends to
PUT /api/media-arrivals/mediajanitor (the Hub's spec: .scratch/media-news/spec.md)."""

import json
import time
from typing import Annotated, Any

import httpx
import pytest
import respx
from httpx import Response
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    ValidationError,
)

from app.config import get_settings
from app.database import User, UserSettings
from app.services.app_alerts import report_sync_end
from app.services.encryption import encrypt_value
from app.services.sync import cache_jellyseerr_requests, run_user_sync
from tests.conftest import (
    HUB,
    HUB_ALERTS_URL,
    HUB_APP_ALERT_TOKEN,
    HUB_USER_EMAIL,
    TestingAsyncSessionLocal,
)
from tests.test_sync_mocked_integration import (
    CLEAN_LIBRARY,
    HUB_JELLYFIN,
    HUB_JELLYSEERR,
    mock_hub_jellyfin,
)

HUB_ARRIVALS_URL = f"{HUB}/api/media-arrivals/mediajanitor"
SONARR = "http://sonarr.local"


def movie(
    request_id: int,
    tmdb_id: int,
    title: str = "New York Melody",
    title_fr: str | None = None,
    media_status: int = 5,
    release_date: str | None = "2014-06-27",
    genres: list[dict[str, Any]] | None = None,
    added_at: str | None = "2026-10-30T08:00:00.000Z",
) -> dict[str, Any]:
    return {
        "id": request_id,
        "status": 2,  # the request's own status: never what says a title is available
        "createdAt": "2020-01-01T10:00:00.000Z",
        "modifiedAt": "2020-01-02T10:00:00.000Z",
        "requestedBy": {"displayName": "Someone"},
        "media": {
            "id": request_id,
            "tmdbId": tmdb_id,
            "mediaType": "movie",
            "status": media_status,
            "title": title,
            "title_fr": title_fr,
            "releaseDate": release_date,
            "genres": genres if genres is not None else [{"id": 35, "name": "Comédie"}],
            "mediaAddedAt": added_at,
        },
    }


async def report_for(
    requests: list[dict[str, Any]], email: str = HUB_USER_EMAIL, **cache_args: Any
) -> None:
    async with TestingAsyncSessionLocal() as session:
        user = User(email=email, hashed_password="fakehash")
        session.add(user)
        await session.commit()
        await cache_jellyseerr_requests(session, user.id, requests, **cache_args)
        await report_sync_end(session, user.id, email)


def mock_hub(response: Response | None = None) -> respx.Route:
    respx.put(HUB_ALERTS_URL).mock(return_value=Response(200))
    return respx.put(HUB_ARRIVALS_URL).mock(return_value=response or Response(200, text="OK"))


def sent(route: respx.Route) -> dict[str, Any]:
    assert route.call_count == 1, f"expected one report, got {route.call_count}"
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {HUB_APP_ALERT_TOKEN}"
    body: dict[str, Any] = json.loads(request.content)
    return body


@pytest.mark.usefixtures("hub_configured")
class TestMovies:
    @respx.mock
    async def test_an_available_movie_is_reported_with_its_french_title(self) -> None:
        route = mock_hub()

        await report_for([movie(1, 500, title="Begin Again", title_fr="New York Melody")])

        assert sent(route) == {
            "movies": [
                {
                    "tmdb_id": 500,
                    "title": "New York Melody",
                    "year": 2014,
                    "genre": "Comédie",
                    "available_at": "2026-10-30T08:00:00+00:00",
                }
            ],
            "episodes": [],
            "season_totals": {},
        }

    @respx.mock
    async def test_two_requests_of_a_movie_make_one_row(self) -> None:
        route = mock_hub()

        await report_for([movie(1, 500), movie(2, 500), movie(3, 501, title="Heat")])

        assert [m["tmdb_id"] for m in sent(route)["movies"]] == [500, 501]

    @respx.mock
    async def test_the_media_status_says_available_not_the_requests(self) -> None:
        route = mock_hub()
        pending = movie(1, 500, media_status=3)
        pending["status"] = 5

        await report_for([pending, movie(2, 501, media_status=4)])

        assert sent(route)["movies"] == []

    @respx.mock
    async def test_an_old_movie_is_reported_too(self) -> None:
        route = mock_hub()

        await report_for([movie(1, 500, added_at="2019-01-01T00:00:00.000Z")])

        assert sent(route)["movies"][0]["available_at"] == "2019-01-01T00:00:00+00:00"

    @respx.mock
    async def test_what_is_unknown_is_null(self) -> None:
        route = mock_hub()

        await report_for([movie(1, 500, release_date=None, genres=[], added_at=None)])

        row = sent(route)["movies"][0]
        assert (row["year"], row["genre"], row["available_at"]) == (None, None, None)

    @respx.mock
    async def test_a_nonsense_year_or_date_is_null_not_a_rejected_report(self) -> None:
        route = mock_hub()

        await report_for(
            [
                movie(1, 500, release_date="0000-00-00", added_at="soon"),
                movie(2, 501, release_date="unknown"),
            ]
        )

        first, second = sent(route)["movies"]
        assert (first["year"], first["available_at"]) == (None, None)
        assert second["year"] is None

    @respx.mock
    async def test_a_date_without_an_offset_says_utc(self) -> None:
        route = mock_hub()

        await report_for([movie(1, 500, added_at="2026-10-30T08:00:00")])

        assert sent(route)["movies"][0]["available_at"] == "2026-10-30T08:00:00+00:00"

    @respx.mock
    async def test_a_movie_without_a_real_title_waits_for_the_next_report(self) -> None:
        """Its details failed at this sync: no `TMDB-500` for the group, and an invisible
        title would make the Hub reject the whole report."""
        route = mock_hub()
        no_details = movie(1, 500)
        del no_details["media"]["title"]

        await report_for([no_details, movie(2, 501, title="​  "), movie(3, 502)])

        assert [m["tmdb_id"] for m in sent(route)["movies"]] == [502]


def show(
    request_id: int,
    tmdb_id: int,
    name: str = "Friends",
    name_fr: str | None = None,
    media_status: int = 4,
    genres: list[dict[str, Any]] | None = None,
    season_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    return {
        "id": request_id,
        "status": 2,
        "createdAt": "2020-01-01T10:00:00.000Z",
        "requestedBy": {"displayName": "Someone"},
        "media": {
            "id": request_id,
            "tmdbId": tmdb_id,
            "mediaType": "tv",
            "status": media_status,
            "name": name,
            "name_fr": name_fr,
            "genres": genres if genres is not None else [{"id": 35, "name": "Comédie"}],
            "season_episode_counts": season_counts or {},
        },
    }


def imported(season: int, episode: int, at: str = "2026-11-01T10:00:00Z") -> dict[str, Any]:
    return {"season": season, "episode": episode, "title": "The One", "added_at": at}


def episodes_of(body: dict[str, Any]) -> list[tuple[int, int, int]]:
    return [(e["tmdb_id"], e["season"], e["episode"]) for e in body["episodes"]]


@pytest.mark.usefixtures("hub_configured")
class TestEpisodes:
    @respx.mock
    async def test_an_imported_episode_is_reported_with_its_show(self) -> None:
        route = mock_hub()

        await report_for(
            [show(1, 600, name="Friends", name_fr="Friends FR", season_counts={"3": 24})],
            sonarr_history={600: [imported(3, 1)]},
            sonarr_upgrades={},
        )

        assert sent(route) == {
            "movies": [],
            "episodes": [
                {
                    "tmdb_id": 600,
                    "title": "Friends FR",
                    "genre": "Comédie",
                    "season": 3,
                    "episode": 1,
                    "added_at": "2026-11-01T10:00:00+00:00",
                }
            ],
            "season_totals": {"600": {"3": 24}},
        }

    @respx.mock
    async def test_season_zero_stays_out(self) -> None:
        route = mock_hub()

        await report_for(
            [show(1, 600, season_counts={"0": 3, "1": 10})],
            sonarr_history={600: [imported(0, 1), imported(1, 1)]},
            sonarr_upgrades={},
        )

        body = sent(route)
        assert episodes_of(body) == [(600, 1, 1)]
        assert body["season_totals"] == {"600": {"1": 10}}

    @respx.mock
    async def test_several_requests_on_a_show_make_one_row_per_episode(self) -> None:
        route = mock_hub()

        await report_for(
            [show(1, 600), show(2, 600), show(3, 600)],
            sonarr_history={600: [imported(1, 1), imported(1, 2)]},
            sonarr_upgrades={},
        )

        assert episodes_of(sent(route)) == [(600, 1, 1), (600, 1, 2)]

    @respx.mock
    async def test_as_many_imports_as_upgrades_is_an_upgrade(self) -> None:
        route = mock_hub()

        await report_for(
            [show(1, 600)],
            sonarr_history={600: [imported(1, 1), imported(1, 2)]},
            sonarr_upgrades={600: [{"season": 1, "episode": 1}]},
        )

        assert episodes_of(sent(route)) == [(600, 1, 2)]

    @respx.mock
    async def test_new_then_upgraded_is_new_and_dated_by_its_first_import(self) -> None:
        route = mock_hub()

        await report_for(
            [show(1, 600), show(2, 600)],
            sonarr_history={
                600: [
                    imported(1, 1, "2026-11-03T10:00:00Z"),
                    imported(1, 1, "2026-11-01T10:00:00Z"),
                ]
            },
            sonarr_upgrades={600: [{"season": 1, "episode": 1}]},
        )

        body = sent(route)
        assert episodes_of(body) == [(600, 1, 1)]
        assert body["episodes"][0]["added_at"] == "2026-11-01T10:00:00+00:00"

    @respx.mock
    async def test_unknown_upgrades_send_no_episodes_but_the_movies(self) -> None:
        """Without the deletions an upgrade can't be told from a new episode."""
        route = mock_hub()

        await report_for(
            [movie(1, 500), show(2, 600, season_counts={"1": 10})],
            sonarr_history={600: [imported(1, 1)]},
            sonarr_upgrades=None,
        )

        body = sent(route)
        assert [m["tmdb_id"] for m in body["movies"]] == [500]
        assert body["episodes"] == []

    @respx.mock
    async def test_an_episode_without_a_usable_date_stays_out(self) -> None:
        route = mock_hub()

        await report_for(
            [show(1, 600)],
            sonarr_history={600: [imported(1, 1, ""), imported(1, 2)]},
            sonarr_upgrades={},
        )

        assert episodes_of(sent(route)) == [(600, 1, 2)]

    @respx.mock
    async def test_a_show_without_a_real_title_stays_out(self) -> None:
        route = mock_hub()
        no_details = show(1, 600)
        del no_details["media"]["name"]

        await report_for(
            [no_details],
            sonarr_history={600: [imported(1, 1)]},
            sonarr_upgrades={},
        )

        assert sent(route)["episodes"] == []


def sonarr_item(tmdb_id: int, season: int, episode: int, **fields: Any) -> dict[str, Any]:
    return {
        "date": "2026-11-01T10:00:00Z",
        "series": {"tmdbId": tmdb_id},
        "episode": {"seasonNumber": season, "episodeNumber": episode, "title": "The One"},
        **fields,
    }


def mock_jellyseerr(requests: list[dict[str, Any]]) -> None:
    """Jellyseerr's request list, then its English and French details of each title."""
    respx.post(f"{HUB_JELLYSEERR}/api/v1/settings/jellyfin/sync").mock(
        return_value=Response(200, json={"running": True, "progress": 0, "total": 0})
    )
    respx.get(f"{HUB_JELLYSEERR}/api/v1/settings/jellyfin/sync").mock(
        return_value=Response(200, json={"running": False, "progress": 0, "total": 0})
    )
    respx.get(f"{HUB_JELLYSEERR}/api/v1/user").mock(
        return_value=Response(200, json={"results": []})
    )
    respx.get(f"{HUB_JELLYSEERR}/api/v1/request").mock(
        return_value=Response(200, json={"pageInfo": {"pages": 1}, "results": requests})
    )
    respx.get(f"{HUB_JELLYSEERR}/api/v1/movie/500", params={"language": "en"}).mock(
        return_value=Response(200, json={"title": "Begin Again", "releaseDate": "2014-06-27"})
    )
    respx.get(f"{HUB_JELLYSEERR}/api/v1/movie/500", params={"language": "fr"}).mock(
        return_value=Response(
            200,
            json={
                "title": "New York Melody",
                "genres": [{"id": 35, "name": "Comédie"}, {"id": 18, "name": "Drame"}],
            },
        )
    )
    respx.get(f"{HUB_JELLYSEERR}/api/v1/tv/600", params={"language": "en"}).mock(
        return_value=Response(200, json={"name": "The Office", "firstAirDate": "2005-03-24"})
    )
    respx.get(f"{HUB_JELLYSEERR}/api/v1/tv/600", params={"language": "fr"}).mock(
        return_value=Response(
            200,
            json={
                "name": "Le Bureau",
                "genres": [{"id": 35, "name": "Comédie"}],
                "seasons": [
                    {"seasonNumber": 0, "episodeCount": 3},
                    {"seasonNumber": 1, "episodeCount": 6},
                    {"seasonNumber": 2, "episodeCount": 22},
                ],
            },
        )
    )


def mock_sonarr(
    imports: Response | None = None,
    deletions: Response | None = None,
) -> None:
    history = f"{SONARR}/api/v3/history/since"
    respx.get(history, params={"eventType": "downloadFolderImported"}).mock(
        return_value=imports or Response(200, json=[sonarr_item(600, 1, 1), sonarr_item(600, 1, 2)])
    )
    respx.get(history, params={"eventType": "episodeFileDeleted"}).mock(
        return_value=deletions or Response(200, json=[])
    )
    respx.get(f"{SONARR}/api/v3/series").mock(return_value=Response(200, json=[]))


AVAILABLE_MOVIE = {
    "id": 1,
    "status": 2,
    "media": {
        "id": 1,
        "tmdbId": 500,
        "mediaType": "movie",
        "status": 5,
        "mediaAddedAt": "2026-10-30T08:00:00.000Z",
    },
}
PARTIAL_SHOW = {
    "id": 2,
    "status": 2,
    "media": {"id": 2, "tmdbId": 600, "mediaType": "tv", "status": 4, "seasons": []},
}


async def sync_my_account(requests: list[dict[str, Any]]) -> dict[str, Any]:
    mock_hub_jellyfin(CLEAN_LIBRARY)
    mock_jellyseerr(requests)
    async with TestingAsyncSessionLocal() as session:
        user = User(email=HUB_USER_EMAIL, hashed_password="fakehash")
        session.add(user)
        await session.flush()
        session.add(
            UserSettings(
                user_id=user.id,
                jellyfin_server_url=HUB_JELLYFIN,
                jellyfin_api_key_encrypted=encrypt_value("jellyfin-key"),
                jellyseerr_server_url=HUB_JELLYSEERR,
                jellyseerr_api_key_encrypted=encrypt_value("jellyseerr-key"),
                sonarr_server_url=SONARR,
                sonarr_api_key_encrypted=encrypt_value("sonarr-key"),
            )
        )
        await session.commit()
        return await run_user_sync(session, user.id)


@pytest.mark.usefixtures("hub_configured")
class TestAfterASync:
    @respx.mock
    async def test_the_french_details_give_the_first_genre_and_the_season_totals(self) -> None:
        route = mock_hub()
        mock_sonarr()

        await sync_my_account([AVAILABLE_MOVIE, PARTIAL_SHOW])

        body = sent(route)
        assert body["movies"] == [
            {
                "tmdb_id": 500,
                "title": "New York Melody",
                "year": 2014,
                "genre": "Comédie",
                "available_at": "2026-10-30T08:00:00+00:00",
            }
        ]
        assert body["episodes"][0]["title"] == "Le Bureau"
        assert body["episodes"][0]["genre"] == "Comédie"
        assert body["season_totals"] == {"600": {"1": 6, "2": 22}}

    @respx.mock
    async def test_only_an_upgrade_deletion_cancels_an_import(self) -> None:
        route = mock_hub()
        mock_sonarr(
            deletions=Response(
                200,
                json=[
                    sonarr_item(600, 1, 1, data={"reason": "Upgrade"}),
                    sonarr_item(600, 1, 2, data={"reason": "Manual"}),
                ],
            )
        )

        await sync_my_account([PARTIAL_SHOW])

        assert episodes_of(sent(route)) == [(600, 1, 2)]

    @respx.mock
    async def test_imports_and_upgrades_are_read_from_one_cutoff(self) -> None:
        """Else an upgrade in the gap between the two reads looks new, and is told for good."""
        mock_hub()
        mock_sonarr()
        history = f"{SONARR}/api/v3/history/since"
        cutoffs: list[str] = []

        def imports(request: httpx.Request) -> Response:
            cutoffs.append(request.url.params["date"])
            time.sleep(1.1)  # the date sent is to the second
            return Response(200, json=[])

        def deletions(request: httpx.Request) -> Response:
            cutoffs.append(request.url.params["date"])
            return Response(200, json=[])

        respx.get(history, params={"eventType": "downloadFolderImported"}).mock(side_effect=imports)
        respx.get(history, params={"eventType": "episodeFileDeleted"}).mock(side_effect=deletions)

        await sync_my_account([PARTIAL_SHOW])

        assert len(cutoffs) == 2
        assert cutoffs[0] == cutoffs[1]

    @pytest.mark.parametrize("failing", ["imports", "deletions"])
    @respx.mock
    async def test_a_sonarr_failure_sends_the_movies_and_no_episodes(self, failing: str) -> None:
        route = mock_hub()
        mock_sonarr(**{failing: Response(500)})

        result = await sync_my_account([AVAILABLE_MOVIE, PARTIAL_SHOW])

        body = sent(route)
        assert result["status"] == "success"
        assert [m["tmdb_id"] for m in body["movies"]] == [500]
        assert body["episodes"] == []

    @pytest.mark.parametrize(
        "answer", [Response(404), Response(422), httpx.ConnectError("hub is down")]
    )
    @respx.mock
    async def test_a_hub_failure_is_logged_and_changes_nothing(
        self, answer: Response | Exception, caplog: pytest.LogCaptureFixture
    ) -> None:
        respx.put(HUB_ALERTS_URL).mock(return_value=Response(200))
        respx.put(HUB_ARRIVALS_URL).mock(side_effect=[answer])
        mock_sonarr()

        result = await sync_my_account([AVAILABLE_MOVIE, PARTIAL_SHOW])

        assert result["status"] == "success"
        assert any(
            "media-arrivals" in r.getMessage() for r in caplog.records if r.levelname == "WARNING"
        )


@pytest.mark.usefixtures("hub_configured")
class TestWhoReports:
    @respx.mock
    async def test_another_account_sends_nothing(self) -> None:
        route = mock_hub()

        await report_for([movie(1, 500)], email="someone-else@example.com")

        assert route.call_count == 0

    @pytest.mark.parametrize(
        "unset", ["HUB_BASE_URL", "HUB_ALERT_USER_EMAIL", "HUB_APP_ALERT_TOKEN"]
    )
    @respx.mock
    async def test_off_when_a_hub_setting_is_unset(
        self, unset: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(unset, "")
        get_settings.cache_clear()
        route = mock_hub()

        await report_for([movie(1, 500)])

        assert route.call_count == 0


Number = Annotated[int, Field(ge=0, le=100_000)]
Year = Annotated[int, Field(ge=1, le=9999)]
Title = Annotated[str, Field(min_length=1, max_length=500)]
Genre = Annotated[str, Field(min_length=1, max_length=100)]


class HubMovie(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tmdb_id: PositiveInt
    title: Title
    year: Year | None
    genre: Genre | None
    available_at: AwareDatetime | None


class HubEpisode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tmdb_id: PositiveInt
    title: Title
    genre: Genre | None
    season: PositiveInt
    episode: Number
    added_at: AwareDatetime


class HubReport(BaseModel):
    """The Hub's body rules (its hub/web/routers/media_arrivals.py), one bad row rejecting the
    whole report: no default, so every key is required, and a date must carry its offset."""

    model_config = ConfigDict(extra="forbid")

    movies: list[HubMovie]
    episodes: list[HubEpisode]
    season_totals: dict[PositiveInt, dict[PositiveInt, Number]]


VALID_EPISODE = {
    "tmdb_id": 600,
    "title": "Friends",
    "genre": None,
    "season": 1,
    "episode": 1,
    "added_at": "2026-11-01T10:00:00+00:00",
}


@pytest.mark.usefixtures("hub_configured")
class TestThePayloadObeysTheHub:
    @respx.mock
    async def test_the_messiest_library_still_makes_a_valid_report(self) -> None:
        route = mock_hub()

        await report_for(
            [
                movie(1, 500, release_date=None, genres=[], added_at=None),
                movie(2, 501, release_date="0000-00-00", added_at="soon"),
                movie(3, 502, added_at="2026-10-30T08:00:00"),
                movie(4, 503, title="\u200b"),
                show(5, 600, season_counts={"0": 3, "1": 0, "2": 10}, genres=[]),
                show(6, 601),
            ],
            sonarr_history={
                600: [imported(0, 1), imported(1, 1, "2026-11-01T10:00:00"), imported(2, 1, "")],
                601: [imported(1, 0)],
            },
            sonarr_upgrades={},
        )

        body = sent(route)
        report = HubReport.model_validate(body)
        assert len(report.movies) == 3
        assert {(e.tmdb_id, e.season, e.episode) for e in report.episodes} == {
            (600, 1, 1),
            (601, 1, 0),
        }
        assert all(0 not in seasons for seasons in report.season_totals.values())

    @pytest.mark.parametrize(
        "bad_row",
        [
            {**VALID_EPISODE, "season": 0},
            {**VALID_EPISODE, "added_at": "2026-11-01T10:00:00"},
            {k: v for k, v in VALID_EPISODE.items() if k != "genre"},
        ],
    )
    def test_the_rules_above_do_reject_a_bad_row(self, bad_row: dict[str, Any]) -> None:
        HubEpisode.model_validate(VALID_EPISODE)
        with pytest.raises(ValidationError):
            HubReport.model_validate({"movies": [], "episodes": [bad_row], "season_totals": {}})
