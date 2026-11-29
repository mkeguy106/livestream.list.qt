"""Tests for ChatManager: send reporting, shutdown, per-channel cleanup, mentions.

A real ChatManager is built against temporary HOME/XDG directories. The chat
connection is a fake, run by the real worker thread.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QThread
from PySide6.QtWidgets import QApplication

from livestream_list.chat import manager as manager_mod
from livestream_list.chat.connections.base import BaseChatConnection
from livestream_list.chat.manager import NOT_CONNECTED_ERROR, ChatManager
from livestream_list.chat.models import ChatBadge, ChatEmote, ChatMessage, ChatUser
from livestream_list.chat.workers import AsyncTaskWorker, EmoteFetchWorker
from livestream_list.core.models import Livestream, StreamPlatform
from livestream_list.core.settings import Settings

KEY = "twitch:testuser"


class FakeConnection(BaseChatConnection):
    """Connects at once and stays connected until its worker is stopped."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._nick = "joe"
        self._display_name = "Joe"
        self.send_result: bool | Exception = True
        self.sent: list[str] = []
        self.cleanup_delay = 0.0  # how long closing the socket takes

    async def connect_to_channel(self, channel_id: str, **kwargs: object) -> None:
        self._set_connected(channel_id)
        try:
            await asyncio.Event().wait()
        finally:
            if self.cleanup_delay:
                await asyncio.sleep(self.cleanup_delay)
            self._set_disconnected()

    async def disconnect(self) -> None:  # type: ignore[override]
        pass

    async def send_message(self, text: str, reply_to_msg_id: str = "") -> bool:
        self.sent.append(text)
        if isinstance(self.send_result, Exception):
            raise self.send_result
        if not self.send_result:
            self._emit_error("Twitch said no")
        return self.send_result


@pytest.fixture
def qt_app() -> QCoreApplication:
    """The process-wide Qt application (a QApplication, so widget tests can share it)."""
    return QCoreApplication.instance() or QApplication([])


def pump(app: QCoreApplication, condition: Callable[[], bool], timeout: float = 3.0) -> bool:
    """Run the event loop until ``condition`` holds (signals from threads arrive queued)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    return condition()


def settle(app: QCoreApplication, seconds: float = 0.15) -> None:
    """Run the event loop for a while, for asserting that something did NOT happen."""
    pump(app, lambda: False, timeout=seconds)


@pytest.fixture
def manager(
    qt_app: QCoreApplication, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ChatManager]:
    for var in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(var, str(tmp_path / var.lower()))
    settings = Settings()
    settings.chat.builtin.show_emotes = False  # no emote downloads
    settings.chat.builtin.show_socials_banner = False
    monkeypatch.setattr(settings, "save", lambda *args, **kwargs: None)  # no keyring, no disk
    mgr = ChatManager(settings)
    # Badge and emote images are fetched on demand; never start a download here
    monkeypatch.setattr(mgr._emote_cache, "_start_downloads", lambda: None)
    mgr.fakes = []  # type: ignore[attr-defined]

    def create_connection(platform: StreamPlatform) -> FakeConnection:
        conn = FakeConnection(parent=mgr)
        mgr.fakes.append(conn)  # type: ignore[attr-defined]
        return conn

    monkeypatch.setattr(mgr, "_create_connection", create_connection)
    try:
        yield mgr
    finally:
        mgr.disconnect_all()
        assert not [t for t in mgr.findChildren(QThread) if t.isRunning()]
        # Destroy it now, on this thread. Left to the garbage collector it can be
        # collected from whichever worker thread of a later test triggers a pass.
        shiboken6.delete(mgr)


def open_fake_chat(mgr: ChatManager, app: QCoreApplication, livestream: Livestream) -> Any:
    """Open a chat on the fake connection, without the emote and banner fetches."""
    key = livestream.stream_key
    mgr._livestreams[key] = livestream
    mgr._start_connection(key, livestream)
    assert pump(app, lambda: mgr.is_connected(key)), "fake chat did not connect"
    return mgr._connections[key]


def _message(text: str, sender: str = "bob") -> ChatMessage:
    return ChatMessage(
        id=f"id-{text}",
        user=ChatUser(id="7", name=sender, display_name=sender, platform=StreamPlatform.TWITCH),
        text=text,
        timestamp=datetime.now(timezone.utc),
        platform=StreamPlatform.TWITCH,
    )


class Recorder:
    """Collects what the manager tells the UI about one channel."""

    def __init__(self, mgr: ChatManager) -> None:
        self.errors: list[tuple[str, str]] = []
        self.texts: list[str] = []
        mgr.chat_error.connect(lambda key, message: self.errors.append((key, message)))
        mgr.messages_received.connect(
            lambda key, messages: self.texts.extend(m.text for m in messages)
        )


# --- Sending ------------------------------------------------------------------


def test_send_with_no_connection_tells_the_user(manager, qt_app):
    seen = Recorder(manager)

    manager.send_message(KEY, "hello")
    settle(qt_app)

    assert seen.errors == [(KEY, NOT_CONNECTED_ERROR)]
    assert seen.texts == []


def test_send_while_reconnecting_tells_the_user(manager, qt_app, twitch_livestream):
    conn = open_fake_chat(manager, qt_app, twitch_livestream)
    seen = Recorder(manager)
    conn._is_connected = False  # the socket dropped; the worker is between attempts

    manager.send_message(KEY, "hello")
    settle(qt_app)

    assert seen.errors == [(KEY, NOT_CONNECTED_ERROR)]
    assert seen.texts == []
    assert conn.sent == []


def test_sent_message_is_echoed(manager, qt_app, twitch_livestream):
    conn = open_fake_chat(manager, qt_app, twitch_livestream)
    seen = Recorder(manager)

    manager.send_message(KEY, "hello")

    assert pump(qt_app, lambda: seen.texts == ["hello"])
    assert conn.sent == ["hello"]
    assert seen.errors == []


def test_rejected_message_is_not_echoed_as_if_it_was_sent(manager, qt_app, twitch_livestream):
    conn = open_fake_chat(manager, qt_app, twitch_livestream)
    conn.send_result = False
    seen = Recorder(manager)

    manager.send_message(KEY, "hello")

    assert pump(qt_app, lambda: bool(seen.errors))
    settle(qt_app)
    assert seen.errors == [(KEY, "Twitch said no")]
    assert seen.texts == []


def test_send_that_raises_tells_the_user(manager, qt_app, twitch_livestream):
    conn = open_fake_chat(manager, qt_app, twitch_livestream)
    conn.send_result = RuntimeError("socket exploded")
    seen = Recorder(manager)

    manager.send_message(KEY, "hello")

    assert pump(qt_app, lambda: bool(seen.errors))
    settle(qt_app)
    assert seen.errors == [(KEY, "Failed to send message: socket exploded")]
    assert seen.texts == []


def test_send_failure_is_reported_on_the_gui_thread(manager, qt_app, twitch_livestream):
    conn = open_fake_chat(manager, qt_app, twitch_livestream)
    conn.send_result = RuntimeError("boom")
    threads: list[int] = []
    manager.chat_error.connect(lambda key, message: threads.append(threading.get_ident()))

    manager.send_message(KEY, "hello")

    assert pump(qt_app, lambda: bool(threads))
    assert threads == [threading.get_ident()]


def test_connection_settings_change_is_passed_on_for_saving(manager, qt_app, twitch_livestream):
    conn = open_fake_chat(manager, qt_app, twitch_livestream)
    saves: list[bool] = []
    manager.settings_changed.connect(lambda: saves.append(True))

    conn.settings_changed.emit()  # what the Kick connection does after a token refresh

    assert pump(qt_app, lambda: saves == [True])


# --- Whisper logging ----------------------------------------------------------


def test_whisper_text_is_not_logged(manager, caplog):
    secret = "the launch code is 0000"
    incoming = _message(secret, sender="alice")
    incoming.id = "whisper-1"
    incoming.is_whisper = True

    with caplog.at_level(logging.DEBUG):
        manager._on_eventsub_whisper(incoming)
        manager.send_whisper("42", "Alice", secret)

    assert secret not in caplog.text
    assert secret[:10] not in caplog.text
    assert f"({len(secret)} chars)" in caplog.text


# --- Mentions -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "is_mention"),
    [
        ("@joe hi", True),
        ("hey @Joe!", True),
        ("thanks @joe, appreciated", True),
        ("@joe", True),
        ("@joey123 hi", False),
        ("@joe_smith hi", False),
        ("joe without the at sign", False),
    ],
)
def test_mention_needs_the_whole_name(manager, qt_app, twitch_livestream, text, is_mention):
    open_fake_chat(manager, qt_app, twitch_livestream)  # our nick there is "joe"
    mentions: list[str] = []
    manager.mention_received.connect(lambda key, msg: mentions.append(msg.text))

    processed = manager._process_messages(KEY, [_message(text)])

    assert processed[0].is_mention is is_mention
    assert mentions == ([text] if is_mention else [])


# --- Closing a chat -----------------------------------------------------------


def _fill_channel_state(mgr: ChatManager, key: str) -> None:
    badge = ChatBadge(id="subscriber/3", name="subscriber", image_url="")
    msg = _message("hi")
    msg.user.badges.append(badge)
    mgr._on_badges_fetched(key, {"subscriber/3": ("https://example.com/sub3.png", "3-Month")})
    mgr._on_emotes_fetched(
        key, [ChatEmote(id="1", name="KEKW", url_template="https://example.com/1", provider="7tv")]
    )
    mgr._queued_badge_urls.setdefault(key, set()).add("vip/1")
    mgr._process_messages(key, [msg])
    mgr._on_messages_received(key, [_message("still queued")])


def _per_channel_maps(mgr: ChatManager) -> dict[str, Any]:
    return {
        "badge_url_map": mgr._badge_url_map,
        "badge_image_sets": mgr._badge_image_sets,
        "badges_fetched_at": mgr._badges_fetched_at,
        "queued_badge_urls": mgr._queued_badge_urls,
        "pending_messages": mgr._pending_messages,
        "channel_emote_maps": mgr._channel_emote_maps,
        "resolved_emote_maps": mgr._resolved_emote_maps,
        "channel_emotes_fetched_at": mgr._channel_emotes_fetched_at,
    }


def test_close_chat_drops_all_per_channel_state(manager, qt_app, twitch_livestream):
    open_fake_chat(manager, qt_app, twitch_livestream)
    _fill_channel_state(manager, KEY)
    assert all(KEY in m for m in _per_channel_maps(manager).values())  # the test is not vacuous

    manager.close_chat(KEY)
    settle(qt_app)  # lets the flush timer run: it must not rebuild anything

    left_behind = [name for name, m in _per_channel_maps(manager).items() if KEY in m]
    assert left_behind == []


def test_results_arriving_after_close_do_not_bring_the_state_back(
    manager, qt_app, twitch_livestream
):
    open_fake_chat(manager, qt_app, twitch_livestream)
    seen = Recorder(manager)
    manager.close_chat(KEY)

    # Signals that were already queued when the chat closed
    manager._on_messages_received(KEY, [_message("late")])
    manager._on_badges_fetched(KEY, {"subscriber/3": ("https://example.com/s.png", "3-Month")})
    manager._on_emotes_fetched(
        KEY, [ChatEmote(id="1", name="KEKW", url_template="https://example.com/1", provider="7tv")]
    )
    settle(qt_app)

    assert [name for name, m in _per_channel_maps(manager).items() if KEY in m] == []
    assert seen.texts == []


def _run_deferred_deletes(app: QCoreApplication) -> None:
    app.processEvents()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def test_closed_chat_worker_and_connection_are_deleted(manager, qt_app, twitch_livestream):
    conn = open_fake_chat(manager, qt_app, twitch_livestream)
    worker = manager._workers[KEY]

    manager.close_chat(KEY)
    assert worker.wait(2000)
    _run_deferred_deletes(qt_app)

    assert not shiboken6.isValid(worker)
    assert not shiboken6.isValid(conn)


def test_worker_still_closing_is_deleted_only_after_it_finishes(manager, qt_app, twitch_livestream):
    conn = open_fake_chat(manager, qt_app, twitch_livestream)
    conn.cleanup_delay = 0.8  # slower than close_chat() is willing to wait
    worker = manager._workers[KEY]

    manager.close_chat(KEY)
    _run_deferred_deletes(qt_app)

    assert worker.isRunning()  # deleting it now would abort the process
    assert shiboken6.isValid(worker) and shiboken6.isValid(conn)
    assert worker.wait(3000)
    _run_deferred_deletes(qt_app)
    assert not shiboken6.isValid(worker)
    assert not shiboken6.isValid(conn)


def test_relogin_does_not_leave_the_old_worker_and_connection_behind(
    manager, qt_app, twitch_livestream
):
    old_conn = open_fake_chat(manager, qt_app, twitch_livestream)
    old_worker = manager._workers[KEY]

    manager._reconnect_platform(StreamPlatform.TWITCH, True)
    assert old_worker.wait(2000)
    _run_deferred_deletes(qt_app)

    assert not shiboken6.isValid(old_worker)
    assert not shiboken6.isValid(old_conn)
    assert pump(qt_app, lambda: manager.is_connected(KEY))  # the replacement is up
    assert manager._connections[KEY] is not old_conn


# --- Shutdown -----------------------------------------------------------------


async def _never_finishes() -> None:
    await asyncio.sleep(3600)


def _start_in_flight_workers(mgr: ChatManager, monkeypatch: pytest.MonkeyPatch) -> list[QThread]:
    """One of each kind of thread the manager can own at quit."""
    monkeypatch.setattr(EmoteFetchWorker, "_fetch_all", lambda self: _never_finishes())

    mgr._global_emote_worker = AsyncTaskWorker(_never_finishes, parent=mgr)
    mgr._user_emote_worker = AsyncTaskWorker(_never_finishes, parent=mgr)
    mgr._socials_fetch_workers["kick:other"] = AsyncTaskWorker(_never_finishes, parent=mgr)
    mgr._sub_anniversary_workers["kick:other"] = AsyncTaskWorker(_never_finishes, parent=mgr)
    untracked = AsyncTaskWorker(_never_finishes, parent=mgr)  # e.g. a standalone whisper send
    mgr._emote_fetch_workers["kick:other"] = EmoteFetchWorker(
        "kick:other", "kick", "other", providers=[], parent=mgr
    )
    threads: list[QThread] = [
        mgr._global_emote_worker,
        mgr._user_emote_worker,
        mgr._socials_fetch_workers["kick:other"],
        mgr._sub_anniversary_workers["kick:other"],
        untracked,
        mgr._emote_fetch_workers["kick:other"],
    ]
    for thread in threads:
        thread.start()
    return threads


def test_disconnect_all_stops_every_thread_the_manager_owns(
    manager, qt_app, twitch_livestream, monkeypatch
):
    open_fake_chat(manager, qt_app, twitch_livestream)
    threads = _start_in_flight_workers(manager, monkeypatch)
    threads.append(manager._workers[KEY])
    assert all(t.isRunning() for t in threads)

    started = time.monotonic()
    manager.disconnect_all()
    elapsed = time.monotonic() - started

    assert [type(t).__name__ for t in threads if t.isRunning()] == []
    assert elapsed < 2.0


def test_disconnect_all_waits_for_a_worker_close_chat_gave_up_on(
    manager, qt_app, twitch_livestream
):
    conn = open_fake_chat(manager, qt_app, twitch_livestream)
    conn.cleanup_delay = 0.8
    worker = manager._workers[KEY]
    manager.close_chat(KEY)  # waits 500ms, then moves on with the worker still closing
    assert worker.isRunning()
    assert KEY not in manager._workers  # no longer tracked anywhere

    manager.disconnect_all()

    assert not worker.isRunning()


def test_disconnect_all_gives_up_on_a_stuck_thread_after_the_timeout(
    manager, qt_app, monkeypatch, caplog
):
    monkeypatch.setattr(manager_mod, "SHUTDOWN_TIMEOUT", 0.2)
    release = threading.Event()
    stuck = AsyncTaskWorker(lambda: release.wait(10), parent=manager)  # sync: cannot be cancelled
    quick = [AsyncTaskWorker(_never_finishes, parent=manager) for _ in range(5)]
    for thread in [stuck, *quick]:
        thread.start()

    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        manager.disconnect_all()
    elapsed = time.monotonic() - started
    release.set()
    assert stuck.wait(2000)  # so the test process itself ends cleanly

    assert elapsed < 1.0  # the timeout bounds the total, not each thread
    assert not any(t.isRunning() for t in quick)
    assert "AsyncTaskWorker did not stop" in caplog.text


QUIT_SCRIPT = """
import asyncio, sys
from PySide6.QtCore import QCoreApplication, QTimer
from livestream_list.chat.manager import ChatManager
from livestream_list.chat.workers import AsyncTaskWorker
from livestream_list.core.settings import Settings

app = QCoreApplication(sys.argv)
settings = Settings()
settings.chat.builtin.show_emotes = False
settings.save = lambda *a, **k: None
manager = ChatManager(settings, parent=app)

async def slow_fetch():  # an emote or socials fetch on a slow network
    await asyncio.sleep(30)

worker = AsyncTaskWorker(slow_fetch, parent=manager)
worker.start()

def quit_app():
    manager.disconnect_all()
    app.quit()

QTimer.singleShot(200, quit_app)
rc = app.exec()
print("event loop exited", rc, flush=True)
sys.exit(rc)
"""


def test_quit_with_a_fetch_in_flight_does_not_abort(tmp_path):
    """The whole point: Qt aborts the process if a QThread is destroyed while running."""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    for var in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        env[var] = str(tmp_path / var.lower())

    result = subprocess.run(
        [sys.executable, "-c", QUIT_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert "event loop exited 0" in result.stdout
    assert "Destroyed while thread" not in result.stderr
    assert result.returncode == 0, result.stderr[-2000:]
