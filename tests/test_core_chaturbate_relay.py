"""Chaturbate playback relay: the player gets the stream, nobody else gets a proxy."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest

from livestream_list.core import chaturbate_relay as cr
from livestream_list.core.chaturbate_relay import (
    RELEASED_IDLE_TIMEOUT,
    ChaturbateRelay,
    FetchResult,
    RelayError,
    rewrite_playlist,
)

EDGE = "https://edge19-chi.live.mmcdn.com"
STREAM = "/v1/edge/streams/origin.someroom.01ABC"
MASTER_URL = f"{EDGE}{STREAM}/llhls.m3u8?token=ONE-TIME"
CONTEXT_URL = "https://chaturbate.com/api/chatvideocontext/someroom/"

MASTER = f"""#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="Audio",URI="{STREAM}/chunklist_5_audio_llhls.m3u8?session=s1"
#EXT-X-STREAM-INF:BANDWIDTH=896000,RESOLUTION=640x360,AUDIO="aac"
{STREAM}/chunklist_0_video_llhls.m3u8?session=s1
#EXT-X-STREAM-INF:BANDWIDTH=5128000,RESOLUTION=1920x1080,AUDIO="aac"
chunklist_3_video_llhls.m3u8?session=s1
"""

CHUNKLIST = f"""#EXTM3U
#EXT-X-TARGETDURATION:2
#EXT-X-MEDIA-SEQUENCE:2963
#EXT-X-MAP:URI="{STREAM}/init_0_video_llhls.m4s?session=s1"
#EXTINF:1.664000,
{STREAM}/seg_0_2963_video_llhls.m4s?session=s1
#EXT-X-PART:DURATION=0.799000,URI="{STREAM}/part_0_2964_0_video_llhls.m4s?session=s1"
"""

SEGMENT = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 40


class FakeCdn:
    """Stands in for Chaturbate's API and video CDN. Records every URL asked for."""

    def __init__(self, room_status: str = "public") -> None:
        self.room_status = room_status
        self.requested: list[str] = []
        self.lock = threading.Lock()
        self.master_used = False

    def __call__(self, url: str) -> FetchResult:
        with self.lock:
            self.requested.append(url)
        if url == CONTEXT_URL:
            body = {"room_status": self.room_status}
            if self.room_status == "public":
                body["hls_source"] = MASTER_URL
            return FetchResult(200, "application/json", json.dumps(body).encode())
        if url == MASTER_URL:
            # The real token works once; a second fetch is refused.
            with self.lock:
                used, self.master_used = self.master_used, True
            if used:
                return FetchResult(403, "text/plain", b"w3: Forbidden")
            return FetchResult(200, "application/vnd.apple.mpegurl", MASTER.encode())
        if url.startswith(f"{EDGE}{STREAM}/chunklist_"):
            return FetchResult(200, "application/vnd.apple.mpegurl", CHUNKLIST.encode())
        if url.startswith(f"{EDGE}{STREAM}/seg_"):
            return FetchResult(200, "video/mp4", SEGMENT)
        return FetchResult(404, "text/plain", b"not found")

    def edge_requests(self) -> list[str]:
        return [u for u in self.requested if u != CONTEXT_URL]


@pytest.fixture
def relays() -> Iterator[list[ChaturbateRelay]]:
    made: list[ChaturbateRelay] = []
    yield made
    for relay in made:
        relay.shutdown()


def _relay(made: list[ChaturbateRelay], cdn: FakeCdn) -> ChaturbateRelay:
    relay = ChaturbateRelay(fetch=cdn)
    made.append(relay)
    return relay


def _advance_clock(
    monkeypatch: pytest.MonkeyPatch, *, seconds: float = 0, hours: float = 0
) -> None:
    """Move the relay's idea of now forward."""
    now = cr._now() + seconds + hours * 3600
    monkeypatch.setattr(cr, "_now", lambda: now)


def _get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 - local test server
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _uris(playlist: str) -> list[str]:
    """Every URI a player would follow: bare lines and URI="..." attributes."""
    found = []
    for line in playlist.splitlines():
        if line and not line.startswith("#"):
            found.append(line)
        elif 'URI="' in line:
            found.append(line.split('URI="', 1)[1].split('"', 1)[0])
    return found


# --- rewrite_playlist ---------------------------------------------------------------------------


def test_rewrite_points_every_link_on_the_edge_host_at_the_relay() -> None:
    out = rewrite_playlist(CHUNKLIST, MASTER_URL, "/abc")

    uris = _uris(out)
    assert len(uris) == 3
    for uri in uris:
        assert uri.startswith(f"/abc{STREAM}/")
        assert uri.endswith("?session=s1")


def test_rewrite_resolves_relative_links_against_the_playlist() -> None:
    out = rewrite_playlist(MASTER, MASTER_URL, "/abc")

    assert f"/abc{STREAM}/chunklist_3_video_llhls.m3u8?session=s1" in _uris(out)


def test_rewrite_leaves_links_to_other_hosts_alone() -> None:
    playlist = "#EXTM3U\n#EXTINF:2,\nhttps://elsewhere.example/seg.ts\n"

    assert rewrite_playlist(playlist, MASTER_URL, "/abc") == playlist


def test_rewrite_keeps_tags_and_attributes() -> None:
    out = rewrite_playlist(CHUNKLIST, MASTER_URL, "/abc")

    assert "#EXT-X-TARGETDURATION:2" in out
    assert "#EXT-X-PART:DURATION=0.799000,URI=" in out
    assert "#EXTINF:1.664000," in out


# --- opening a stream ---------------------------------------------------------------------------


def test_open_returns_a_local_url_that_serves_the_master_playlist(
    relays: list[ChaturbateRelay],
) -> None:
    relay = _relay(relays, FakeCdn())

    url = relay.open("someroom", "chaturbate:someroom")

    parts = urlsplit(url)
    assert parts.scheme == "http"
    assert parts.hostname == "127.0.0.1"
    status, body = _get(url)
    assert status == 200
    for uri in _uris(body.decode()):
        assert uri.startswith(parts.path.rsplit("/", 1)[0] + "/")


def test_the_one_time_master_url_is_fetched_once_however_often_the_player_asks(
    relays: list[ChaturbateRelay],
) -> None:
    cdn = FakeCdn()
    relay = _relay(relays, cdn)
    url = relay.open("someroom", "chaturbate:someroom")

    assert _get(url)[0] == 200
    assert _get(url)[0] == 200  # players re-read the master playlist
    assert cdn.requested.count(MASTER_URL) == 1


def test_playlists_and_segments_come_through_the_relay(relays: list[ChaturbateRelay]) -> None:
    relay = _relay(relays, FakeCdn())
    url = relay.open("someroom", "chaturbate:someroom")
    origin = f"http://127.0.0.1:{urlsplit(url).port}"

    master = _get(url)[1].decode()
    video = next(u for u in _uris(master) if "chunklist_0_video" in u)
    status, chunklist = _get(origin + video)
    assert status == 200
    segment = next(u for u in _uris(chunklist.decode()) if "seg_0_2963" in u)

    assert _get(origin + segment) == (200, SEGMENT)


def test_the_relay_only_ever_asks_the_edge_host_chaturbate_named(
    relays: list[ChaturbateRelay],
) -> None:
    """Guards the upstream URL construction: urljoin(edge, path) would let
    "//evil.example/x" leave the edge host; plain concatenation cannot."""
    cdn = FakeCdn()
    relay = _relay(relays, cdn)
    url = relay.open("someroom", "chaturbate:someroom")
    base = url.rsplit("/", 1)[0]

    _get(f"{base}/v1/edge/streams/origin.someroom.01ABC/chunklist_0_video_llhls.m3u8?session=s1")
    _get(f"{base}/..%2F..%2Fetc/passwd")
    _get(f"{base}//evil.example/x")

    for requested in cdn.edge_requests():
        assert requested.startswith(f"{EDGE}/"), requested


def test_upstream_refusals_reach_the_player_as_errors(relays: list[ChaturbateRelay]) -> None:
    cdn = FakeCdn()
    relay = _relay(relays, cdn)
    base = relay.open("someroom", "chaturbate:someroom").rsplit("/", 1)[0]

    assert _get(f"{base}/v1/nothing-here.m4s") == (404, b"not found")  # the CDN's own answer
    assert f"{EDGE}/v1/nothing-here.m4s" in cdn.requested


def test_a_fetch_that_raises_becomes_a_bad_gateway(relays: list[ChaturbateRelay]) -> None:
    cdn = FakeCdn()
    relay = _relay(relays, cdn)
    base = relay.open("someroom", "chaturbate:someroom").rsplit("/", 1)[0]

    def broken(url: str) -> FetchResult:
        raise OSError("connection reset")

    relay._fetch = broken
    assert _get(f"{base}{STREAM}/seg_0_2963_video_llhls.m4s?session=s1")[0] == 502


def test_unknown_sessions_are_refused(relays: list[ChaturbateRelay]) -> None:
    cdn = FakeCdn()
    relay = _relay(relays, cdn)
    url = relay.open("someroom", "chaturbate:someroom")
    origin = f"http://127.0.0.1:{urlsplit(url).port}"
    before = len(cdn.requested)

    assert _get(f"{origin}/not-a-session/master.m3u8")[0] == 404
    assert _get(f"{origin}/")[0] == 404
    assert len(cdn.requested) == before


def test_closing_a_stream_ends_its_session(relays: list[ChaturbateRelay]) -> None:
    relay = _relay(relays, FakeCdn())
    url = relay.open("someroom", "chaturbate:someroom")

    relay.close(url)

    assert _get(url)[0] == 404


def test_closing_one_session_leaves_the_others(relays: list[ChaturbateRelay]) -> None:
    cdn = FakeCdn()
    relay = _relay(relays, cdn)
    first = relay.open("someroom", "chaturbate:someroom")
    cdn.master_used = False
    other = relay.open("someroom", "preview:chaturbate:someroom")

    relay.close(first)

    assert _get(other)[0] == 200


def test_an_owned_session_outlives_any_pause(
    relays: list[ChaturbateRelay], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paused player stops asking once its cache is full; its stream must survive."""
    relay = _relay(relays, FakeCdn())
    url = relay.open("someroom", "chaturbate:someroom")

    _advance_clock(monkeypatch, hours=3)

    assert _get(url)[0] == 200


def test_a_released_session_stays_while_it_is_used(
    relays: list[ChaturbateRelay], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some players hand the URL to a running instance and exit at once."""
    relay = _relay(relays, FakeCdn())
    url = relay.open("someroom", "chaturbate:someroom")
    relay.release(url)

    for _ in range(5):
        _advance_clock(monkeypatch, seconds=RELEASED_IDLE_TIMEOUT / 2)
        assert _get(url)[0] == 200


def test_a_released_session_goes_once_nothing_asks_for_it(
    relays: list[ChaturbateRelay], monkeypatch: pytest.MonkeyPatch
) -> None:
    relay = _relay(relays, FakeCdn())
    url = relay.open("someroom", "chaturbate:someroom")
    relay.release(url)

    _advance_clock(monkeypatch, seconds=RELEASED_IDLE_TIMEOUT + 1)

    assert _get(url)[0] == 404


def test_an_unowned_session_goes_once_nothing_asks_for_it(
    relays: list[ChaturbateRelay], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Previews open sessions nobody owns; they end when the preview stops asking."""
    relay = _relay(relays, FakeCdn())
    url = relay.open("someroom", "preview:chaturbate:someroom", owned=False)
    assert _get(url)[0] == 200

    _advance_clock(monkeypatch, seconds=RELEASED_IDLE_TIMEOUT + 1)

    assert _get(url)[0] == 404


def test_releasing_or_closing_an_unknown_url_does_nothing(relays: list[ChaturbateRelay]) -> None:
    relay = _relay(relays, FakeCdn())
    url = relay.open("someroom", "chaturbate:someroom")

    relay.release("http://127.0.0.1:1/nope/master.m3u8")
    relay.close("not a url")

    assert _get(url)[0] == 200


def test_reopening_a_channel_replaces_its_old_session(relays: list[ChaturbateRelay]) -> None:
    cdn = FakeCdn()
    relay = _relay(relays, cdn)
    first = relay.open("someroom", "chaturbate:someroom")
    cdn.master_used = False  # Chaturbate hands out a fresh token each time

    second = relay.open("someroom", "chaturbate:someroom")

    assert first != second
    assert _get(first)[0] == 404
    assert _get(second)[0] == 200


@pytest.mark.parametrize(
    ("status", "words"),
    [("offline", "offline"), ("private", "private show"), ("hidden", "hidden")],
)
def test_a_room_without_a_public_stream_says_why(
    relays: list[ChaturbateRelay], status: str, words: str
) -> None:
    relay = _relay(relays, FakeCdn(room_status=status))

    with pytest.raises(RelayError) as err:
        relay.open("someroom", "chaturbate:someroom")

    assert words in str(err.value)


def test_a_refused_master_playlist_is_explained(relays: list[ChaturbateRelay]) -> None:
    cdn = FakeCdn()
    cdn.master_used = True  # the CDN refuses us
    relay = _relay(relays, cdn)

    with pytest.raises(RelayError) as err:
        relay.open("someroom", "chaturbate:someroom")

    assert "403" in str(err.value)


@pytest.mark.parametrize("room", ["../etc", "a/b", "", "room?x=1", "spaces here", "room\n"])
def test_room_names_that_are_not_usernames_are_refused(
    relays: list[ChaturbateRelay], room: str
) -> None:
    cdn = FakeCdn()
    relay = _relay(relays, cdn)

    with pytest.raises(RelayError):
        relay.open(room, "chaturbate:x")
    assert cdn.requested == []


def test_the_default_fetcher_looks_like_chrome_from_chaturbate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from curl_cffi import requests as curl_requests

    from livestream_list.core import chaturbate_relay as cr

    seen: dict[str, object] = {}

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "text/plain"}
        content = b"ok"

    class FakeSession:
        def __init__(self, impersonate: str, use_thread_local_curl: bool = True) -> None:
            seen["impersonate"] = impersonate
            seen["thread_local"] = use_thread_local_curl

        def get(self, url: str, headers: dict[str, str], timeout: float) -> FakeResponse:
            seen["headers"] = headers
            return FakeResponse()

    monkeypatch.setattr(curl_requests, "Session", FakeSession)
    result = cr.CurlFetcher()("https://edge.example/x")

    assert result == FetchResult(200, "text/plain", b"ok")
    assert seen["impersonate"] == "chrome"
    assert seen["thread_local"] is False  # one CDN connection per pooled session
    headers = seen["headers"]
    assert isinstance(headers, dict)
    assert headers["Referer"] == "https://chaturbate.com/"
    assert headers["Origin"] == "https://chaturbate.com"


def test_a_player_hanging_up_mid_transfer_is_not_a_traceback(
    relays: list[ChaturbateRelay], capsys: pytest.CaptureFixture[str]
) -> None:
    """mpv drops connections all the time (seeking, switching quality, closing)."""
    relay = _relay(relays, FakeCdn())
    relay.open("someroom", "chaturbate:someroom")
    server = relay._server
    assert server is not None

    for error in (BrokenPipeError(), ConnectionResetError()):
        try:
            raise error
        except OSError:
            server.handle_error(None, ("127.0.0.1", 1))  # type: ignore[arg-type]

    assert capsys.readouterr().err == ""
