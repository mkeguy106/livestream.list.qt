"""Tests for the Kick chat connection, driven through a fake socket and fake HTTP."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
import pytest

from livestream_list.chat.connections import base as base_mod
from livestream_list.chat.connections import kick as kick_mod
from livestream_list.chat.connections.kick import KICK_EMOTE_RE, KickChatConnection
from livestream_list.chat.models import ChatMessage
from livestream_list.core.settings import KickSettings

CHANNEL_URL = "https://kick.com/api/v2/channels/somechan"
USERS_URL = "https://api.kick.com/public/v1/users"
CHAT_URL = "https://api.kick.com/public/v1/chat"
TOKEN_URL = "https://id.kick.com/oauth/token"
REPLY_TARGET = "0b9a1f0e-5a53-4b7c-9d5b-0c2f6f3f2a11"

CHANNEL_INFO = {
    "user_id": 99,
    "chatroom": {"id": 555},
    "subscriber_badges": [{"months": 3, "badge_image": {"src": "https://example.com/sub3.png"}}],
}


class _Frame:
    def __init__(self, msg_type: aiohttp.WSMsgType, data: Any = None) -> None:
        self.type = msg_type
        self.data = data
        self.extra = None


class FakeWebSocket:
    """A Pusher socket: handshake frame first, then silence until closed."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[_Frame] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.answer_pings = False
        self.feed({"event": "pusher:connection_established", "data": "{}"})

    def feed(self, payload: dict[str, Any]) -> None:
        self._queue.put_nowait(_Frame(aiohttp.WSMsgType.TEXT, json.dumps(payload)))

    async def receive(self, timeout: float | None = None) -> _Frame:
        if self.closed:
            return _Frame(aiohttp.WSMsgType.CLOSED)
        frame = await self._queue.get()
        if frame.type == aiohttp.WSMsgType.CLOSED:
            self.closed = True
        return frame

    async def send_str(self, data: str) -> None:
        payload = json.loads(data)
        self.sent.append(payload)
        if self.answer_pings and payload.get("event") == "pusher:ping":
            self.feed({"event": "pusher:pong", "data": {}})

    async def close(self) -> None:
        self.closed = True
        self._queue.put_nowait(_Frame(aiohttp.WSMsgType.CLOSED))

    def __aiter__(self) -> FakeWebSocket:
        return self

    async def __anext__(self) -> _Frame:
        msg = await self.receive()
        if msg.type == aiohttp.WSMsgType.CLOSED:
            raise StopAsyncIteration
        return msg


class _FakeResponse:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self._payload = payload

    async def json(self) -> Any:
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload)

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class FakeKick:
    """Stands in for aiohttp.ClientSession: Pusher plus the Kick HTTP endpoints."""

    def __init__(self) -> None:
        self.ws = FakeWebSocket()
        self.closed = False
        self.requests: list[tuple[str, str, Any]] = []  # method, url, json/form body
        self.channel: tuple[int, Any] = (200, CHANNEL_INFO)
        # Access token the API currently accepts; anything else gets a 401
        self.valid_token = "access-1"

    def __call__(self, *args: Any, **kwargs: Any) -> FakeKick:
        return self

    async def ws_connect(self, url: str, **kwargs: Any) -> FakeWebSocket:
        return self.ws

    def _authorized(self, kwargs: dict[str, Any]) -> bool:
        return bool(kwargs["headers"]["Authorization"] == f"Bearer {self.valid_token}")

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.requests.append(("GET", url, None))
        if url == CHANNEL_URL:
            return _FakeResponse(*self.channel)
        if url == USERS_URL:
            if not self._authorized(kwargs):
                return _FakeResponse(401, {"message": "Unauthorized"})
            return _FakeResponse(200, {"data": [{"user_id": 1, "name": "FreshName"}]})
        return _FakeResponse(404, {})

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.requests.append(("POST", url, kwargs.get("json") or kwargs.get("data")))
        if url == kick_mod.KICK_REALTIME_URL:
            return _FakeResponse(500, {})  # fall back to the built-in Pusher key
        if url == TOKEN_URL:
            self.valid_token = "access-2"
            return _FakeResponse(200, {"access_token": "access-2", "refresh_token": "refresh-2"})
        if url == CHAT_URL:
            if not self._authorized(kwargs):
                return _FakeResponse(401, {"message": "Unauthorized"})
            return _FakeResponse(200, {"data": {"is_sent": True, "message_id": "x"}})
        return _FakeResponse(404, {})

    def bodies(self, url: str) -> list[Any]:
        return [body for _method, u, body in self.requests if u == url]

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def kick(monkeypatch: pytest.MonkeyPatch) -> FakeKick:
    fake = FakeKick()
    monkeypatch.setattr(kick_mod.aiohttp, "ClientSession", fake)
    # What the last refresh produced is remembered per process, not per test
    monkeypatch.setattr(kick_mod, "_last_refresh", ("", 0.0))
    return fake


class _Session:
    """A connection held open for the duration of a test."""

    def __init__(self, conn: KickChatConnection, kick: FakeKick, **kwargs: Any) -> None:
        self.conn = conn
        self.kick = kick
        self.kwargs = kwargs
        self.errors: list[str] = []
        conn.error.connect(self.errors.append)

    async def __aenter__(self) -> _Session:
        connected = asyncio.Event()
        self.conn.connected.connect(connected.set)
        self._task = asyncio.ensure_future(self.conn.connect_to_channel("somechan", **self.kwargs))
        await asyncio.wait_for(connected.wait(), timeout=2)
        await asyncio.sleep(0)  # let it reach the read loop
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.kick.ws.close()
        await asyncio.wait_for(self._task, timeout=2)


def _settings(**overrides: Any) -> KickSettings:
    values = {"access_token": "access-1", "refresh_token": "refresh-1", "login_name": "SavedName"}
    values.update(overrides)
    return KickSettings(**values)


def _chat_event(content: str) -> dict[str, Any]:
    return {
        "id": "5f0d7b3e-0c0e-4f0e-8a51-0d6f6e9f5b11",
        "content": content,
        "sender": {"id": 7, "username": "Bob", "slug": "bob", "identity": {"badges": []}},
    }


def _parse(content: str) -> ChatMessage:
    conn = KickChatConnection()
    conn._handle_chat_message(_chat_event(content))
    return conn._message_batch[0]


# --- Emote names --------------------------------------------------------------


def test_normal_emote_is_parsed():
    msg = _parse("gg [emote:37226:KEKW] wp")

    assert msg.text == "gg KEKW wp"
    assert [(s, e, emote.name, emote.id) for s, e, emote in msg.emote_positions] == [
        (3, 7, "KEKW", "37226")
    ]


@pytest.mark.parametrize(
    "name",
    [
        '<img src="/dev/zero">',
        "<b>bold</b>",
        "a&lt;b",
        "two words",
        "x" * 101,
    ],
)
def test_emote_name_that_could_carry_markup_is_left_as_text(name: str):
    content = f"[emote:37226:{name}]"

    msg = _parse(content)

    assert msg.emote_positions == []
    assert msg.text == content


@pytest.mark.parametrize("name", ["KEKW", "emojiAngel", "pepe_Hands", "Clap-2", "D:"])
def test_plain_emote_names_are_accepted(name: str):
    assert KICK_EMOTE_RE.fullmatch(f"[emote:1:{name}]")


# --- Broadcaster id -----------------------------------------------------------


async def test_can_send_in_a_chat_opened_for_a_live_channel(kick):
    """The monitor supplies chatroom_id for live channels; sending must still work."""
    conn = KickChatConnection(_settings())

    async with _Session(conn, kick, chatroom_id=12345) as session:
        assert await conn.send_message("hi") is True

    assert session.errors == []
    assert kick.ws.sent[0]["data"]["channel"] == "chatrooms.12345.v2"  # supplied id wins
    assert kick.bodies(CHAT_URL) == [{"broadcaster_user_id": 99, "content": "hi", "type": "user"}]
    assert conn._badge_url_map["subscriber/3"] == "https://example.com/sub3.png"


async def test_channel_info_is_fetched_once_across_reconnects(kick):
    conn = KickChatConnection(_settings())

    async with _Session(conn, kick, chatroom_id=12345):
        pass
    kick.ws = FakeWebSocket()
    async with _Session(conn, kick, chatroom_id=12345):
        pass

    assert len([r for r in kick.requests if r[1] == CHANNEL_URL]) == 1


async def test_still_connects_when_channel_info_is_unavailable_then_send_retries_it(kick):
    conn = KickChatConnection(_settings())
    kick.channel = (403, {})

    async with _Session(conn, kick, chatroom_id=12345) as session:
        assert await conn.send_message("first") is False
        assert len(session.errors) == 1
        kick.channel = (200, CHANNEL_INFO)
        assert await conn.send_message("second") is True

    assert [body["content"] for body in kick.bodies(CHAT_URL)] == ["second"]


# --- Replies ------------------------------------------------------------------


async def test_reply_uses_the_documented_field_with_the_uuid_as_a_string(kick):
    conn = KickChatConnection(_settings())

    async with _Session(conn, kick, chatroom_id=12345) as session:
        assert await conn.send_message("hi", reply_to_msg_id=REPLY_TARGET) is True

    assert session.errors == []
    assert kick.bodies(CHAT_URL) == [
        {
            "broadcaster_user_id": 99,
            "content": "hi",
            "type": "user",
            "reply_to_message_id": REPLY_TARGET,
        }
    ]


async def test_reply_to_something_that_is_not_a_kick_message_still_sends(kick):
    conn = KickChatConnection(_settings())

    async with _Session(conn, kick, chatroom_id=12345) as session:
        assert await conn.send_message("hi", reply_to_msg_id="not-a-uuid") is True

    assert session.errors == []
    assert kick.bodies(CHAT_URL) == [{"broadcaster_user_id": 99, "content": "hi", "type": "user"}]


# --- Our own name and refreshed tokens ----------------------------------------


def test_nick_is_seeded_from_the_saved_login():
    assert KickChatConnection(_settings())._nick == "SavedName"
    assert KickChatConnection()._nick == ""


async def test_expired_token_at_connect_is_refreshed_and_saved(kick):
    settings = _settings(access_token="expired")
    conn = KickChatConnection(settings)
    saves: list[bool] = []
    conn.settings_changed.connect(lambda: saves.append(True))

    async with _Session(conn, kick, chatroom_id=12345):
        await asyncio.sleep(0.01)
        assert conn._nick == "FreshName"

    assert (settings.access_token, settings.refresh_token) == ("access-2", "refresh-2")
    assert saves == [True]


async def test_token_refreshed_by_a_send_is_saved(kick):
    settings = _settings()
    conn = KickChatConnection(settings)
    saves: list[bool] = []
    conn.settings_changed.connect(lambda: saves.append(True))

    async with _Session(conn, kick, chatroom_id=12345):
        kick.valid_token = "rotated-server-side"  # our access token just expired
        assert await conn.send_message("hi") is True

    assert settings.refresh_token == "refresh-2"
    assert saves == [True]


async def test_connections_that_expire_together_refresh_the_token_once(kick):
    # Kick replaces the refresh token when it is used. Several chats waking
    # from a long sleep each posted the same one; only the first can succeed.
    settings = _settings(access_token="expired")
    conns = [KickChatConnection(settings) for _ in range(3)]
    for conn in conns:
        conn._session = kick  # type: ignore[assignment]

    results = await asyncio.gather(*(conn._refresh_auth_token() for conn in conns))

    assert results == [True, True, True]
    assert len(kick.bodies(TOKEN_URL)) == 1
    assert [conn._auth_token for conn in conns] == ["access-2"] * 3
    assert settings.refresh_token == "refresh-2"


async def test_a_token_that_is_merely_different_is_not_taken_for_a_fresh_one(kick):
    # The stored token differs from this connection's, but nobody has just
    # refreshed it: it may be as dead as ours, so ask Kick.
    settings = _settings(access_token="stored-long-ago")
    conn = KickChatConnection(settings)
    conn._auth_token = "even-older"
    conn._session = kick  # type: ignore[assignment]

    assert await conn._refresh_auth_token() is True

    assert len(kick.bodies(TOKEN_URL)) == 1
    assert conn._auth_token == "access-2"


async def test_mention_name_survives_a_failed_lookup(kick):
    """No refresh token: the lookup 401s and cannot be retried."""
    conn = KickChatConnection(_settings(access_token="expired", refresh_token=""))

    async with _Session(conn, kick, chatroom_id=12345):
        await asyncio.sleep(0.01)

    assert conn._nick == "SavedName"


# --- Keepalive ----------------------------------------------------------------


async def test_dead_socket_is_noticed(kick, monkeypatch):
    monkeypatch.setattr(base_mod, "KEEPALIVE_IDLE", 0.05)
    monkeypatch.setattr(base_mod, "KEEPALIVE_PONG_TIMEOUT", 0.05)
    conn = KickChatConnection()
    disconnected = asyncio.Event()
    conn.disconnected.connect(disconnected.set)

    # Nothing closes the socket here: it only ever goes silent
    await asyncio.wait_for(conn.connect_to_channel("somechan", chatroom_id=12345), timeout=2)

    assert disconnected.is_set()
    assert kick.ws.sent[-1] == {"event": "pusher:ping", "data": {}}


async def test_quiet_but_live_socket_stays_connected(kick, monkeypatch):
    monkeypatch.setattr(base_mod, "KEEPALIVE_IDLE", 0.05)
    monkeypatch.setattr(base_mod, "KEEPALIVE_PONG_TIMEOUT", 0.05)
    kick.ws.answer_pings = True
    conn = KickChatConnection()

    async with _Session(conn, kick, chatroom_id=12345):
        await asyncio.sleep(0.4)
        assert conn.is_connected

    pings = [frame for frame in kick.ws.sent if frame["event"] == "pusher:ping"]
    assert len(pings) >= 2
