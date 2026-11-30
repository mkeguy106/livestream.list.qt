"""Tests for the chat worker threads: reconnect loop, EventSub workers, cancellation."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any

import aiohttp
import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from livestream_list.chat import workers as workers_mod
from livestream_list.chat.connections import base as base_mod
from livestream_list.chat.connections.base import BaseChatConnection
from livestream_list.chat.workers import (
    AsyncTaskWorker,
    ChatConnectionWorker,
    EmoteFetchWorker,
    HypeTrainEventSubWorker,
    WhisperEventSubWorker,
    _SessionEnd,
    _TokenRejectedError,
)


@pytest.fixture
def qt_app() -> QCoreApplication:
    """The process-wide Qt application (a QApplication, so widget tests can share it)."""
    return QCoreApplication.instance() or QApplication([])


def _deliver_signals(app: QCoreApplication) -> None:
    """Signals emitted on a worker thread are queued to this one; run them."""
    app.sendPostedEvents()
    app.processEvents()


# --- Reconnect loop -----------------------------------------------------------


class _ScriptedConnection(BaseChatConnection):
    """Connection whose every attempt either connects and then drops, or fails outright."""

    def __init__(self, outcomes: list[bool]) -> None:
        super().__init__()
        self._outcomes = outcomes  # True = connects, then the socket drops
        self.attempts = 0
        self.worker: ChatConnectionWorker | None = None

    async def connect_to_channel(self, channel_id: str, **kwargs: object) -> None:
        connects = self._outcomes[self.attempts]
        self.attempts += 1
        if connects:
            self._set_connected(channel_id)
            self._reset_backoff()
        self._set_disconnected()
        if self.attempts == len(self._outcomes) and self.worker is not None:
            self.worker._should_stop = True  # script finished: end the test

    async def disconnect(self) -> None:  # type: ignore[override]
        pass

    async def send_message(self, text: str, reply_to_msg_id: str = "") -> bool:
        return True


@pytest.fixture
def fast_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base_mod, "INITIAL_RECONNECT_DELAY", 0.001)
    monkeypatch.setattr(base_mod, "MAX_RECONNECT_DELAY", 0.002)


async def _run_reconnect_loop(conn: _ScriptedConnection) -> tuple[list[bool], list[float]]:
    conn._reconnect_delay = base_mod.INITIAL_RECONNECT_DELAY
    worker = ChatConnectionWorker(conn, "chan")
    conn.worker = worker
    failed: list[bool] = []
    delays: list[float] = []
    worker.reconnect_failed.connect(lambda: failed.append(True))
    worker.reconnecting.connect(delays.append)
    await asyncio.wait_for(worker._run_with_reconnect(), timeout=5)
    return failed, delays


async def test_tab_survives_more_than_ten_successful_reconnects(fast_backoff):
    conn = _ScriptedConnection([True] * 25)

    failed, _ = await _run_reconnect_loop(conn)

    assert conn.attempts == 25
    assert failed == []


async def test_long_outage_keeps_retrying_at_the_capped_backoff(fast_backoff):
    conn = _ScriptedConnection([False] * 25)

    failed, delays = await _run_reconnect_loop(conn)

    assert conn.attempts == 25
    assert failed == []
    assert max(delays) <= base_mod.MAX_RECONNECT_DELAY * (1 + base_mod.RECONNECT_JITTER)


async def test_optional_attempt_limit_counts_only_consecutive_failures(fast_backoff):
    # Two failures, then an attempt that connects and drops, which starts the
    # count over (the drop is the first of the new run), then two more failures.
    # A lifetime count would have given up at the third attempt.
    conn = _ScriptedConnection([False, False, True, False, False, False, False, False])
    conn._max_reconnect_attempts = 3

    failed, _ = await _run_reconnect_loop(conn)

    assert conn.attempts == 5
    assert failed == [True]


async def test_connection_that_rules_out_reconnecting_reports_failure(fast_backoff):
    class _NoRetry(_ScriptedConnection):
        async def connect_to_channel(self, channel_id: str, **kwargs: object) -> None:
            self.attempts += 1
            self._should_reconnect = False

    conn = _NoRetry([])

    failed, _ = await _run_reconnect_loop(conn)

    assert conn.attempts == 1
    assert failed == [True]


# --- Whisper EventSub ---------------------------------------------------------


@pytest.fixture
def fast_eventsub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workers_mod, "EVENTSUB_RETRY_DELAY", 0.05)
    monkeypatch.setattr(workers_mod, "EVENTSUB_MAX_RETRY_DELAY", 0.1)


def _whisper_worker(outcomes: list[Any]) -> tuple[WhisperEventSubWorker, list[float]]:
    """A worker whose sessions end as scripted; the last outcome repeats."""
    worker = WhisperEventSubWorker("tok", "cid")
    calls: list[float] = []

    async def fake_user_id() -> str:
        return "123"

    async def fake_connect(session: Any, user_id: str) -> Any:
        outcome = outcomes[min(len(calls), len(outcomes) - 1)]
        calls.append(time.monotonic())
        await asyncio.sleep(0.001)  # ws connect + welcome + subscribe round trip
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    worker._get_user_id = fake_user_id  # type: ignore[method-assign]
    worker._connect_and_listen = fake_connect  # type: ignore[method-assign]
    return worker, calls


async def _run_for(worker: WhisperEventSubWorker, seconds: float) -> asyncio.Task[None]:
    task = asyncio.ensure_future(worker._run_eventsub())
    await asyncio.sleep(seconds)
    worker._should_stop = True
    return task


async def _finish(task: asyncio.Task[None]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("outcome", [_SessionEnd.RETRY, None, RuntimeError("boom")])
async def test_whisper_worker_backs_off_however_a_session_ends(fast_eventsub, outcome):
    worker, calls = _whisper_worker([outcome])

    task = await _run_for(worker, 0.4)
    await _finish(task)

    # Delays 0.05, 0.1, 0.1, 0.1: about five attempts, where there used to be hundreds
    assert 2 <= len(calls) <= 7
    assert calls[1] - calls[0] >= 0.045


async def test_whisper_worker_stops_when_twitch_refuses_the_subscription(fast_eventsub):
    worker, calls = _whisper_worker([_SessionEnd.GIVE_UP])

    await asyncio.wait_for(worker._run_eventsub(), timeout=1)

    assert len(calls) == 1


async def test_whisper_worker_reconnects_at_once_when_twitch_asks(fast_eventsub):
    worker, calls = _whisper_worker([_SessionEnd.RECONNECT, _SessionEnd.GIVE_UP])

    await asyncio.wait_for(worker._run_eventsub(), timeout=1)

    assert len(calls) == 2
    assert calls[1] - calls[0] < 0.04


async def test_whisper_worker_retries_user_id_until_the_network_is_up(fast_eventsub):
    worker, calls = _whisper_worker([_SessionEnd.GIVE_UP])
    lookups: list[int] = []

    async def flaky_user_id() -> str | None:
        lookups.append(1)
        return "123" if len(lookups) == 3 else None

    worker._get_user_id = flaky_user_id  # type: ignore[method-assign]

    await asyncio.wait_for(worker._run_eventsub(), timeout=2)

    assert len(lookups) == 3
    assert len(calls) == 1  # went on to connect once the lookup worked


async def test_whisper_worker_does_not_retry_a_rejected_token(fast_eventsub):
    worker, calls = _whisper_worker([_SessionEnd.RETRY])
    lookups: list[int] = []

    async def rejected() -> str | None:
        lookups.append(1)
        raise _TokenRejectedError

    worker._get_user_id = rejected  # type: ignore[method-assign]

    await asyncio.wait_for(worker._run_eventsub(), timeout=1)

    assert len(lookups) == 1
    assert calls == []


class _Frame:
    def __init__(self, msg_type: aiohttp.WSMsgType, payload: Any = None) -> None:
        self.type = msg_type
        self.data = json.dumps(payload) if payload is not None else None


def _welcome(keepalive: int = 10) -> dict[str, Any]:
    return {
        "metadata": {"message_type": "session_welcome"},
        "payload": {"session": {"id": "sess", "keepalive_timeout_seconds": keepalive}},
    }


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status

    async def text(self) -> str:
        return ""

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _EventSubSocket:
    """Welcome, then scripted frames, then silence."""

    def __init__(self, frames: list[_Frame] | None = None, keepalive: int = 10) -> None:
        self._frames = list(frames or [])
        self._keepalive = keepalive

    async def receive_json(self, **kwargs: Any) -> dict[str, Any]:
        return _welcome(self._keepalive)

    async def receive(self, timeout: float | None = None) -> _Frame:
        if self._frames:
            await asyncio.sleep(0.001)
            return self._frames.pop(0)
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    async def __aenter__(self) -> _EventSubSocket:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _EventSubSession:
    def __init__(self, socket: _EventSubSocket, subscribe_status: int = 202) -> None:
        self.socket = socket
        self.subscribe_status = subscribe_status
        self.posts: list[dict[str, Any]] = []
        self.post_delay = 0.0

    def ws_connect(self, *args: Any, **kwargs: Any) -> _EventSubSocket:
        return self.socket

    def post(self, url: str, json: Any = None, **kwargs: Any) -> Any:
        self.posts.append(json)
        if self.post_delay:
            return _SlowResponse(self.subscribe_status, self.post_delay)
        return _Response(self.subscribe_status)


class _SlowResponse(_Response):
    def __init__(self, status: int, delay: float) -> None:
        super().__init__(status)
        self._delay = delay

    async def __aenter__(self) -> _SlowResponse:
        await asyncio.sleep(self._delay)
        return self


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, _SessionEnd.GIVE_UP), (403, _SessionEnd.GIVE_UP), (429, _SessionEnd.RETRY)],
)
async def test_whisper_subscribe_status_decides_whether_to_retry(status, expected):
    worker = WhisperEventSubWorker("tok", "cid")
    session = _EventSubSession(_EventSubSocket(), subscribe_status=status)

    assert await worker._connect_and_listen(session, "123") is expected


async def test_whisper_revocation_ends_the_worker():
    revoked = _Frame(
        aiohttp.WSMsgType.TEXT,
        {
            "metadata": {"message_type": "revocation"},
            "payload": {"subscription": {"status": "authorization_revoked"}},
        },
    )
    worker = WhisperEventSubWorker("tok", "cid")
    session = _EventSubSession(_EventSubSocket([revoked]))

    assert await worker._connect_and_listen(session, "123") is _SessionEnd.GIVE_UP


def test_whisper_text_is_not_logged(caplog):
    secret = "meet me at the usual place"
    worker = WhisperEventSubWorker("tok", "cid")
    received: list[Any] = []
    worker.whisper_received.connect(received.append)
    notification = {
        "metadata": {"message_type": "notification"},
        "payload": {
            "event": {
                "from_user_id": "777",
                "from_user_name": "Alice",
                "from_user_login": "alice",
                "whisper_id": "w-1",
                "whisper": {"text": secret},
            }
        },
    }

    with caplog.at_level(logging.DEBUG):
        worker._handle_notification(notification)

    assert received[0].text == secret  # still delivered
    assert secret not in caplog.text
    assert "777" in caplog.text and str(len(secret)) in caplog.text


# --- Hype train EventSub ------------------------------------------------------


def _broadcasters(session: _EventSubSession) -> list[str]:
    return [post["condition"]["broadcaster_user_id"] for post in session.posts]


async def _hype_session(
    worker: HypeTrainEventSubWorker, session: _EventSubSession, seconds: float
) -> None:
    task = asyncio.ensure_future(worker._connect_and_listen(session))
    await asyncio.sleep(seconds)
    worker._should_stop = True
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_hype_subscribe_queued_before_the_welcome_is_not_dropped():
    """What ChatManager does: start the worker, then subscribe straight away."""
    worker = HypeTrainEventSubWorker("tok", "cid")
    session = _EventSubSession(_EventSubSocket())
    worker.subscribe_channel("twitch:somechannel", "4242")

    await _hype_session(worker, session, 0.05)

    assert _broadcasters(session) == ["4242"] * 3  # begin, progress, end
    assert worker._channels == {"twitch:somechannel": "4242"}


async def test_hype_subscribe_during_a_session_is_picked_up(monkeypatch):
    monkeypatch.setattr(workers_mod, "HYPE_TRAIN_POLL_INTERVAL", 0.02)
    worker = HypeTrainEventSubWorker("tok", "cid")
    session = _EventSubSession(_EventSubSocket())

    task = asyncio.ensure_future(worker._connect_and_listen(session))
    await asyncio.sleep(0.03)
    worker.subscribe_channel("twitch:late", "99")
    await asyncio.sleep(0.08)
    worker._should_stop = True
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert _broadcasters(session) == ["99"] * 3


async def test_hype_channels_are_resubscribed_on_a_new_session():
    worker = HypeTrainEventSubWorker("tok", "cid")
    worker._channels = {"twitch:a": "1"}
    worker.subscribe_channel("twitch:b", "2")
    session = _EventSubSession(_EventSubSocket())

    await _hype_session(worker, session, 0.05)

    assert sorted(set(_broadcasters(session))) == ["1", "2"]


async def test_hype_requests_are_applied_in_order():
    """Closing a tab and reopening it must leave the channel subscribed."""
    worker = HypeTrainEventSubWorker("tok", "cid")
    worker._channels = {"twitch:a": "1", "twitch:gone": "3"}
    worker.unsubscribe_channel("twitch:a")
    worker.subscribe_channel("twitch:a", "1")
    worker.unsubscribe_channel("twitch:gone")

    added = worker._apply_pending()

    assert worker._channels == {"twitch:a": "1"}
    assert added == {"twitch:a": "1"}


async def test_hype_unsubscribe_does_not_wait_for_subscribe_requests():
    """close_chat() runs on the GUI thread; it must not block on the worker's HTTP calls."""
    worker = HypeTrainEventSubWorker("tok", "cid")
    session = _EventSubSession(_EventSubSocket())
    session.post_delay = 0.3  # three slow POSTs per channel
    worker.subscribe_channel("twitch:slow", "5")

    task = asyncio.ensure_future(worker._connect_and_listen(session))
    await asyncio.sleep(0.05)  # the worker is now inside the first POST
    waited: list[float] = []

    def gui_thread() -> None:
        started = time.monotonic()
        worker.unsubscribe_channel("twitch:slow")
        waited.append(time.monotonic() - started)

    thread = threading.Thread(target=gui_thread)
    thread.start()
    await asyncio.get_running_loop().run_in_executor(None, thread.join, 2.0)
    worker._should_stop = True
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert waited and waited[0] < 0.1


async def test_hype_dead_session_is_noticed(monkeypatch):
    monkeypatch.setattr(workers_mod, "HYPE_TRAIN_POLL_INTERVAL", 0.02)
    worker = HypeTrainEventSubWorker("tok", "cid")
    # keepalive_timeout -10 puts the silence limit (keepalive + 10s grace) at zero
    session = _EventSubSession(_EventSubSocket(keepalive=-10))

    # Nothing arrives after the welcome: the session must end by itself
    await asyncio.wait_for(worker._connect_and_listen(session), timeout=1)


async def test_hype_live_session_is_not_dropped(monkeypatch):
    monkeypatch.setattr(workers_mod, "HYPE_TRAIN_POLL_INTERVAL", 0.02)
    worker = HypeTrainEventSubWorker("tok", "cid")
    session = _EventSubSession(_EventSubSocket())  # 10s keepalive, silent for 0.1s

    task = asyncio.ensure_future(worker._connect_and_listen(session))
    await asyncio.sleep(0.1)

    assert not task.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# --- Cancelling one-shot workers ----------------------------------------------


def test_async_task_worker_can_be_stopped_mid_request(qt_app):
    started = threading.Event()
    results: list[Any] = []

    async def slow_fetch() -> str:
        started.set()
        await asyncio.sleep(30)  # a fetch on a slow network
        return "done"

    worker = AsyncTaskWorker(slow_fetch)
    worker.result_ready.connect(results.append)
    worker.start()
    assert started.wait(2)

    worker.stop()

    assert worker.wait(2000), "worker did not stop"
    _deliver_signals(qt_app)
    assert results == []


def test_async_task_worker_stopped_before_it_starts_does_no_work():
    ran: list[bool] = []

    async def fetch() -> None:
        ran.append(True)

    worker = AsyncTaskWorker(fetch)
    worker.stop()
    worker.start()

    assert worker.wait(2000)
    assert ran == []


def test_async_task_worker_still_delivers_results_and_errors(qt_app):
    async def ok() -> str:
        return "value"

    async def bad() -> None:
        raise ValueError("nope")

    results: list[Any] = []
    errors: list[str] = []
    for task in (ok, bad, lambda: "sync value"):
        worker = AsyncTaskWorker(task, error_log_level=logging.DEBUG)
        worker.result_ready.connect(results.append)
        worker.error_occurred.connect(errors.append)
        worker.start()
        assert worker.wait(2000)
        _deliver_signals(qt_app)

    assert results == ["value", "sync value"]
    assert errors == ["nope"]


def test_emote_fetch_worker_can_be_stopped_mid_request(qt_app, monkeypatch):
    started = threading.Event()

    async def slow_emotes(self: EmoteFetchWorker, channel_id: str) -> list[Any]:
        started.set()
        await asyncio.sleep(30)
        return []

    monkeypatch.setattr(EmoteFetchWorker, "_fetch_channel_emotes", slow_emotes)
    worker = EmoteFetchWorker("kick:chan", "kick", "chan", providers=[])
    fetched: list[Any] = []
    worker.emotes_fetched.connect(lambda key, emotes: fetched.append(key))
    worker.start()
    assert started.wait(2)

    worker.stop()

    assert worker.wait(2000), "worker did not stop"
    _deliver_signals(qt_app)
    assert fetched == []


def test_emote_fetch_worker_still_emits_what_it_fetched(qt_app, monkeypatch):
    async def emotes(self: EmoteFetchWorker, channel_id: str) -> list[Any]:
        return ["emote"]

    monkeypatch.setattr(EmoteFetchWorker, "_fetch_channel_emotes", emotes)
    worker = EmoteFetchWorker("kick:chan", "kick", "chan", providers=[])
    fetched: list[Any] = []
    worker.emotes_fetched.connect(lambda key, found: fetched.append((key, found)))
    worker.start()

    assert worker.wait(2000)
    _deliver_signals(qt_app)
    assert fetched == [("kick:chan", ["emote"])]
