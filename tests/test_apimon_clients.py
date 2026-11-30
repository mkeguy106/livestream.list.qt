"""Tests for the platform API clients: a failed lookup must say so, not report "offline"."""

import asyncio
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
import pytest

from livestream_list.api import base, chaturbate
from livestream_list.api.base import describe_error
from livestream_list.api.chaturbate import ChaturbateApiClient
from livestream_list.api.kick import KickApiClient
from livestream_list.api.twitch import TwitchApiClient
from livestream_list.api.youtube import YouTubeApiClient
from livestream_list.core.models import Channel, Livestream, StreamPlatform
from livestream_list.core.settings import (
    ChaturbateSettings,
    KickSettings,
    TwitchSettings,
    YouTubeSettings,
)


class _Response:
    def __init__(self, status: int, payload: Any = None) -> None:
        self.status = status
        self._payload = payload
        self.request_info = None
        self.history = ()

    async def json(self) -> Any:
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload)

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Raises:
    """A request that fails when awaited, like a dropped connection."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def __aenter__(self) -> _Response:
        raise self.error

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Session:
    """Routes get/post to a handler(url, kwargs) and records the URLs asked for."""

    closed = False

    def __init__(self, handler: Callable[[str, dict[str, Any]], Any]) -> None:
        self.handler = handler
        self.urls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> Any:
        self.urls.append(url)
        return self.handler(url, kwargs)

    post = get


@pytest.fixture
def no_backoff_delay(monkeypatch):
    real_sleep = asyncio.sleep

    async def instant(delay: float, *args: Any, **kwargs: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant)


def test_describe_error_is_never_empty():
    assert describe_error(asyncio.TimeoutError()) == "TimeoutError"
    assert describe_error(ValueError("boom")) == "boom"


# --- Twitch -----------------------------------------------------------------


def _twitch(handler: Callable[[str, dict[str, Any]], Any], token: str = "") -> TwitchApiClient:
    settings = TwitchSettings()
    settings.access_token = token
    client = TwitchApiClient(settings)
    client._session = _Session(handler)  # type: ignore[assignment]
    return client


def _twitch_channel(login: str) -> Channel:
    return Channel(channel_id=login, platform=StreamPlatform.TWITCH)


def _twitch_user(login: str, live: bool = True) -> dict[str, Any]:
    stream = {"id": "1", "title": f"{login} live", "viewersCount": 5} if live else None
    return {"id": f"id-{login}", "login": login, "displayName": login, "stream": stream}


def _gql_users(users: list[Any], errors: Any = None) -> Callable[[str, dict[str, Any]], Any]:
    def handler(url: str, kwargs: dict[str, Any]) -> _Response:
        body: dict[str, Any] = {"data": {"users": users}}
        if errors:
            body["errors"] = errors
        return _Response(200, body)

    return handler


async def test_twitch_status_is_available_with_an_expired_token():
    def handler(url: str, kwargs: dict[str, Any]) -> _Response:
        if "oauth2/validate" in url:
            return _Response(401, {"status": 401, "message": "invalid access token"})
        return _Response(200, {"data": {"users": [_twitch_user("alpha")]}})

    client = _twitch(handler, token="expired")

    assert await client.is_authorized() is False
    assert await client.ready_for_status() is True
    assert (await client.get_livestreams([_twitch_channel("alpha")]))[0].live is True


async def test_twitch_status_is_available_when_token_validation_cannot_be_reached():
    def handler(url: str, kwargs: dict[str, Any]) -> Any:
        if "oauth2/validate" in url:
            return _Raises(asyncio.TimeoutError())
        return _Response(200, {"data": {"users": []}})

    assert await _twitch(handler, token="any").ready_for_status() is True


async def test_twitch_status_needs_no_token():
    client = _twitch(lambda url, kwargs: _Response(500))

    assert await client.ready_for_status() is True
    # No token: nothing to validate, so nothing is requested.
    assert client._session.urls == []  # type: ignore[union-attr]


async def test_twitch_rejected_batch_is_an_error_not_offline():
    client = _twitch(lambda url, kwargs: _Response(400, {"errors": [{"message": "nope"}]}))

    results = await client.get_livestreams([_twitch_channel("alpha"), _twitch_channel("beta")])

    assert [r.live for r in results] == [False, False]
    assert [r.error_message for r in results] == ["HTTP 400", "HTTP 400"]


async def test_twitch_errors_body_without_data_is_an_error_not_offline():
    def handler(url: str, kwargs: dict[str, Any]) -> _Response:
        return _Response(200, {"errors": [{"message": "service timeout"}], "data": None})

    results = await _twitch(handler).get_livestreams([_twitch_channel("alpha")])

    assert results[0].live is False
    assert results[0].error_message


async def test_twitch_exhausted_retries_are_an_error_not_offline(no_backoff_delay):
    client = _twitch(lambda url, kwargs: _Raises(asyncio.TimeoutError()))

    results = await client.get_livestreams([_twitch_channel("alpha")])

    assert results[0].live is False
    assert results[0].error_message == "TimeoutError"


async def test_twitch_unknown_login_is_plain_offline():
    client = _twitch(_gql_users([_twitch_user("alpha"), None]))

    results = await client.get_livestreams([_twitch_channel("alpha"), _twitch_channel("gone")])

    assert results[1].live is False
    assert results[1].error_message is None


async def test_twitch_statuses_follow_the_login_not_the_position():
    # Twitch left out the entry for "gone" instead of sending null, so every
    # later entry sits one place early.
    client = _twitch(_gql_users([_twitch_user("alpha", live=False), _twitch_user("gamma")]))

    results = await client.get_livestreams(
        [_twitch_channel("alpha"), _twitch_channel("gone"), _twitch_channel("gamma")]
    )

    by_login = {r.channel.channel_id: r for r in results}
    assert by_login["alpha"].live is False
    assert by_login["gone"].live is False
    assert by_login["gamma"].live is True
    assert by_login["gamma"].title == "gamma live"


async def test_twitch_missing_entry_alongside_errors_is_unknown():
    client = _twitch(_gql_users([_twitch_user("alpha"), None], errors=[{"message": "partial"}]))

    results = await client.get_livestreams([_twitch_channel("alpha"), _twitch_channel("beta")])

    assert results[0].live is True
    assert results[1].live is False
    assert results[1].error_message


# --- Retry budget -----------------------------------------------------------


async def test_a_dead_platform_stops_being_retried(no_backoff_delay):
    client = KickApiClient(KickSettings())
    attempts = 0

    async def failing() -> None:
        nonlocal attempts
        attempts += 1
        raise aiohttp.ClientConnectionError("down")

    for _ in range(base.RETRY_EXHAUSTED_LIMIT):
        with pytest.raises(aiohttp.ClientConnectionError):
            await client._retry_with_backoff(failing)
    assert attempts == base.RETRY_EXHAUSTED_LIMIT * (base.DEFAULT_MAX_RETRIES + 1)

    # The platform is down: later operations get one attempt each.
    attempts = 0
    for _ in range(20):
        with pytest.raises(aiohttp.ClientConnectionError):
            await client._retry_with_backoff(failing)
    assert attempts == 20


async def test_retries_come_back_once_the_platform_answers(no_backoff_delay):
    client = KickApiClient(KickSettings())
    attempts = 0

    async def failing() -> None:
        nonlocal attempts
        attempts += 1
        raise aiohttp.ClientConnectionError("down")

    async def working() -> str:
        return "ok"

    for _ in range(base.RETRY_EXHAUSTED_LIMIT + 1):
        with pytest.raises(aiohttp.ClientConnectionError):
            await client._retry_with_backoff(failing)

    assert await client._retry_with_backoff(working) == "ok"

    attempts = 0
    with pytest.raises(aiohttp.ClientConnectionError):
        await client._retry_with_backoff(failing)
    assert attempts == base.DEFAULT_MAX_RETRIES + 1


async def test_one_flaky_request_is_still_retried(no_backoff_delay):
    client = KickApiClient(KickSettings())
    attempts = 0

    async def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise asyncio.TimeoutError()
        return "ok"

    assert await client._retry_with_backoff(flaky) == "ok"
    assert attempts == 3


# --- Kick -------------------------------------------------------------------


def _kick(handler: Callable[[str, dict[str, Any]], Any]) -> KickApiClient:
    client = KickApiClient(KickSettings())
    client._session = _Session(handler)  # type: ignore[assignment]
    return client


async def test_kick_videos_timeout_does_not_fail_the_status_lookup():
    def handler(url: str, kwargs: dict[str, Any]) -> Any:
        if url.endswith("/videos"):
            return _Raises(asyncio.TimeoutError())
        return _Response(200, {"slug": "streamer", "livestream": None})

    client = _kick(handler)

    result = await client.get_livestream(Channel("streamer", StreamPlatform.KICK))

    assert result.live is False
    assert result.error_message is None
    # One status request and one /videos request: nothing was retried.
    assert len(client._session.urls) == 2  # type: ignore[union-attr]


async def test_kick_timeout_is_an_error_with_a_message(no_backoff_delay):
    client = _kick(lambda url, kwargs: _Raises(asyncio.TimeoutError()))

    result = await client.get_livestream(Channel("streamer", StreamPlatform.KICK))

    assert result.live is False
    assert result.error_message == "TimeoutError"


# --- Chaturbate -------------------------------------------------------------


class _Chaturbate:
    """Stands in for chaturbate.com: the followed-rooms list and the per-room endpoint."""

    def __init__(
        self,
        followed_online: list[str],
        public: set[str] = frozenset(),  # type: ignore[assignment]
        site_wide: bool = False,
        total_count: int | None = None,
        with_start: bool = True,
    ) -> None:
        self.followed_online = followed_online
        self.public = public
        self.site_wide = site_wide
        self.total_count = total_count
        self.with_start = with_start

    def __call__(self, url: str, kwargs: dict[str, Any]) -> _Response:
        if "room-list" in url:
            rooms = []
            for name in self.followed_online:
                room: dict[str, Any] = {"username": name, "num_users": 3}
                if self.with_start:
                    room["start_dt_utc"] = "2026-11-01T10:00:00Z"
                if self.site_wide:
                    room["is_following"] = False
                rooms.append(room)
            total = self.total_count if self.total_count is not None else len(rooms)
            return _Response(200, {"rooms": rooms, "total_count": total})
        name = url.rstrip("/").rsplit("/", 1)[-1]
        status = "public" if name in self.public or name in self.followed_online else "offline"
        return _Response(200, {"room_status": status, "num_viewers": 9})


def _cb(server: _Chaturbate, cookies: str, monkeypatch: Any) -> ChaturbateApiClient:
    client = ChaturbateApiClient(ChaturbateSettings())
    client._session = _Session(server)  # type: ignore[assignment]
    monkeypatch.setattr(client, "_get_cookie_string", lambda: cookies)
    return client


def _room(name: str, imported: bool = False) -> Channel:
    return Channel(
        channel_id=name,
        platform=StreamPlatform.CHATURBATE,
        imported_by=chaturbate.FOLLOWS_IMPORT_TAG if imported else None,
    )


def _bulk_requests(client: ChaturbateApiClient) -> list[str]:
    return [u for u in client._session.urls if "room-list" in u]  # type: ignore[union-attr]


def _room_requests(client: ChaturbateApiClient, name: str) -> list[str]:
    return [u for u in client._session.urls if f"/{name}/" in u]  # type: ignore[union-attr]


async def test_chaturbate_bulk_is_not_used_with_only_anonymous_cookies(monkeypatch):
    # Any visit to the site sets these; they are not a login.
    server = _Chaturbate(followed_online=["a"], site_wide=True, total_count=8069)
    client = _cb(server, "sbr=xyz; __cf_bm=abc", monkeypatch)

    results = await client.get_livestreams([_room("a"), _room("b")])

    assert _bulk_requests(client) == []
    assert [r.live for r in results] == [True, False]


async def test_chaturbate_expired_session_does_not_page_the_whole_site(monkeypatch):
    server = _Chaturbate(followed_online=["x", "y"], public={"a"}, total_count=8069)
    client = _cb(server, "sessionid=stale; sbr=xyz", monkeypatch)

    results = await client.get_livestreams([_room("a", imported=True), _room("b", imported=True)])

    # One page, then the per-channel fallback: not 90 pages.
    assert len(_bulk_requests(client)) == 1
    assert [r.live for r in results] == [True, False]


async def test_chaturbate_list_of_unfollowed_rooms_is_not_trusted(monkeypatch):
    server = _Chaturbate(followed_online=["x"], public={"b"}, site_wide=True)
    client = _cb(server, "sessionid=stale", monkeypatch)

    results = await client.get_livestreams([_room("a", imported=True), _room("b", imported=True)])

    assert len(_bulk_requests(client)) == 1
    assert [r.live for r in results] == [False, True]


async def test_chaturbate_room_the_account_does_not_follow_is_checked_directly(monkeypatch):
    server = _Chaturbate(followed_online=["followed"], public={"added_by_url"})
    client = _cb(server, "sessionid=valid", monkeypatch)

    results = await client.get_livestreams(
        [_room("followed", imported=True), _room("added_by_url"), _room("quiet", imported=True)]
    )

    by_name = {r.channel.channel_id: r for r in results}
    assert by_name["followed"].live is True
    assert by_name["added_by_url"].live is True
    assert by_name["quiet"].live is False
    # Followed rooms are answered by the list; only the unknown one costs a request.
    assert _room_requests(client, "quiet") == []
    assert len(_room_requests(client, "added_by_url")) == 1


async def test_chaturbate_room_seen_in_the_followed_list_is_not_checked_again(monkeypatch):
    server = _Chaturbate(followed_online=["manual"])
    client = _cb(server, "sessionid=valid", monkeypatch)
    channels = [_room("manual")]

    assert (await client.get_livestreams(channels))[0].live is True

    server.followed_online = []
    client._session.urls.clear()  # type: ignore[union-attr]
    results = await client.get_livestreams(channels)

    assert results[0].live is False
    assert _room_requests(client, "manual") == []


async def test_chaturbate_offline_unfollowed_rooms_are_not_asked_about_every_refresh(monkeypatch):
    # A list of rooms added by URL used to cost one request per room on every
    # refresh while signed in.
    clock = [1000.0]
    monkeypatch.setattr(chaturbate.time, "monotonic", lambda: clock[0])
    server = _Chaturbate(followed_online=[], public={"live_one"})
    client = _cb(server, "sessionid=valid", monkeypatch)
    channels = [_room("live_one"), _room("quiet_one"), _room("quiet_two")]

    first = await client.get_livestreams(channels)
    assert [r.live for r in first] == [True, False, False]
    assert len(_room_requests(client, "quiet_one")) == 1

    client._session.urls.clear()  # type: ignore[union-attr]
    clock[0] += 60
    second = await client.get_livestreams(channels)

    assert [r.live for r in second] == [True, False, False]
    # The live room is still followed closely; the offline ones are left alone.
    assert len(_room_requests(client, "live_one")) == 1
    assert _room_requests(client, "quiet_one") == []
    assert _room_requests(client, "quiet_two") == []

    # Within the recheck window each is asked again, and a room that has
    # come online since is found.
    server.public = {"live_one", "quiet_two"}
    client._session.urls.clear()  # type: ignore[union-attr]
    clock[0] += chaturbate.UNFOLLOWED_RECHECK_SECONDS
    third = await client.get_livestreams(channels)

    assert [r.live for r in third] == [True, False, True]
    assert len(_room_requests(client, "quiet_one")) == 1


async def test_chaturbate_failed_direct_check_is_retried_on_the_next_refresh(monkeypatch):
    server = _Chaturbate(followed_online=[])
    client = _cb(server, "sessionid=valid", monkeypatch)
    channel = _room("added_by_url")

    real = client.get_livestream
    failing = [True]

    async def flaky(ch: Channel) -> Livestream:
        if failing[0]:
            return Livestream(channel=ch, live=False, error_message="HTTP 503")
        return await real(ch)

    monkeypatch.setattr(client, "get_livestream", flaky)
    assert (await client.get_livestreams([channel]))[0].error_message == "HTTP 503"

    failing[0] = False
    await client.get_livestreams([channel])

    assert len(_room_requests(client, "added_by_url")) == 1


async def test_chaturbate_uptime_keeps_counting_without_the_bulk_api(monkeypatch):
    server = _Chaturbate(followed_online=[], public={"a"})
    client = _cb(server, "", monkeypatch)
    channel = _room("a")

    first = (await client.get_livestreams([channel]))[0]
    await asyncio.sleep(0.02)
    second = (await client.get_livestreams([channel]))[0]

    assert first.live and second.live
    assert second.start_time == first.start_time


async def test_chaturbate_uptime_starts_again_for_a_new_broadcast(monkeypatch):
    server = _Chaturbate(followed_online=[], public={"a"})
    client = _cb(server, "", monkeypatch)
    channel = _room("a")

    first = (await client.get_livestreams([channel]))[0]
    server.public = set()
    assert (await client.get_livestreams([channel]))[0].live is False
    await asyncio.sleep(0.02)
    server.public = {"a"}
    again = (await client.get_livestreams([channel]))[0]

    assert first.start_time is not None and again.start_time is not None
    assert again.start_time > first.start_time


async def test_chaturbate_bulk_row_without_a_start_time_keeps_one_uptime(monkeypatch):
    server = _Chaturbate(followed_online=["a"], with_start=False)
    client = _cb(server, "sessionid=valid", monkeypatch)
    channel = _room("a", imported=True)

    first = (await client.get_livestreams([channel]))[0]
    await asyncio.sleep(0.02)
    second = (await client.get_livestreams([channel]))[0]

    assert first.start_time is not None
    assert second.start_time == first.start_time
    assert datetime.now(timezone.utc) - first.start_time < timedelta(minutes=1)


# --- YouTube ----------------------------------------------------------------


def _youtube(handler: Callable[[str, dict[str, Any]], Any]) -> YouTubeApiClient:
    client = YouTubeApiClient(YouTubeSettings())
    client._ytdlp_path = None
    client._session = _Session(handler)  # type: ignore[assignment]
    return client


async def test_youtube_unknown_channel_is_not_added():
    client = _youtube(lambda url, kwargs: _Response(404))

    assert await client.get_channel_info("@no_such_channel_typo") is None


async def test_youtube_unreachable_channel_page_is_not_added():
    client = _youtube(lambda url, kwargs: _Raises(aiohttp.ClientConnectionError("down")))

    assert await client.get_channel_info("@somebody") is None


async def test_youtube_existing_channel_is_added_when_ytdlp_finds_nothing(monkeypatch):
    client = _youtube(lambda url, kwargs: _Response(200))
    client._ytdlp_path = "/usr/bin/yt-dlp"

    async def nothing(url: str, extra_args: list[str] | None = None) -> None:
        return None

    monkeypatch.setattr(client, "_run_ytdlp_async", nothing)

    channel = await client.get_channel_info("@somebody")

    assert channel is not None
    assert channel.channel_id == "@somebody"
    assert client._session.urls == ["https://www.youtube.com/@somebody"]  # type: ignore[union-attr]


async def test_youtube_handle_starting_with_uc_is_looked_up_as_a_handle():
    client = _youtube(lambda url, kwargs: _Response(200))

    channel = await client.get_channel_info("UCLA")

    assert channel is not None
    assert client._session.urls == ["https://www.youtube.com/@UCLA"]  # type: ignore[union-attr]
    assert client._build_channel_live_url("UCLA") == "https://www.youtube.com/@UCLA/live"
    assert (
        client._build_channel_live_url("UCX6OQ3DkcsbYNE6H8uQQuVA")
        == "https://www.youtube.com/channel/UCX6OQ3DkcsbYNE6H8uQQuVA/live"
    )


async def test_youtube_unreadable_live_page_is_an_error_not_offline():
    settings = YouTubeSettings()
    settings.use_ytdlp_fallback = False
    client = YouTubeApiClient(settings)
    client._session = _Session(lambda url, kwargs: _Response(503))  # type: ignore[assignment]
    channel = Channel("@somebody", StreamPlatform.YOUTUBE)

    (result,) = await client.get_livestreams([channel])

    assert result.live is False
    assert result.error_message
    assert (await client.get_livestream(channel)).error_message
