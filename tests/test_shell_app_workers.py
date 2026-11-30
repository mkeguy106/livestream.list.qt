"""Tests for the application shell's background work.

`Application` is a QApplication subclass and only one of those can exist, so
these tests run its methods against a small QObject carrying just the state
they use. The methods themselves are the real ones.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import asyncio
import gc
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication

from livestream_list.core.models import StreamPlatform
from livestream_list.core.settings import Settings
from livestream_list.gui import app as app_module
from livestream_list.gui.app import Application, AsyncWorker, describe_refresh_errors


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        app.shutdown()
        app = None
    return app or QApplication([])


def pump_until(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never became true"
        QCoreApplication.processEvents()
        time.sleep(0.005)
    flush()


def flush() -> None:
    """Deliver queued signals and run deferred deletes."""
    for _ in range(3):
        QCoreApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class FakeMonitor:
    def __init__(self) -> None:
        self.channels: list[object] = []
        self.livestreams: list[object] = []
        self.refreshes = 0
        self.refresh_seconds = 0.0
        self.refresh_error: Exception | None = None
        self.load_error: Exception | None = None
        self.saves = 0
        self.session_resets = 0
        self.session_closes = 0
        self.close_seconds = 0.0
        self.on_refresh_start = lambda: None

    async def refresh(self) -> None:
        self.refreshes += 1
        self.on_refresh_start()
        await asyncio.sleep(self.refresh_seconds)
        if self.refresh_error:
            raise self.refresh_error

    async def load_channels(self) -> None:
        if self.load_error:
            raise self.load_error

    async def save_channels(self) -> None:
        self.saves += 1

    def reset_all_sessions(self) -> None:
        self.session_resets += 1

    async def close_all_sessions(self) -> None:
        self.session_closes += 1
        await asyncio.sleep(self.close_seconds)


class Shell(QObject):
    """The slice of Application these methods touch."""

    refresh_complete = Signal()
    refresh_error = Signal(str)
    _twitch_browser_token_found = Signal(str)

    start_async_init = Application.start_async_init
    refresh = Application.refresh
    save_channels = Application.save_channels
    refresh_twitch_browser_token = Application.refresh_twitch_browser_token
    _start_refresh = Application._start_refresh
    _start_queued_refresh = Application._start_queued_refresh
    _track_worker = Application._track_worker
    _cleanup_worker = Application._cleanup_worker
    _find_twitch_browser_token = Application._find_twitch_browser_token
    _on_twitch_browser_token_found = Application._on_twitch_browser_token_found
    _launch_stream = Application._launch_stream

    def __init__(self, monitor: FakeMonitor) -> None:
        super().__init__()
        self.monitor = monitor
        self.settings = Settings()
        self.streamlink = None
        self.main_window = None
        self._chat_window = None
        self._active_workers: list[AsyncWorker] = []
        self._refresh_in_progress = False
        self._queued_refresh = None
        self._twitch_token_lookup_running = False
        self.settings_saves = 0
        self.events: list[str] = []
        self.refresh_error.connect(lambda message: self.events.append(f"error: {message}"))
        self._twitch_browser_token_found.connect(self._on_twitch_browser_token_found)

    def save_settings(self) -> None:
        self.settings_saves += 1

    def worker_children(self) -> list[QObject]:
        return [child for child in self.children() if isinstance(child, AsyncWorker)]


@pytest.fixture
def shell(qapp):
    return Shell(FakeMonitor())


# --- garbage collector guard -----------------------------------------------------


def test_gc_stays_off_until_the_last_overlapping_pause_ends():
    # gc.disable() is process-wide. With two workers running, the first one
    # to finish called gc.enable() and took the protection away from the
    # other, which the guard exists to prevent a crash in.
    assert gc.isenabled()
    app_module._pause_gc()
    app_module._pause_gc()
    try:
        app_module._resume_gc()
        assert not gc.isenabled()
    finally:
        app_module._resume_gc()
    assert gc.isenabled()


def test_gc_guard_leaves_collection_off_if_it_was_off_before():
    gc.disable()
    try:
        app_module._pause_gc()
        app_module._resume_gc()
        assert not gc.isenabled()
    finally:
        gc.enable()


def test_short_worker_finishing_does_not_reenable_gc_under_a_running_one(qapp):
    seen: list[bool] = []
    release = threading.Event()

    async def long_running() -> None:
        while not release.is_set():
            await asyncio.sleep(0.01)
        seen.append(gc.isenabled())

    async def short() -> None:
        return None

    parent = QObject()
    slow = AsyncWorker(long_running, parent=parent)
    quick = AsyncWorker(short, parent=parent)
    slow.start()
    quick.start()
    assert quick.wait(5000)
    release.set()
    assert slow.wait(5000)
    flush()

    assert seen == [False]
    assert gc.isenabled()


# --- worker lifetime -----------------------------------------------------------------


def test_finished_workers_are_released(shell):
    # One finished QThread used to pile up under the application for every
    # refresh and every save, for the life of the process.
    shell.save_channels()
    shell.refresh()
    pump_until(lambda: not shell._active_workers)

    assert shell.monitor.saves == 1
    assert shell.monitor.refreshes == 1
    assert shell.worker_children() == []


def test_failed_worker_is_released_too(shell):
    shell.monitor.refresh_error = RuntimeError("boom")

    shell.refresh()
    pump_until(lambda: not shell._active_workers)

    assert shell.worker_children() == []
    assert shell._refresh_in_progress is False


def test_worker_stays_tracked_until_its_thread_has_ended(shell):
    # cleanup() on quit waits for the workers it knows about. A worker that
    # dropped off the list when its result arrived, while its thread was
    # still closing sessions, could be destroyed mid-run.
    tracked_at_result: list[bool] = []
    shell.refresh_complete.connect(lambda: tracked_at_result.append(bool(shell._active_workers)))

    shell.refresh()
    pump_until(lambda: not shell._active_workers)

    assert tracked_at_result == [True]


def test_saving_channels_does_not_touch_the_api_sessions(shell):
    # A save makes no HTTP calls. Given the monitor, its worker reset and
    # closed every API client's session, including the ones a refresh on
    # another thread was in the middle of using.
    shell.save_channels()
    pump_until(lambda: not shell._active_workers)

    assert shell.monitor.saves == 1
    assert shell.monitor.session_resets == 0
    assert shell.monitor.session_closes == 0


# --- refresh outcome --------------------------------------------------------------------


def test_refresh_error_is_reported_after_the_callers_callback(shell):
    # The window's callback sets the status bar to "Ready". Called after the
    # error was reported, it wiped the warning the moment it appeared.
    shell.monitor.livestreams = [
        SimpleNamespace(
            error_message="rate limited",
            channel=SimpleNamespace(platform=StreamPlatform.KICK),
        )
    ]

    shell.refresh(on_complete=lambda: shell.events.append("ready"))
    pump_until(lambda: not shell._active_workers)

    assert shell.events == [
        "ready",
        "error: Could not update Kick: rate limited. Showing last known status.",
    ]


def test_failed_refresh_is_reported_after_the_callers_callback(shell):
    shell.monitor.refresh_error = RuntimeError("no network")

    shell.refresh(on_complete=lambda: shell.events.append("ready"))
    pump_until(lambda: not shell._active_workers)

    assert shell.events == [
        "ready",
        "error: Could not check your channels: no network. Showing last known status.",
    ]


# --- wording of refresh problems ----------------------------------------------------


def test_refresh_problem_names_the_platform_properly_and_puts_the_reason_last():
    text = describe_refresh_errors(
        [(StreamPlatform.YOUTUBE, "HTTP 503")] * 3, {StreamPlatform.YOUTUBE: 3}
    )

    assert text == "Could not update YouTube: HTTP 503. Showing last known status."


def test_refresh_problem_says_when_only_some_channels_failed():
    text = describe_refresh_errors(
        [(StreamPlatform.TWITCH, "GraphQL error")] * 2,
        {StreamPlatform.TWITCH: 40, StreamPlatform.KICK: 5},
    )

    assert text == (
        "Could not update 2 of 40 Twitch channels: GraphQL error. Showing last known status."
    )


def test_refresh_problem_lists_every_platform_with_its_commonest_reason():
    errors = [
        (StreamPlatform.KICK, "timed out."),
        (StreamPlatform.TWITCH, "HTTP 500"),
        (StreamPlatform.TWITCH, "HTTP 503"),
        (StreamPlatform.TWITCH, "HTTP 503"),
    ]

    text = describe_refresh_errors(errors, {StreamPlatform.TWITCH: 3, StreamPlatform.KICK: 1})

    assert text == (
        "Could not update Twitch (HTTP 503) or Kick (timed out). Showing last known status."
    )


def test_no_refresh_errors_means_no_text():
    assert describe_refresh_errors([], {StreamPlatform.TWITCH: 3}) == ""


# --- startup: stored Twitch browser token ---------------------------------------------


class _TokenShell(Shell):
    drop_malformed_twitch_browser_token = Application.drop_malformed_twitch_browser_token


def test_stored_browser_token_of_the_wrong_shape_is_cleared_at_startup(qapp):
    shell = _TokenShell(FakeMonitor())
    shell.settings.twitch.browser_auth_token = "Mozilla/5.0 (not a token)"

    shell.drop_malformed_twitch_browser_token()

    assert shell.settings.twitch.browser_auth_token == ""
    assert shell.settings_saves == 1


def test_stored_browser_token_of_the_right_shape_is_kept(qapp):
    shell = _TokenShell(FakeMonitor())
    token = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5"
    shell.settings.twitch.browser_auth_token = token

    shell.drop_malformed_twitch_browser_token()

    assert shell.settings.twitch.browser_auth_token == token
    assert shell.settings_saves == 0


def test_no_stored_browser_token_is_left_alone(qapp):
    shell = _TokenShell(FakeMonitor())

    shell.drop_malformed_twitch_browser_token()

    assert shell.settings_saves == 0


# --- startup: settings that could not be read -------------------------------------------


def test_settings_load_problems_are_shown_once_as_plain_text(qapp, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox

    shown: list[tuple[str, str, Qt.TextFormat]] = []
    monkeypatch.setattr(
        QMessageBox,
        "exec",
        lambda box: shown.append((box.windowTitle(), box.text(), box.textFormat())),
    )
    problem = "Could not read settings from /x/settings.json (<b>ValueError</b>: bad)."
    monkeypatch.setattr(app_module.settings_module, "LOAD_PROBLEMS", [problem])

    assert app_module.show_settings_load_problems() is True
    assert app_module.show_settings_load_problems() is False

    assert shown == [("Settings Could Not Be Read", problem, Qt.TextFormat.PlainText)]


def test_nothing_is_shown_when_settings_loaded_fine(qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "exec", lambda box: pytest.fail("no box expected"))
    monkeypatch.setattr(app_module.settings_module, "LOAD_PROBLEMS", [])

    assert app_module.show_settings_load_problems() is False


# --- launches nobody is watching ---------------------------------------------------------


class _FailingLauncher:
    last_error = 'Streamlink was not found: looked for "streamlink" on the PATH.'

    def launch(self, livestream):
        return None

    def is_playing(self, key):
        return False


class _LaunchShell(Shell):
    background_launch_failed = Signal(str, str)
    _on_background_launch_failed = Application._on_background_launch_failed
    _on_notification_open_stream_ui = Application._on_notification_open_stream_ui
    open_builtin_chat = lambda self, livestream: None  # noqa: E731


def test_auto_play_that_cannot_start_says_why_and_does_not_claim_to_play(qapp):
    # The status bar used to read "Playing <name>" after a launch that
    # started nothing.
    shell = _LaunchShell(FakeMonitor())
    shell.streamlink = _FailingLauncher()
    statuses: list[str] = []
    shell.main_window = SimpleNamespace(
        set_status=statuses.append, refresh_stream_list=lambda: None
    )
    shell.background_launch_failed.connect(shell._on_background_launch_failed)
    channel = SimpleNamespace(display_name="Somebody", channel_id="somebody")
    livestream = SimpleNamespace(channel=channel, stream_key="twitch:somebody")

    shell._launch_stream(livestream)
    shell._on_notification_open_stream_ui(livestream)
    flush()

    assert statuses == [f"Could not play Somebody: {_FailingLauncher.last_error}"]


class _SlowLauncher:
    last_error = ""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.launched_on: list[bool] = []  # True when off the calling thread

    def launch(self, livestream):
        self.launched_on.append(threading.current_thread() is not threading.main_thread())
        self.release.wait(5)
        return None

    def is_playing(self, key):
        return False


class _AutoPlayShell(_LaunchShell):
    stream_online = Signal(object)
    open_stream_requested = Signal(object)
    notification_bridge = None
    _on_stream_online = Application._on_stream_online
    _auto_launch = Application._auto_launch


def test_auto_play_does_not_hold_up_the_refresh_that_found_the_stream(qapp):
    # The online callback runs on the refresh worker's event loop while other
    # platforms are still being asked. Launching there blocked the loop for
    # as long as the launch took, and those requests timed out.
    shell = _AutoPlayShell(FakeMonitor())
    shell.streamlink = _SlowLauncher()
    shell.settings.streamlink.auto_play_enabled = True
    shown: list[object] = []
    shell.open_stream_requested.connect(shown.append)
    channel = SimpleNamespace(display_name="Somebody", channel_id="somebody", auto_launch=True)
    livestream = SimpleNamespace(
        channel=channel, stream_key="twitch:somebody", display_name="Somebody"
    )

    shell._on_stream_online(livestream)  # returns while the launch is still blocked

    pump_until(lambda: shell.streamlink.launched_on)
    assert shell.streamlink.launched_on == [True]
    assert shown == []
    shell.streamlink.release.set()
    pump_until(lambda: shown)
    assert shown == [livestream]


def test_manual_refresh_during_a_refresh_runs_one_more_afterwards(shell):
    # It used to answer "Ready" at once and do nothing, so channels imported
    # or restored during a refresh waited for the next timer tick.
    shell.monitor.refresh_seconds = 0.15

    shell.refresh(on_complete=lambda: shell.events.append("first"))
    shell.refresh(on_complete=lambda: shell.events.append("second"))
    shell.refresh(on_complete=lambda: shell.events.append("third"))
    assert shell.events == []

    pump_until(lambda: shell.monitor.refreshes == 2 and not shell._active_workers)

    assert shell.events == ["first", "second", "third"]
    assert shell.monitor.refreshes == 2


def test_queued_refresh_waits_for_the_previous_worker_thread_to_end(shell):
    # After reporting its result a refresh worker is still closing the API
    # sessions. Starting the follow-up at that moment would have the two
    # threads resetting and opening the same clients' sessions at once.
    shell.monitor.refresh_seconds = 0.05
    shell.monitor.close_seconds = 0.2
    running_at_start: list[int] = []
    shell.monitor.on_refresh_start = lambda: running_at_start.append(
        sum(1 for worker in shell.worker_children() if worker.isRunning())
    )

    shell.refresh()
    shell.refresh()
    pump_until(lambda: shell.monitor.refreshes == 2 and not shell._active_workers)

    assert running_at_start == [1, 1]


def test_timed_refresh_during_a_refresh_is_still_dropped(shell):
    shell.monitor.refresh_seconds = 0.1

    shell.refresh()
    shell._start_refresh()  # what the refresh timer does
    pump_until(lambda: not shell._active_workers)
    flush()

    assert shell.monitor.refreshes == 1


# --- startup ---------------------------------------------------------------------------------


def test_failed_channel_load_still_finishes_startup(shell):
    # With no error handler the window stayed on "Loading channels..."
    # forever and the refresh timer never started.
    shell.monitor.load_error = OSError("channels.json: permission denied")

    shell.start_async_init(
        on_channels_loaded=lambda count: shell.events.append(f"loaded {count}"),
        on_init_complete=lambda: shell.events.append("init complete"),
    )
    pump_until(lambda: not shell._active_workers)

    assert shell.events == [
        "loaded 0",
        "init complete",
        "error: Could not load your channel list: channels.json: permission denied",
    ]


def test_successful_channel_load_reports_no_error(shell):
    shell.start_async_init(
        on_channels_loaded=lambda count: shell.events.append(f"loaded {count}"),
        on_init_complete=lambda: shell.events.append("init complete"),
    )
    pump_until(lambda: not shell._active_workers)

    assert shell.events == ["loaded 0", "init complete"]


def test_loading_channels_does_not_touch_the_api_sessions(shell):
    # The first refresh starts as soon as the load reports. The load worker
    # used to reset every API session on its way out, under that refresh.
    shell.monitor.channels = [object()]
    resets_before_refresh: list[int] = []
    shell.monitor.on_refresh_start = lambda: resets_before_refresh.append(
        shell.monitor.session_resets
    )

    shell.start_async_init()
    pump_until(lambda: shell.monitor.refreshes == 1 and not shell._active_workers)

    # Exactly the refresh worker's own reset before it starts, and its own
    # close and reset afterwards; nothing from the load.
    assert resets_before_refresh == [1]
    assert shell.monitor.session_resets == 2
    assert shell.monitor.session_closes == 1


# --- Twitch browser cookie lookup ---------------------------------------------------------------


@pytest.fixture
def extractor(monkeypatch):
    """Replace the real cookie extractor, which would read browser profiles."""
    from livestream_list.gui import youtube_login

    calls: list[bool] = []  # True when called off the main thread

    def fake_extract() -> str:
        calls.append(threading.current_thread() is not threading.main_thread())
        return "browser-token"

    monkeypatch.setattr(youtube_login, "extract_twitch_auth_token", fake_extract)
    return calls


def test_browser_cookies_are_not_read_when_nothing_uses_them(shell, extractor):
    shell.settings.streamlink.twitch_turbo = False
    shell.settings.chat.builtin.show_sub_anniversary_banner = False
    shell.settings.twitch.access_token = "oauth"

    shell.refresh_twitch_browser_token()
    flush()

    assert extractor == []
    assert shell._twitch_token_lookup_running is False


def test_browser_cookie_is_looked_up_for_the_sub_anniversary_banner(shell, extractor):
    # The banner asks Twitch with the same cookie. With the lookup tied to
    # the Turbo option alone, the banner never appeared for anyone who had
    # that option off.
    shell.settings.streamlink.twitch_turbo = False
    shell.settings.chat.builtin.show_sub_anniversary_banner = True
    shell.settings.twitch.access_token = "oauth"

    shell.refresh_twitch_browser_token()
    pump_until(lambda: shell.settings.twitch.browser_auth_token)

    assert extractor == [True]


def test_browser_cookies_are_not_read_without_a_twitch_login(shell, extractor):
    shell.settings.streamlink.twitch_turbo = True
    shell.settings.twitch.access_token = ""

    shell.refresh_twitch_browser_token()
    flush()

    assert extractor == []


def test_browser_cookies_are_not_read_again_once_a_token_is_stored(shell, extractor):
    shell.settings.streamlink.twitch_turbo = True
    shell.settings.twitch.access_token = "oauth"
    shell.settings.twitch.browser_auth_token = "already-have-one"

    shell.refresh_twitch_browser_token()
    flush()

    assert extractor == []


def test_browser_cookie_lookup_runs_off_the_gui_thread_and_stores_the_token(shell, extractor):
    # It decrypts whole browser cookie stores, can raise a keyring prompt and
    # in Flatpak runs a host command with a 15 s timeout. It used to do all
    # that on the GUI thread during every startup.
    shell.settings.streamlink.twitch_turbo = True
    shell.settings.twitch.access_token = "oauth"
    shell.settings.twitch.browser_auth_token = ""

    shell.refresh_twitch_browser_token()
    pump_until(lambda: shell.settings.twitch.browser_auth_token)

    assert extractor == [True]
    assert shell.settings.twitch.browser_auth_token == "browser-token"
    assert shell.settings_saves == 1
    assert shell._twitch_token_lookup_running is False


# --- launches that do not come from the main window -----------------------------------------------


def test_launch_without_a_window_still_drains_the_console_pipe(shell):
    # Auto-play and the notification Watch button launched with the console
    # pipe attached and nobody reading it. This process writes far more than
    # a pipe holds, so it only finishes if somebody reads.
    code = "import sys\nfor i in range(20000): sys.stdout.write('x' * 60 + '\\n')"
    process = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    shell.streamlink = SimpleNamespace(launch=lambda livestream: process)
    shell.settings.streamlink.show_console = True
    try:
        shell._launch_stream(SimpleNamespace(stream_key="twitch:x"))

        assert process.wait(timeout=10) == 0
    finally:
        process.kill()


def test_launch_hands_the_console_to_the_window_when_there_is_one(shell):
    process = SimpleNamespace(stdout=object())
    attached = []
    shell.streamlink = SimpleNamespace(launch=lambda livestream: process)
    shell.main_window = SimpleNamespace(attach_console=lambda ls, proc: attached.append(proc))
    shell.settings.streamlink.show_console = True
    stream = SimpleNamespace(stream_key="twitch:x")

    shell._launch_stream(stream)

    assert attached == [process]


def test_launch_with_the_console_off_leaves_the_pipe_to_the_launcher(shell):
    # With the console off the launcher still pipes streamlink's output, to
    # read it itself and explain a failed launch. Attaching a console there
    # would open a window nobody asked for and race the launcher for lines.
    process = SimpleNamespace(stdout=object())
    attached = []
    shell.streamlink = SimpleNamespace(launch=lambda livestream: process)
    shell.main_window = SimpleNamespace(attach_console=lambda ls, proc: attached.append(proc))
    shell.settings.streamlink.show_console = False

    shell._launch_stream(SimpleNamespace(stream_key="twitch:x"))

    assert attached == []


def test_launch_without_a_console_pipe_attaches_nothing(shell):
    process = SimpleNamespace(stdout=None)
    attached = []
    shell.streamlink = SimpleNamespace(launch=lambda livestream: process)
    shell.main_window = SimpleNamespace(attach_console=lambda ls, proc: attached.append(proc))

    shell._launch_stream(SimpleNamespace(stream_key="twitch:x"))

    assert attached == []
