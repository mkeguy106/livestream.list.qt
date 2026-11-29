"""Tests for the Twitch IRC connection, driven through a fake socket."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import aiohttp
import pytest

from livestream_list.chat.connections import base as base_mod
from livestream_list.chat.connections import twitch as twitch_mod
from livestream_list.chat.connections.twitch import (
    TwitchChatConnection,
    parse_irc_message,
    parse_irc_tags,
)
from livestream_list.chat.models import ChatMessage, ChatRoomState

LS = chr(0x2028)  # LINE SEPARATOR
PS = chr(0x2029)  # PARAGRAPH SEPARATOR

VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
JOIN_AS_ANONYMOUS = (
    ":justinfan1!justinfan1@justinfan1.tmi.twitch.tv JOIN #chan\r\n"
    ":justinfan1.tmi.twitch.tv 353 justinfan1 = #chan :justinfan1\r\n"
    ":justinfan1.tmi.twitch.tv 366 justinfan1 #chan :End of /NAMES list\r\n"
)
FULL_ROOMSTATE = (
    "@emote-only=0;followers-only=10;r9k=0;room-id=4242;slow=0;subs-only=1 "
    ":tmi.twitch.tv ROOMSTATE #chan"
)


class _Frame:
    def __init__(self, msg_type: aiohttp.WSMsgType, data: Any = None) -> None:
        self.type = msg_type
        self.data = data
        self.extra = None


class FakeWebSocket:
    """A socket that delivers scripted frames and then stays silent, like a dead peer."""

    def __init__(self, frames: list[str] | None = None) -> None:
        self._queue: asyncio.Queue[_Frame] = asyncio.Queue()
        self.sent: list[str] = []
        self.closed = False
        self.reply_to: dict[str, str] = {}  # sent-line prefix -> line the server answers
        for frame in frames or []:
            self.feed(frame)

    def feed(self, text: str) -> None:
        self._queue.put_nowait(_Frame(aiohttp.WSMsgType.TEXT, text))

    async def receive(self, timeout: float | None = None) -> _Frame:
        if self.closed:
            return _Frame(aiohttp.WSMsgType.CLOSED)
        frame = await self._queue.get()
        if frame.type == aiohttp.WSMsgType.CLOSED:
            self.closed = True  # as aiohttp does once the peer has hung up
        return frame

    async def send_str(self, data: str) -> None:
        self.sent.append(data)
        for prefix, answer in self.reply_to.items():
            if data.startswith(prefix):
                self.feed(answer)

    async def close(self) -> None:
        self.closed = True
        self._queue.put_nowait(_Frame(aiohttp.WSMsgType.CLOSED))

    def __aiter__(self) -> FakeWebSocket:
        return self

    async def __anext__(self) -> _Frame:
        msg = await self.receive()
        if msg.type in (
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
        ):
            raise StopAsyncIteration
        return msg


class _FakeResponse:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self._payload = payload

    async def json(self) -> Any:
        return self._payload

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class FakeTwitch:
    """Stands in for aiohttp.ClientSession: the IRC socket plus the two HTTP endpoints."""

    def __init__(self, ws: FakeWebSocket | None = None) -> None:
        self.ws = ws or FakeWebSocket()
        self.validate: tuple[int, Any] | Exception = (401, {})
        self.history: list[Any] = []
        self.history_requests = 0
        self.closed = False

    def __call__(self, *args: Any, **kwargs: Any) -> FakeTwitch:
        return self

    async def ws_connect(self, url: str, **kwargs: Any) -> FakeWebSocket:
        return self.ws

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        if url == VALIDATE_URL:
            if isinstance(self.validate, Exception):
                raise self.validate
            return _FakeResponse(*self.validate)
        self.history_requests += 1
        return _FakeResponse(200, {"messages": list(self.history)})

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> FakeTwitch:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def twitch(monkeypatch: pytest.MonkeyPatch) -> FakeTwitch:
    fake = FakeTwitch()
    monkeypatch.setattr(twitch_mod.aiohttp, "ClientSession", fake)
    return fake


def _connected(ws: FakeWebSocket, token: str = "tok") -> tuple[TwitchChatConnection, list[str]]:
    """A connection in the state it has after a successful authenticated join."""
    conn = TwitchChatConnection(oauth_token=token)
    conn._ws = ws  # type: ignore[assignment]
    conn._channel_id = "chan"
    conn._is_connected = True
    conn._can_send = True
    conn._nick = "me"
    errors: list[str] = []
    conn.error.connect(errors.append)
    return conn, errors


def _privmsg(msg_id: str, text: str = "hello", user: str = "bob", tags: str = "") -> str:
    extra = f";{tags}" if tags else ""
    return (
        f"@id={msg_id};display-name={user};user-id=7{extra} "
        f":{user}!{user}@{user}.tmi.twitch.tv PRIVMSG #chan :{text}"
    )


def _collect(conn: TwitchChatConnection) -> list[ChatMessage]:
    received: list[ChatMessage] = []
    conn.messages_received.connect(received.extend)
    return received


# --- Tag unescaping -----------------------------------------------------------


def test_escaped_backslash_before_s_is_not_a_space():
    # Raw tag value: path\\server  (an escaped backslash, then the word "server")
    tags = parse_irc_tags("@reply-parent-msg-body=path\\\\server")
    assert tags["reply-parent-msg-body"] == "path\\server"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a\\sb", "a b"),
        ("a\\:b", "a;b"),
        ("a\\\\nb", "a\\nb"),  # escaped backslash then "n": not a newline
        ("a\\nb", "a\nb"),
        ("a\\rb", "a\rb"),
        ("a\\\\:b", "a\\:b"),
        ("a\\xb", "axb"),  # unknown escape: the backslash is dropped
        ("trailing\\", "trailing"),
        ("plain", "plain"),
    ],
)
def test_tag_value_unescaping(raw: str, expected: str):
    assert parse_irc_tags(f"@k={raw}")["k"] == expected


def test_usernotice_system_message_keeps_a_literal_backslash_s(twitch):
    conn = TwitchChatConnection()
    received = _collect(conn)
    raw = (
        "@id=u1;login=bob;msg-id=resub;system-msg=bob\\ssaid\\s\\\\so "
        ":tmi.twitch.tv USERNOTICE #chan"
    )
    conn._handle_usernotice(parse_irc_message(raw))
    conn._flush_batch()
    assert received[0].system_text == "bob said \\so"


# --- Sending ------------------------------------------------------------------


async def test_send_never_puts_a_line_break_in_the_frame():
    ws = FakeWebSocket()
    conn, errors = _connected(ws)
    pasted = f"line1\nPRIVMSG #other :spam\r\nline3{LS}line4{PS}line5"

    assert await conn.send_message(pasted) is True

    assert ws.sent == ["PRIVMSG #chan :line1 PRIVMSG #other :spam line3 line4 line5"]
    assert errors == []


async def test_send_drops_a_reply_id_that_could_break_out_of_the_tag():
    ws = FakeWebSocket()
    conn, _ = _connected(ws)

    await conn.send_message("hi", reply_to_msg_id="abc PRIVMSG #other :spam\r\nx")
    await conn.send_message("hi", reply_to_msg_id="b34ccfc7-4977-403a-8a94-33c6bac34fb8")

    assert ws.sent == [
        "PRIVMSG #chan :hi",
        "@reply-parent-msg-id=b34ccfc7-4977-403a-8a94-33c6bac34fb8 PRIVMSG #chan :hi",
    ]


async def test_send_of_only_line_breaks_is_refused_and_reported():
    ws = FakeWebSocket()
    conn, errors = _connected(ws)

    assert await conn.send_message("\r\n\n") is False

    assert ws.sent == []
    assert len(errors) == 1


async def test_send_while_disconnected_reports_an_error():
    conn = TwitchChatConnection(oauth_token="tok")
    conn._can_send = True
    errors: list[str] = []
    conn.error.connect(errors.append)

    assert await conn.send_message("hello") is False

    assert errors == [twitch_mod.NOT_CONNECTED_ERROR]


async def test_send_on_a_closed_socket_reports_an_error():
    ws = FakeWebSocket()
    conn, errors = _connected(ws)
    ws.closed = True

    assert await conn.send_message("hello") is False

    assert ws.sent == []
    assert errors == [twitch_mod.NOT_CONNECTED_ERROR]


@pytest.mark.parametrize(
    "msg_id",
    ["msg_duplicate", "msg_slowmode", "msg_followersonly", "msg_ratelimit", "msg_banned"],
)
async def test_rejection_notice_is_reported(msg_id: str):
    conn, errors = _connected(FakeWebSocket())

    await conn._handle_message(f"@msg-id={msg_id} :tmi.twitch.tv NOTICE #chan :Not sent, sorry.")

    assert errors == ["Not sent, sorry."]


async def test_mode_change_notice_is_not_reported_as_an_error():
    conn, errors = _connected(FakeWebSocket())

    await conn._handle_message(
        "@msg-id=slow_on :tmi.twitch.tv NOTICE #chan :This room is now in slow mode."
    )

    assert errors == []


# --- Token validation ---------------------------------------------------------


async def test_rejected_token_disables_sending(twitch):
    conn = TwitchChatConnection(oauth_token="tok")
    conn._can_send = True  # from an earlier, successful validation
    conn._validated_login = "me"
    twitch.validate = (401, {"status": 401, "message": "invalid access token"})

    assert await conn._resolve_login() == ""

    assert conn._oauth_token == ""
    assert conn._can_send is False


@pytest.mark.parametrize("failure", [(503, {}), aiohttp.ClientConnectionError("network down")])
async def test_transient_validation_failure_keeps_a_token_that_validated_before(twitch, failure):
    conn = TwitchChatConnection(oauth_token="tok")
    conn._can_send = True
    conn._validated_login = "me"
    twitch.validate = failure

    assert await conn._resolve_login() == "me"

    assert conn._oauth_token == "tok"
    assert conn._can_send is True


async def test_transient_validation_failure_on_first_connect_keeps_the_token(twitch):
    conn = TwitchChatConnection(oauth_token="tok")
    twitch.validate = aiohttp.ClientConnectionError("network down")

    assert await conn._resolve_login() == ""  # read anonymously this time

    assert conn._oauth_token == "tok"  # ... but retry with the token on the next connect
    assert conn._can_send is False


async def test_send_with_unverified_login_reports_and_forces_a_reconnect(twitch):
    ws = FakeWebSocket()
    conn, errors = _connected(ws)
    twitch.validate = aiohttp.ClientConnectionError("network down")
    await conn._resolve_login()

    assert await conn.send_message("hello") is False

    assert ws.sent == []
    assert errors == [twitch_mod.LOGIN_UNVERIFIED_ERROR]
    assert ws.closed  # the worker's reconnect loop takes it from here


async def test_irc_login_failure_disables_sending(twitch):
    """Validation passed (or was skipped) but Twitch IRC refused the token."""
    ws = FakeWebSocket([":tmi.twitch.tv NOTICE * :Login authentication failed"])
    ws._queue.put_nowait(_Frame(aiohttp.WSMsgType.CLOSED))  # Twitch then hangs up
    twitch.ws = ws
    twitch.validate = (200, {"login": "me", "scopes": ["chat:edit"]})
    conn = TwitchChatConnection(oauth_token="tok")

    # The anonymous retry gets the same, now closed, fake socket and ends at once.
    await asyncio.wait_for(conn.connect_to_channel("chan"), timeout=2)

    assert conn._oauth_token == ""
    assert conn._can_send is False


# --- ROOMSTATE ----------------------------------------------------------------


def test_partial_roomstate_keeps_the_other_modes():
    conn = TwitchChatConnection()
    states: list[ChatRoomState] = []
    conn.room_state_changed.connect(states.append)

    conn._handle_roomstate(parse_irc_message(FULL_ROOMSTATE))
    conn._handle_roomstate(
        parse_irc_message("@room-id=4242;slow=30 :tmi.twitch.tv ROOMSTATE #chan")
    )
    conn._handle_roomstate(
        parse_irc_message("@emote-only=1;room-id=4242 :tmi.twitch.tv ROOMSTATE #chan")
    )

    assert states[0] == ChatRoomState(followers_only=10, subs_only=True)
    assert states[1] == ChatRoomState(slow=30, followers_only=10, subs_only=True)
    assert states[2] == ChatRoomState(slow=30, followers_only=10, subs_only=True, emote_only=True)
    # Each emission is its own object, so a listener's copy of the old state is not mutated
    assert len({id(s) for s in states}) == 3


# --- Initial state drain ------------------------------------------------------


async def test_anonymous_join_does_not_wait_for_a_userstate_that_never_comes():
    ws = FakeWebSocket([JOIN_AS_ANONYMOUS, FULL_ROOMSTATE + "\r\n"])
    conn = TwitchChatConnection()
    conn._ws = ws  # type: ignore[assignment]

    started = time.monotonic()
    await conn._drain_initial_state(authenticated=False)

    assert time.monotonic() - started < 1.0


async def test_authenticated_join_still_waits_for_userstate(monkeypatch):
    monkeypatch.setattr(twitch_mod, "INITIAL_STATE_TIMEOUT", 0.3)
    ws = FakeWebSocket([JOIN_AS_ANONYMOUS, FULL_ROOMSTATE + "\r\n"])
    conn = TwitchChatConnection(oauth_token="tok")
    conn._ws = ws  # type: ignore[assignment]

    async def userstate_later() -> None:
        await asyncio.sleep(0.1)
        ws.feed("@badges=vip/1;display-name=Me :tmi.twitch.tv USERSTATE #chan\r\n")

    feeder = asyncio.ensure_future(userstate_later())
    started = time.monotonic()
    await conn._drain_initial_state(authenticated=True)
    elapsed = time.monotonic() - started
    await feeder

    assert 0.09 <= elapsed < 0.3
    assert [b.id for b in conn._user_badges] == ["vip/1"]


async def test_anonymous_connect_reports_connected_promptly(twitch):
    twitch.ws = FakeWebSocket([JOIN_AS_ANONYMOUS, FULL_ROOMSTATE + "\r\n"])
    conn = TwitchChatConnection()
    connected = asyncio.Event()
    conn.connected.connect(connected.set)

    task = asyncio.ensure_future(conn.connect_to_channel("chan"))
    try:
        # The socket stays open and silent, as a quiet channel's does
        await asyncio.wait_for(connected.wait(), timeout=1.0)
    finally:
        await twitch.ws.close()
        await asyncio.wait_for(task, timeout=2)


# --- Recent-message history ---------------------------------------------------


async def test_history_is_not_repeated_on_reconnect(twitch):
    conn = TwitchChatConnection()
    received = _collect(conn)
    twitch.history = [_privmsg("a", "one"), _privmsg("b", "two")]

    await conn._load_recent_messages("chan")
    twitch.history.append(_privmsg("c", "three"))  # arrived while we were disconnected
    await conn._load_recent_messages("chan")

    assert [m.text for m in received] == ["one", "two", "three"]


async def test_message_in_both_history_and_live_stream_is_shown_once(twitch):
    conn = TwitchChatConnection()
    received = _collect(conn)
    twitch.history = [_privmsg("a", "one")]

    await conn._load_recent_messages("chan")
    await conn._handle_message(_privmsg("a", "one"))
    await conn._handle_message(_privmsg("b", "two"))
    conn._flush_batch()

    assert [m.text for m in received] == ["one", "two"]


def test_seen_message_ids_are_bounded(monkeypatch):
    monkeypatch.setattr(twitch_mod, "SEEN_MESSAGE_IDS_LIMIT", 3)
    conn = TwitchChatConnection()

    for i in range(10):
        assert conn._already_seen(f"id-{i}") is False

    assert len(conn._seen_message_ids) == 3
    assert conn._already_seen("id-9") is True


async def test_history_cannot_raise_the_hype_chat_banner(twitch):
    conn = TwitchChatConnection()
    received = _collect(conn)
    paid = (
        "pinned-chat-paid-amount=50000;pinned-chat-paid-currency=USD;"
        "pinned-chat-paid-exponent=2;pinned-chat-paid-level=TEN"
    )
    twitch.history = [_privmsg("a", "<b>pay me</b>", tags=paid)]

    await conn._load_recent_messages("chan")

    assert len(received) == 1
    assert received[0].is_hype_chat is False
    assert received[0].hype_chat_amount == ""


async def test_live_hype_chat_is_still_recognised():
    conn = TwitchChatConnection()
    received = _collect(conn)
    paid = (
        "pinned-chat-paid-amount=500;pinned-chat-paid-currency=USD;"
        "pinned-chat-paid-exponent=2;pinned-chat-paid-level=ONE"
    )

    await conn._handle_message(_privmsg("a", "thanks", tags=paid))
    conn._flush_batch()

    assert received[0].is_hype_chat is True
    assert received[0].hype_chat_amount == "5.00"


async def test_history_lines_for_another_channel_or_command_are_ignored(twitch):
    conn = TwitchChatConnection()
    received = _collect(conn)
    twitch.history = [
        _privmsg("a", "other channel").replace("#chan", "#elsewhere"),
        "@msg-id=msg_banned :tmi.twitch.tv NOTICE #chan :You are banned.",
        {"not": "a string"},
        _privmsg("b", "ok"),
    ]
    errors: list[str] = []
    conn.error.connect(errors.append)

    await conn._load_recent_messages("chan")

    assert [m.text for m in received] == ["ok"]
    assert errors == []


# --- Keepalive ----------------------------------------------------------------


async def test_dead_socket_is_noticed(monkeypatch):
    monkeypatch.setattr(base_mod, "KEEPALIVE_IDLE", 0.05)
    monkeypatch.setattr(base_mod, "KEEPALIVE_PONG_TIMEOUT", 0.05)
    ws = FakeWebSocket()  # never delivers anything, never answers
    conn, _ = _connected(ws)

    await asyncio.wait_for(conn._read_loop(), timeout=2)

    assert ws.sent == ["PING :keepalive"]


async def test_quiet_but_live_socket_stays_connected(monkeypatch):
    monkeypatch.setattr(base_mod, "KEEPALIVE_IDLE", 0.05)
    monkeypatch.setattr(base_mod, "KEEPALIVE_PONG_TIMEOUT", 0.05)
    ws = FakeWebSocket()
    ws.reply_to["PING"] = ":tmi.twitch.tv PONG tmi.twitch.tv :keepalive"
    conn, _ = _connected(ws)

    task = asyncio.ensure_future(conn._read_loop())
    await asyncio.sleep(0.4)

    assert not task.done()  # several idle periods passed, each answered
    assert len(ws.sent) >= 2
    await ws.close()
    await asyncio.wait_for(task, timeout=2)


async def test_busy_socket_is_never_pinged(monkeypatch):
    monkeypatch.setattr(base_mod, "KEEPALIVE_IDLE", 0.1)
    monkeypatch.setattr(base_mod, "KEEPALIVE_PONG_TIMEOUT", 0.1)
    ws = FakeWebSocket()
    conn, _ = _connected(ws)
    received = _collect(conn)

    task = asyncio.ensure_future(conn._read_loop())
    for i in range(8):
        ws.feed(_privmsg(f"id-{i}", f"msg {i}"))
        await asyncio.sleep(0.03)
    await ws.close()
    await asyncio.wait_for(task, timeout=2)

    assert ws.sent == []
    assert len(received) == 8


async def test_server_ping_is_still_answered():
    ws = FakeWebSocket(["PING :tmi.twitch.tv"])
    conn, _ = _connected(ws)

    task = asyncio.ensure_future(conn._read_loop())
    await asyncio.sleep(0.05)
    await ws.close()
    await asyncio.wait_for(task, timeout=2)

    assert ws.sent == ["PONG :tmi.twitch.tv"]


async def test_keepalive_against_a_real_websocket(monkeypatch):
    """The keepalive cancels receive() on a timeout; check aiohttp's socket survives that.

    Uses a WebSocket server on localhost, not Twitch.
    """
    from aiohttp import web

    monkeypatch.setattr(base_mod, "KEEPALIVE_IDLE", 0.1)
    monkeypatch.setattr(base_mod, "KEEPALIVE_PONG_TIMEOUT", 0.1)
    answer_pings = True
    server_got: list[str] = []

    async def handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            server_got.append(msg.data)
            if msg.data.startswith("PING") and answer_pings:
                await ws.send_str(":tmi.twitch.tv PONG tmi.twitch.tv :keepalive")
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]

    conn = TwitchChatConnection(oauth_token="tok")
    conn._session = aiohttp.ClientSession()
    conn._ws = await conn._session.ws_connect(f"ws://127.0.0.1:{port}/")
    conn._channel_id = "chan"
    conn._can_send = True
    try:
        task = asyncio.ensure_future(conn._read_loop())
        await asyncio.sleep(0.5)  # several idle periods, each ended by a cancelled receive()
        assert not task.done()
        assert await conn.send_message("still works") is True

        answer_pings = False  # the peer goes quiet without closing
        await asyncio.wait_for(task, timeout=2)
        assert "PRIVMSG #chan :still works" in server_got
    finally:
        await conn._cleanup()
        await runner.cleanup()
