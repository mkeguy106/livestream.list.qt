"""Main Qt application."""

from __future__ import annotations

import asyncio
import gc
import logging
import sys
import threading
import time
import traceback
import weakref
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any

from PySide6.QtCore import SIGNAL, QObject, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from .. import __version__
from ..chat.manager import ChatManager
from ..core import settings as settings_module
from ..core.models import Livestream, StreamPlatform
from ..core.monitor import StreamMonitor
from ..core.settings import Settings, get_config_dir
from ..core.streamlink import StreamlinkLauncher
from ..notifications.notifier import Notifier
from .kwin_placement import WAYLAND_APP_ID, KWinPlacement
from .theme import ThemeManager, apply_theme_palette, get_app_stylesheet

logger = logging.getLogger(__name__)


def describe_refresh_errors(
    errors: Iterable[tuple[StreamPlatform, str]], totals: dict[StreamPlatform, int]
) -> str:
    """Status-bar text for a refresh in which some channels could not be checked.

    ``errors`` holds one (platform, reason) per channel that failed and
    ``totals`` how many channels each platform has. Returns "" when nothing
    failed.

    Says which platform, in its proper name, and whether all of it or only
    some channels failed; the commonest reason goes after the plain words.
    The list keeps showing what was known before the failure (the monitor
    holds live channels live through a failed poll), which is what the last
    sentence tells the user.
    """
    reasons: dict[StreamPlatform, Counter[str]] = {}
    for platform, reason in errors:
        reasons.setdefault(platform, Counter())[reason.strip().rstrip(".")] += 1
    if not reasons:
        return ""

    parts: list[tuple[str, str]] = []
    for platform in StreamPlatform:
        if platform not in reasons:
            continue
        failed = sum(reasons[platform].values())
        total = totals.get(platform, failed)
        what = platform.label
        if failed < total:
            what = f"{failed} of {total} {platform.label} channels"
        parts.append((what, reasons[platform].most_common(1)[0][0]))

    if len(parts) == 1:
        what, reason = parts[0]
        sentence = f"Could not update {what}: {reason}."
    else:
        listed = [f"{what} ({reason})" for what, reason in parts]
        sentence = "Could not update " + ", ".join(listed[:-1]) + " or " + listed[-1] + "."
    return sentence + " Showing last known status."


def show_settings_load_problems(parent: QWidget | None = None) -> bool:
    """Tell the user, once, that settings.json could not be read at startup.

    Settings.load() never raises: it sets the unreadable file aside and
    carries on with defaults, and records what it did in LOAD_PROBLEMS. Without
    this the user's preferences were simply gone one morning with nothing to
    say why or where the old file went. Returns whether anything was shown.
    """
    problems = list(settings_module.LOAD_PROBLEMS)
    if not problems:
        return False
    # Reported; a second window or a later call must not repeat it
    settings_module.LOAD_PROBLEMS.clear()
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Settings Could Not Be Read")
    # The messages quote a file path and an error text
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText("\n\n".join(problems))
    box.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
    box.exec()
    return True


class MainThreadWatchdog(QObject):
    """Watchdog that detects when the main thread is blocked.

    Two-component design:
    1. QTimer (100ms) on main thread — only updates a heartbeat timestamp
    2. Daemon thread — polls every 50ms and captures the main thread's stack
       via sys._current_frames() when the heartbeat goes stale

    This means the stack trace shows what the main thread is *actually doing*
    during a block, not just the watchdog's own _tick() method.
    """

    def __init__(self, parent: QObject | None = None, threshold_ms: int = 500):
        super().__init__(parent)
        self._threshold_s = threshold_ms / 1000.0
        self._heartbeat: float = time.monotonic()
        self._main_thread_id = threading.get_ident()

        # QTimer on main thread — just bumps the heartbeat timestamp
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(100)

        # Daemon thread — monitors heartbeat staleness
        self._stop_event = threading.Event()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop, daemon=True, name="watchdog-monitor"
        )
        self._monitor_thread.start()
        logger.info(f"MainThreadWatchdog started (threshold={threshold_ms}ms)")

    def _tick(self) -> None:
        """Main thread heartbeat — near-zero overhead (single float assignment)."""
        self._heartbeat = time.monotonic()

    def _monitor_loop(self) -> None:
        """Background thread that watches for stale heartbeats."""
        block_detected = False
        block_start: float = 0.0
        last_heartbeat_log: float = time.monotonic()

        while not self._stop_event.wait(0.05):  # Poll every 50ms
            now = time.monotonic()
            staleness = now - self._heartbeat

            if staleness > self._threshold_s:
                if not block_detected:
                    # First detection — capture main thread stack
                    block_detected = True
                    block_start = now
                    frames = sys._current_frames()
                    main_frame = frames.get(self._main_thread_id)
                    if main_frame:
                        stack = "".join(traceback.format_stack(main_frame))
                        logger.warning(
                            f"MAIN THREAD BLOCKED ({staleness:.2f}s stale)! Stack:\n{stack}"
                        )
                    else:
                        logger.warning(
                            f"MAIN THREAD BLOCKED ({staleness:.2f}s stale) "
                            f"— could not capture stack"
                        )
            elif block_detected:
                # Heartbeat resumed — log total block duration
                total = now - block_start
                logger.warning(f"Main thread resumed after {total:.2f}s block")
                block_detected = False

            # Heartbeat log every 10s
            if now - last_heartbeat_log >= 10.0:
                logger.info(f"[WATCHDOG-HEARTBEAT] alive at {now:.1f}")
                last_heartbeat_log = now

    def stop(self) -> None:
        """Stop the watchdog."""
        self._timer.stop()
        self._stop_event.set()


# gc.disable() is process-wide, so workers that overlap have to share it: the
# first one to finish must not switch collection back on under the others.
_gc_pause_lock = threading.Lock()
_gc_pause_depth = 0
_gc_resume_when_idle = False


def _pause_gc() -> None:
    """Keep the garbage collector off until the matching `_resume_gc`."""
    global _gc_pause_depth, _gc_resume_when_idle
    with _gc_pause_lock:
        if _gc_pause_depth == 0:
            _gc_resume_when_idle = gc.isenabled()
            gc.disable()
        _gc_pause_depth += 1


def _resume_gc() -> None:
    """Undo one `_pause_gc`; collection resumes when the last one is undone."""
    global _gc_pause_depth
    with _gc_pause_lock:
        _gc_pause_depth -= 1
        if _gc_pause_depth == 0 and _gc_resume_when_idle:
            gc.enable()


class AsyncWorker(QThread):
    """Worker thread for running async operations."""

    # Note: this replaces QThread's own finished() signal on the class. It is
    # emitted from inside run(), while the thread is still alive. To learn
    # that the thread itself has ended, use `on_thread_finished`.
    finished = Signal(object)
    error = Signal(str)
    progress = Signal(str, str)  # message, detail

    def __init__(
        self,
        coro_func: Callable[[], Any],
        monitor: StreamMonitor | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.coro_func = coro_func
        self.monitor = monitor
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread_finished_callbacks: list[Callable[[AsyncWorker], None]] = []
        # QThread.finished, addressed by signature because the attribute of
        # that name is the result signal above.
        QObject.connect(self, SIGNAL("finished()"), self._on_thread_finished)

    def on_thread_finished(self, callback: Callable[[AsyncWorker], None]) -> None:
        """Call ``callback(worker)`` on the owning thread once run() has returned.

        This fires whether the operation succeeded or failed, and only then is
        it safe to let go of the worker: a QThread destroyed while it is still
        running aborts the process.
        """
        self._thread_finished_callbacks.append(callback)

    def _on_thread_finished(self) -> None:
        callbacks, self._thread_finished_callbacks = self._thread_finished_callbacks, []
        for callback in callbacks:
            callback(self)

    def stop(self) -> None:
        """Request the worker to stop by interrupting its event loop."""
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)

    def run(self) -> None:
        """Run the async operation in a new event loop."""
        # Disable GC on this thread to prevent it from finalizing PySide6
        # objects while the main thread is inside Qt C++ code (no GIL held).
        # Without this, GC can destroy a widget's C++ backing mid-call → SIGSEGV.
        _pause_gc()
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            # Reset aiohttp sessions for this event loop
            if self.monitor:
                self.monitor.reset_all_sessions()

            result = loop.run_until_complete(self.coro_func())
            self.finished.emit(result)

            # Close sessions before closing loop
            if self.monitor:
                loop.run_until_complete(self.monitor.close_all_sessions())

        except Exception as e:
            logger.error(f"Async worker error: {e}", exc_info=True)
            self.error.emit(str(e))
        finally:
            self._loop = None
            if self.monitor:
                self.monitor.reset_all_sessions()
            loop.close()
            _resume_gc()


class NotificationBridge(QObject):
    """Bridge for handling notifications from background threads.

    This class queues notifications from background threads and processes them
    on the main thread using a timer. It delegates actual notification sending
    to the Notifier class to avoid code duplication.
    """

    notification_received = Signal(object)  # Livestream

    def __init__(self, notifier: Notifier):
        super().__init__()
        self.notifier = notifier
        self._pending: list[Livestream] = []
        self._lock = threading.Lock()  # Protect _pending from concurrent access
        self._timer = QTimer(self)  # Parent ensures cleanup on destruction
        self._timer.timeout.connect(self._process_pending)
        self._timer.start(100)

    def queue_notification(self, livestream: Livestream) -> None:
        """Queue a notification to be sent (thread-safe)."""
        with self._lock:
            self._pending.append(livestream)

    def _process_pending(self) -> None:
        """Process pending notifications on main thread."""
        # Atomically swap pending list to avoid holding lock during processing
        with self._lock:
            if not self._pending:
                return
            pending = self._pending[:]
            self._pending.clear()

        # Delegate to Notifier's synchronous method (thread-safe, uses subprocess)
        for livestream in pending:
            try:
                self.notifier.send_notification_sync(livestream)
            except Exception as e:
                logger.error(f"Notification error: {e}")

    def cleanup(self) -> None:
        """Stop the timer - call on application shutdown."""
        self._timer.stop()

    def send_test_notification(self, livestream: Livestream) -> None:
        """Send a test notification (bypasses enabled check)."""
        self.notifier.send_notification_sync(livestream, is_test=True)


class Application(QApplication):
    """Main application class."""

    # Signals for cross-thread communication
    stream_online = Signal(object)  # Livestream
    refresh_complete = Signal()
    refresh_error = Signal(str)  # Error message for failed refreshes
    status_changed = Signal(str)
    open_stream_requested = Signal(object)  # Livestream - for notification Watch button
    turbo_auth_failed = Signal(object)  # Livestream - streamlink turbo auth rejected
    streamlink_bad_args = Signal(str)  # Unrecognized streamlink arguments
    # A launch nobody was watching (auto-play, a notification's Watch button)
    # started nothing: channel name, reason
    background_launch_failed = Signal(str, str)
    # Result of the background browser-cookie lookup ("" = nothing found)
    _twitch_browser_token_found = Signal(str)

    def __init__(self, argv: list[str] | None = None) -> None:
        super().__init__(argv or sys.argv)

        self.setApplicationName("Livestream List (Qt)")
        self.setApplicationDisplayName("Livestream List (Qt)")
        self.setApplicationVersion(__version__)
        self.setOrganizationName("app.livestreamlist")
        self.setOrganizationDomain("app.livestreamlist")
        # Pins the Wayland app_id (KWin reports it as resourceClass) to a
        # constant instead of letting Qt derive it from the executable name.
        # gui/kwin_placement.py identifies our windows by it, and it is what
        # associates the window with its .desktop file for the taskbar icon.
        self.setDesktopFileName(WAYLAND_APP_ID)

        # Core components (settings loaded eagerly — Settings.load() never raises)
        self.settings: Settings = Settings.load()
        self.monitor: StreamMonitor | None = None
        self.notifier: Notifier | None = None
        self.streamlink: StreamlinkLauncher | None = None
        self.notification_bridge: NotificationBridge | None = None
        self.chat_manager: ChatManager | None = None
        self._chat_window: Any = None  # Lazy-initialized ChatWindow

        # Window position persistence. Wayland never tells a client where its
        # windows are and ignores move(), so on KDE we drive KWin's scripting
        # interface instead. No-ops everywhere else.
        self.placement = KWinPlacement(
            get_config_dir(), self.applicationDisplayName(), WAYLAND_APP_ID, parent=self
        )

        # UI components (set after window creation)
        # Use weakref for main_window to avoid reference cycles
        self._main_window_ref: weakref.ref[Any] | None = None
        self.tray_icon: Any = None

        # Timers
        self._refresh_timer: QTimer | None = None
        self._process_check_timer: QTimer | None = None

        # Track active workers to prevent garbage collection
        self._active_workers: list[AsyncWorker] = []

        # Prevent concurrent refreshes (causes aiohttp timeout errors)
        self._refresh_in_progress = False
        # Callbacks of manual refreshes asked for while one was running. Not
        # None means one follow-up refresh is owed, which serves them all.
        self._queued_refresh: list[Callable[[], None]] | None = None

        self._twitch_token_lookup_running = False

        # Main thread watchdog for debugging lockups
        self._watchdog: MainThreadWatchdog | None = None

    @property
    def main_window(self) -> Any:
        """Get the main window (may be None if window was destroyed)."""
        if self._main_window_ref is not None:
            return self._main_window_ref()
        return None

    @main_window.setter
    def main_window(self, window: Any) -> None:
        """Set the main window using a weak reference."""
        if window is not None:
            self._main_window_ref = weakref.ref(window)
        else:
            self._main_window_ref = None

    def initialize(self) -> None:
        """Initialize application components."""
        # Start watchdog to detect main thread lockups (debug tool)
        self._watchdog = MainThreadWatchdog(parent=self, threshold_ms=500)

        # Initialize theme manager with settings and apply app stylesheet
        ThemeManager.set_settings(self.settings)
        self._load_custom_theme()
        self.setStyleSheet(get_app_stylesheet())
        apply_theme_palette()

        # Initialize YouTube web profile early so cookie tracker is populated
        # before any UI checks has_youtube_login() (e.g. Preferences > Accounts)
        from .chat.youtube_web_chat import _get_shared_profile

        _get_shared_profile()

        # Also init Chaturbate profile early (same reason)
        from .chat.chaturbate_web_chat import (
            _get_shared_profile as _get_chaturbate_profile,
        )

        _get_chaturbate_profile()

        # Connect signal for notification watch button UI updates
        self.open_stream_requested.connect(self._on_notification_open_stream_ui)
        self.background_launch_failed.connect(self._on_background_launch_failed)

        # Initialize core services
        self.monitor = StreamMonitor(self.settings)
        # Extract browser auth-token if logged in but missing it
        self._twitch_browser_token_found.connect(self._on_twitch_browser_token_found)
        self.drop_malformed_twitch_browser_token()
        self.refresh_twitch_browser_token()

        self.streamlink = StreamlinkLauncher(
            self.settings.streamlink,
            twitch_auth_token=lambda: self.settings.twitch.browser_auth_token,
        )
        self.streamlink.on_turbo_auth_failed(lambda ls: self.turbo_auth_failed.emit(ls))
        self.turbo_auth_failed.connect(self._on_turbo_auth_failed)
        self.streamlink.on_unrecognized_args(lambda args: self.streamlink_bad_args.emit(args))
        self.streamlink_bad_args.connect(self._on_streamlink_bad_args)
        self.notifier = Notifier(
            self.settings.notifications,
            on_open_stream=self._on_notification_watch_clicked,
        )

        # Set up notification bridge
        self.notification_bridge = NotificationBridge(self.notifier)

        # Initialize chat manager
        self.chat_manager = ChatManager(self.settings, monitor=self.monitor, parent=self)
        self.refresh_complete.connect(self.chat_manager.on_refresh_complete)
        self.chat_manager.whisper_received.connect(self._on_whisper_received)
        self.chat_manager.raid_received.connect(self._on_raid_received)
        self.chat_manager.mention_received.connect(self._on_mention_received)
        self.chat_manager.settings_changed.connect(self.save_settings)

        # Set up monitor callbacks
        self.monitor.on_stream_online(self._on_stream_online)

        # Set up process check timer (every 2 seconds)
        self._process_check_timer = QTimer(self)  # Parent ensures cleanup
        self._process_check_timer.timeout.connect(self._check_processes)
        self._process_check_timer.start(2000)

    def _load_custom_theme(self) -> None:
        """Load the custom theme from disk if theme_mode is CUSTOM."""
        from ..core.settings import ThemeMode
        from ..core.theme_data import (
            BUILTIN_THEMES,
            get_themes_dir,
            load_theme_file,
            theme_data_to_theme_colors,
        )

        if self.settings.theme_mode != ThemeMode.CUSTOM:
            return
        slug = self.settings.custom_theme_slug
        if not slug:
            return

        # Check built-in themes first
        if slug in BUILTIN_THEMES:
            td = BUILTIN_THEMES[slug]
            ThemeManager.set_custom_theme(theme_data_to_theme_colors(td))
            self.settings.custom_theme_base = td.base
            return

        # Try loading from custom themes directory
        theme_path = get_themes_dir() / f"{slug}.json"
        if theme_path.exists():
            try:
                td = load_theme_file(theme_path)
                ThemeManager.set_custom_theme(theme_data_to_theme_colors(td))
                self.settings.custom_theme_base = td.base
            except Exception:
                logger.warning(f"Failed to load custom theme '{slug}', falling back to dark")
                self.settings.theme_mode = ThemeMode.DARK
        else:
            logger.warning(f"Custom theme '{slug}' not found, falling back to dark")
            self.settings.theme_mode = ThemeMode.DARK

    def drop_malformed_twitch_browser_token(self) -> None:
        """Forget a stored Twitch browser token that cannot be a token.

        An older version could store whatever it found in a cookie database
        under that name. A value of the wrong shape is no use to Twitch, and
        left in place it would be passed to streamlink with every Twitch
        launch for good, because a stored token also stops the lookup that
        would replace it.
        """
        token = self.settings.twitch.browser_auth_token
        if not token:
            return
        # Imported here, on the GUI thread: the module pulls in QtWidgets.
        from .youtube_login import is_twitch_auth_token

        if is_twitch_auth_token(token):
            return
        logger.warning("Discarding a stored Twitch browser token that is not a token")
        self.settings.twitch.browser_auth_token = ""
        self.save_settings()

    def refresh_twitch_browser_token(self) -> None:
        """Look for the Twitch session cookie in the user's browsers, in the background.

        The cookie is only used to pass Twitch Turbo/subscriber status to
        streamlink and to ask Twitch about a sub anniversary, so nothing is
        read unless one of those options is on. The lookup
        decrypts whole browser cookie stores, can raise a keyring unlock
        prompt and (in Flatpak) runs a host command with a 15 s timeout, so
        it must never run on the GUI thread; it used to run there on every
        launch. The launcher asks for the token at launch time, so a late
        result is picked up by the next stream that is played.
        """
        wanted = (
            self.settings.streamlink.twitch_turbo
            # The chat's sub-anniversary banner asks Twitch with the same cookie
            or self.settings.chat.builtin.show_sub_anniversary_banner
        )
        if not wanted:
            return
        if not self.settings.twitch.access_token or self.settings.twitch.browser_auth_token:
            return
        if self._twitch_token_lookup_running:
            return
        # Imported here, on the GUI thread: the module pulls in QtWidgets.
        from .youtube_login import extract_twitch_auth_token

        self._twitch_token_lookup_running = True
        threading.Thread(
            target=self._find_twitch_browser_token,
            args=(extract_twitch_auth_token,),
            daemon=True,
            name="twitch-cookie-lookup",
        ).start()

    def _find_twitch_browser_token(self, extract: Callable[[], str | None]) -> None:
        """Worker-thread half of `refresh_twitch_browser_token`."""
        token: str | None = None
        try:
            token = extract()
        except Exception:
            logger.debug("Twitch browser cookie lookup failed", exc_info=True)
        try:
            self._twitch_browser_token_found.emit(token or "")
        except RuntimeError:
            pass  # The application object is gone; we are shutting down

    def _on_twitch_browser_token_found(self, token: str) -> None:
        """Store the looked-up token (GUI thread)."""
        self._twitch_token_lookup_running = False
        if token and not self.settings.twitch.browser_auth_token:
            self.settings.twitch.browser_auth_token = token
            self.save_settings()

    def start_async_init(
        self,
        on_channels_loaded: Callable[[int], None] | None = None,
        on_init_complete: Callable[[], None] | None = None,
    ) -> None:
        """Start asynchronous initialization (loading channels, refreshing)."""
        monitor = self.monitor
        assert monitor is not None

        async def init() -> int:
            # Load saved channels
            await monitor.load_channels()
            channel_count = len(monitor.channels)
            return channel_count

        def on_loaded(channel_count: object) -> None:
            if on_channels_loaded and isinstance(channel_count, int):
                on_channels_loaded(channel_count)

            if isinstance(channel_count, int) and channel_count > 0:
                self._start_refresh(on_complete=on_init_complete)
            elif on_init_complete:
                on_init_complete()

        def on_load_failed(error_msg: str) -> None:
            # Carry on with whatever was loaded. With no handler here the
            # window stayed on "Loading channels..." for good and the refresh
            # timer never started.
            message = f"Could not load your channel list: {error_msg}"
            channel_count = len(monitor.channels)
            if on_channels_loaded:
                on_channels_loaded(channel_count)

            def finish() -> None:
                if on_init_complete:
                    on_init_complete()
                self.refresh_error.emit(message)

            if channel_count > 0:
                self._start_refresh(on_complete=finish)
            else:
                finish()

        # No monitor for this worker either: loading reads a file. With the
        # monitor it reset the API sessions on its way out, which is just when
        # the first refresh (started from on_loaded) is creating them.
        worker = AsyncWorker(init, parent=self)
        worker.finished.connect(on_loaded)
        worker.error.connect(on_load_failed)
        self._track_worker(worker)
        worker.start()

    def _start_refresh(
        self,
        on_complete: Callable[[], None] | None = None,
        on_progress: Callable[[str, str], None] | None = None,
        queue_if_busy: bool = False,
    ) -> None:
        """Start a refresh operation.

        While one is already running, a request is dropped (its ``on_complete``
        is called at once) unless ``queue_if_busy`` is set, in which case one
        more refresh runs when the current one ends.
        """
        # Prevent concurrent refreshes (causes aiohttp timeout errors)
        if self._refresh_in_progress:
            if queue_if_busy:
                logger.info("Refresh already in progress, queueing another")
                if self._queued_refresh is None:
                    self._queued_refresh = []
                if on_complete:
                    self._queued_refresh.append(on_complete)
                return
            logger.info("Refresh already in progress, ignoring request")
            if on_complete:
                on_complete()
            return

        self._refresh_in_progress = True
        monitor = self.monitor
        assert monitor is not None

        async def refresh() -> dict[str, Any]:
            await monitor.refresh()
            # Collect what could not be checked, and out of how many
            livestreams = monitor.livestreams
            errors: list[tuple[StreamPlatform, str]] = []
            totals: Counter[StreamPlatform] = Counter()
            for ls in livestreams:
                totals[ls.channel.platform] += 1
                if ls.error_message:
                    errors.append((ls.channel.platform, ls.error_message))
            return {
                "livestreams": livestreams,
                "error_text": describe_refresh_errors(errors, dict(totals)),
            }

        def on_finished(result: object) -> None:
            self._refresh_in_progress = False
            self.refresh_complete.emit()
            # Push updated livestream data to chat window (viewer count, uptime, etc.)
            if self._chat_window and monitor:
                self._chat_window.update_livestreams(monitor.livestreams)
            error_msg = ""
            if result and isinstance(result, dict):
                error_msg = str(result.get("error_text", ""))
            done(error_msg)

        def on_error(error_msg: str) -> None:
            self._refresh_in_progress = False
            done(f"Could not check your channels: {error_msg}. Showing last known status.")

        def done(error_msg: str) -> None:
            # The caller's callback goes first. It is what puts "Ready" in the
            # status bar; reported before it, the error was overwritten the
            # moment it appeared and a failed manual refresh looked fine.
            if on_complete:
                on_complete()
            if error_msg:
                self.refresh_error.emit(error_msg)

        worker = AsyncWorker(refresh, monitor, parent=self)
        worker.finished.connect(on_finished)
        worker.error.connect(on_error)
        if on_progress:
            worker.progress.connect(on_progress)
        self._track_worker(worker)
        # A queued refresh waits for this thread to end, not just for its
        # result: after reporting, the worker is still closing the API
        # sessions the next refresh would be opening.
        worker.on_thread_finished(lambda _worker: self._start_queued_refresh())
        worker.start()

    def _start_queued_refresh(self) -> None:
        """Run the follow-up refresh asked for while the last one was running."""
        queued = self._queued_refresh
        if queued is None:
            return
        self._queued_refresh = None

        def on_complete() -> None:
            for callback in queued:
                callback()

        self._start_refresh(on_complete=on_complete)

    def refresh(self, on_complete: Callable[[], None] | None = None) -> None:
        """Trigger a manual refresh.

        If a refresh is already running, another one follows it: the running
        one may have started before the channels the user just imported or
        restored existed, and answering "Ready" straight away left those
        unchecked until the next timed refresh.
        """
        self._start_refresh(on_complete=on_complete, queue_if_busy=True)

    def start_refresh_timer(self) -> None:
        """Start the automatic refresh timer."""
        if self._refresh_timer:
            self._refresh_timer.stop()

        self._refresh_timer = QTimer(self)  # Parent ensures cleanup
        self._refresh_timer.timeout.connect(self._on_timed_refresh)
        interval_ms = self.settings.refresh_interval * 1000
        self._refresh_timer.start(interval_ms)

    def update_refresh_interval(self, interval_seconds: int) -> None:
        """Update the refresh interval."""
        self.settings.refresh_interval = interval_seconds
        self.settings.save()
        self.start_refresh_timer()

    def _on_timed_refresh(self) -> None:
        """Handle timed refresh."""
        logger.info("Timed refresh triggered")
        self._start_refresh()

    def _on_stream_online(self, livestream: Livestream) -> None:
        """Handle stream going online."""
        # Queue notification
        if self.notification_bridge:
            self.notification_bridge.queue_notification(livestream)

        # Auto-launch if enabled globally AND for this channel
        if (
            self.settings.streamlink.auto_play_enabled
            and livestream.channel.auto_launch
            and self.streamlink
        ):
            if not self.streamlink.is_playing(livestream.stream_key):
                logger.info("Auto-launching %s", livestream.display_name)
                # On its own thread. This runs on the refresh worker's event
                # loop while other platforms' requests are still in flight,
                # and a launch can block for seconds (checking the programs
                # are there, yt-dlp resolving a URL): long enough to time
                # those requests out.
                threading.Thread(
                    target=self._auto_launch, args=(livestream,), daemon=True, name="auto-play"
                ).start()

        # Emit signal for UI update
        self.stream_online.emit(livestream)

    def _auto_launch(self, livestream: Livestream) -> None:
        """Start an auto-play launch and have the list show it (auto-play thread)."""
        try:
            self._launch_stream(livestream)
        except Exception:
            logger.error("Auto-play of %s failed", livestream.display_name, exc_info=True)
        try:
            self.open_stream_requested.emit(livestream)
        except RuntimeError:
            pass  # The application object is gone; we are shutting down

    def _on_notification_watch_clicked(self, livestream: Livestream) -> None:
        """Handle Watch button click from notification.

        Called from desktop-notifier's thread, so we launch streamlink
        directly (thread-safe) for instant response, then schedule UI
        updates via signal.
        """
        # Launch stream immediately (thread-safe - just spawns subprocess)
        if self.streamlink:
            self._launch_stream(livestream)

            # Auto-open chat if enabled (browser mode only - built-in handled on main thread)
            if self.settings.chat.auto_open and self.settings.chat.enabled:
                if self.settings.chat.mode == "browser":
                    ch = livestream.channel
                    video_id = getattr(livestream, "video_id", None) or ""
                    if self.main_window and hasattr(self.main_window, "_chat_launcher"):
                        self.main_window._chat_launcher.open_chat(
                            ch.channel_id, ch.platform.value, video_id
                        )

        # Schedule UI updates via signal (can be delayed, that's fine)
        self.open_stream_requested.emit(livestream)

    def _launch_stream(self, livestream: Livestream) -> None:
        """Launch a stream and make sure its output gets read. Any thread.

        With the console enabled the launcher pipes the process's output back
        to us. Launches that did not come from the main window (auto-play,
        a notification's Watch button, the Turbo retry) left that pipe with
        no reader; once it filled, streamlink blocked and playback stalled.
        """
        if not self.streamlink:
            return
        process = self.streamlink.launch(livestream)
        if process is None:
            # Nobody clicked anything, so no dialog: a line in the status bar.
            # (No reason means a launch of this stream was already under way.)
            reason = self.streamlink.last_error
            if reason:
                name = livestream.channel.display_name or livestream.channel.channel_id
                try:
                    self.background_launch_failed.emit(name, reason)
                except RuntimeError:
                    pass  # The application object is gone; we are shutting down
            return
        if process.stdout is None:
            return
        if not self.settings.streamlink.show_console:
            # The launcher is reading the output itself (to explain a failed
            # launch); a second reader would steal lines from it.
            return
        window = self.main_window
        if window is not None:
            window.attach_console(livestream, process)
        else:
            from .streamlink_console import ProcessOutputReader

            ProcessOutputReader(process).start()

    def _on_background_launch_failed(self, name: str, reason: str) -> None:
        """Say in the status bar why an auto-play or Watch launch started nothing."""
        if self.main_window:
            self.main_window.set_status(f"Could not play {name}: {reason}")

    def _on_notification_open_stream_ui(self, livestream: Livestream) -> None:
        """Handle UI updates after stream launched from notification."""
        if self.main_window:
            # Refresh will pick up playing state from streamlink.is_playing()
            self.main_window.refresh_stream_list()
            # Only claim it is playing if it is: a failed launch has already
            # put its reason in the status bar.
            if self.streamlink and self.streamlink.is_playing(livestream.stream_key):
                self.main_window.set_status(f"Playing {livestream.channel.display_name}")

        # Open built-in chat on main thread (if enabled)
        if (
            self.settings.chat.auto_open
            and self.settings.chat.enabled
            and self.settings.chat.mode == "builtin"
        ):
            self.open_builtin_chat(livestream)

    def _on_turbo_auth_failed(self, livestream: Livestream) -> None:
        """Handle turbo-authenticated streamlink launch failure (main thread)."""
        msg = QMessageBox(self.main_window)
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setWindowTitle("Streamlink Authentication Failed")
        # The channel's display name is not ours to trust as markup
        msg.setTextFormat(Qt.TextFormat.PlainText)
        msg.setText(
            f"Streamlink exited immediately for {livestream.channel.display_name}.\n\n"
            "This is likely because the Twitch OAuth token was rejected by streamlink. "
            "You can disable the Turbo authentication and retry."
        )
        disable_btn = msg.addButton("Disable Turbo && Retry", QMessageBox.ButtonRole.AcceptRole)
        msg.addButton("Close", QMessageBox.ButtonRole.RejectRole)
        msg.exec()

        if msg.clickedButton() == disable_btn:
            self.settings.streamlink.twitch_turbo = False
            self.save_settings()
            self._launch_stream(livestream)
            if self.main_window:
                self.main_window.refresh_stream_list()

    def _on_streamlink_bad_args(self, bad_args: str) -> None:
        """Handle streamlink failing due to unrecognized arguments (main thread)."""
        msg = QMessageBox(self.main_window)
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setWindowTitle("Streamlink Update Required")
        # The argument names are quoted from streamlink's own output
        msg.setTextFormat(Qt.TextFormat.PlainText)
        msg.setText(
            f"Streamlink does not recognize the argument(s): {bad_args}\n\n"
            "Your version of streamlink may be outdated. Please download the latest "
            "version from https://streamlink.github.io/ or remove the unsupported "
            "argument(s) from Preferences > Playback > Streamlink Arguments."
        )
        msg.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
        msg.exec()

    def _check_processes(self) -> None:
        """Check for dead stream processes and update UI."""
        if self.streamlink:
            stopped = self.streamlink.cleanup_dead_processes()
            if stopped and self.main_window:
                self.main_window.refresh_stream_list()
                # Update status based on remaining playing streams
                remaining = self.streamlink._active_streams
                if len(remaining) == 0:
                    self.main_window.set_status("Playback ended")
                elif len(remaining) == 1:
                    # Get the single remaining stream's channel name
                    _, livestream = next(iter(remaining.values()))
                    name = livestream.channel.display_name or livestream.channel.channel_id
                    self.main_window.set_status(f"Playing {name}")
                else:
                    self.main_window.set_status("Playing Streams")

    def _track_worker(self, worker: AsyncWorker) -> None:
        """Hold on to a worker until its thread has ended, then free it."""
        self._active_workers.append(worker)
        worker.on_thread_finished(self._cleanup_worker)

    def _cleanup_worker(self, worker: AsyncWorker) -> None:
        """Forget and delete a worker whose thread has ended.

        Runs for failed workers too. A worker stays listed until its thread
        is really over, so that `cleanup` waits for it on quit; and it is
        deleted here, or one finished QThread would pile up under the
        application for every refresh and every save.
        """
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        worker.deleteLater()

    def _ensure_chat_window(self) -> Any:
        """Ensure the ChatWindow exists (lazy-init)."""
        if not self._chat_window:
            from .chat.chat_window import ChatWindow

            assert self.chat_manager is not None
            self._chat_window = ChatWindow(self.chat_manager, self.settings, self.placement)
            if self.main_window:
                self._chat_window.chat_settings_requested.connect(
                    self.main_window._show_chat_preferences
                )

            # Force the window surface type recreation BEFORE the window is
            # ever visible.  Adding the first QWebEngineView to a visible
            # window causes Qt to destroy/recreate the native surface, which
            # triggers KDE's close animation on Wayland.  By adding a
            # temporary QWebEngineView and doing a show()/hide() cycle here,
            # the recreation happens while the window is unmapped and
            # invisible to the compositor.
            try:
                from PySide6.QtWebEngineWidgets import QWebEngineView

                dummy = QWebEngineView(self._chat_window)
                dummy.setFixedSize(1, 1)
                self._chat_window.show()
                self.processEvents()
                self.processEvents()
                self._chat_window.hide()
                dummy.setParent(None)
                dummy.deleteLater()
            except ImportError:
                pass

        return self._chat_window

    def open_builtin_chat(self, livestream: Livestream) -> None:
        """Open the built-in chat window for a livestream."""
        if not self.chat_manager:
            return
        chat_window = self._ensure_chat_window()
        chat_window.open_chat(livestream)

    def _on_whisper_received(self, platform: str, message: object) -> None:
        """Handle whisper at app level — show banner in main window."""
        if not self.chat_manager:
            return

        from ..chat.models import ChatMessage as ChatMsg

        # Only show banner for incoming whispers (not our own sent messages)
        if not isinstance(message, ChatMsg):
            return
        is_incoming = message.is_whisper and not message.whisper_target
        if is_incoming and self.main_window:
            sender = message.user.display_name
            sender_id = message.user.id
            self.main_window.show_whisper_banner(sender, sender_id)

    def _on_raid_received(self, channel_key: str, message: object) -> None:
        """Handle raid event — send desktop notification."""
        if not self.notifier:
            return
        from ..chat.models import ChatMessage as ChatMsg

        if isinstance(message, ChatMsg) and message.is_raid:
            # Get the channel display name from the livestream
            channel_name = channel_key
            if self.chat_manager:
                ls = self.chat_manager._livestreams.get(channel_key)
                if ls:
                    channel_name = ls.display_name or ls.channel.channel_id
            raider_name = message.user.display_name or message.user.name
            self.notifier.send_raid_notification_sync(
                channel_name, raider_name, message.raid_viewer_count
            )

    def _on_mention_received(self, channel_key: str, message: object) -> None:
        """Handle @mention event — send desktop notification."""
        if not self.notifier:
            return
        from ..chat.models import ChatMessage as ChatMsg

        if not isinstance(message, ChatMsg):
            return

        # Resolve channel display name
        channel_name = channel_key
        if self.chat_manager:
            ls = self.chat_manager._livestreams.get(channel_key)
            if ls:
                channel_name = ls.display_name or ls.channel.channel_id

        sender_name = message.user.display_name or message.user.name
        self.notifier.send_mention_notification_sync(channel_name, sender_name, message.text)

    def open_new_whisper_dialog(self) -> None:
        """Open the New Whisper dialog, ensuring chat window exists."""
        if not self.chat_manager:
            return
        chat_window = self._ensure_chat_window()
        chat_window._show_new_whisper_dialog()
        chat_window.show()
        chat_window.raise_()
        chat_window.activateWindow()

    def save_settings(self) -> None:
        """Save current settings."""
        self.settings.save()

    def save_channels(self) -> None:
        """Save channels to disk."""
        monitor = self.monitor
        if not monitor:
            return

        async def do_save() -> None:
            await monitor.save_channels()

        # No monitor for this worker: a save makes no HTTP calls, and handing
        # the monitor over makes the worker reset and close the API clients'
        # sessions, including those a refresh on another thread is using.
        worker = AsyncWorker(do_save, parent=self)
        self._track_worker(worker)
        worker.start()

    def show_notification_log(self) -> None:
        """Show recent notification history in a dialog."""
        from PySide6.QtWidgets import QDialog, QLabel, QListWidget, QVBoxLayout

        if not self.notifier:
            return

        log = self.notifier.notification_log
        parent = self.main_window

        dlg = QDialog(parent)
        dlg.setWindowTitle("Recent Notifications")
        dlg.resize(420, 350)
        layout = QVBoxLayout(dlg)

        if not log:
            label = QLabel("No notifications yet.")
            layout.addWidget(label)
        else:
            list_widget = QListWidget()
            # Show most recent first
            for entry in reversed(log):
                ts = entry["timestamp"].astimezone().strftime("%Y-%m-%d %H:%M")
                try:
                    platform = StreamPlatform(entry["platform"]).label
                except ValueError:
                    platform = str(entry["platform"])
                name = entry["display_name"]
                game = entry["game"]
                line = f"[{ts}] [{platform}] {name}"
                if game:
                    line += f" — {game}"
                list_widget.addItem(line)
            layout.addWidget(list_widget)

        dlg.exec()

    def cleanup(self) -> None:
        """Clean up resources."""
        # Unload the KWin script and drop our D-Bus name
        self.placement.shutdown()

        # Stop watchdog
        if self._watchdog:
            self._watchdog.stop()

        # Stop timers
        if self._refresh_timer:
            self._refresh_timer.stop()
            self._refresh_timer = None

        if self._process_check_timer:
            self._process_check_timer.stop()
            self._process_check_timer = None

        # Stop notification bridge timer
        if self.notification_bridge:
            self.notification_bridge.cleanup()

        # Disconnect all chat connections
        if self.chat_manager:
            self.chat_manager.disconnect_all()

        # Save chat window state
        if self._chat_window:
            self._chat_window.save_window_state()

        # Stop and wait for active workers to finish
        for worker in self._active_workers[:]:
            if worker.isRunning():
                worker.stop()
        for worker in self._active_workers[:]:
            if worker.isRunning():
                worker.wait(3000)
        self._active_workers.clear()

        # Flush any pending channel saves (debounced saves)
        if self.monitor:
            self.monitor.flush_pending_save()

        # Save settings
        self.save_settings()

        # Stop all streams
        if self.streamlink:
            self.streamlink.stop_all_streams()


def run(*, allow_multiple: bool = False) -> int:
    """Run the application."""
    # Import here to avoid circular imports
    from .main_window import MainWindow
    from .tray import TrayIcon, create_app_icon, is_tray_available

    # Must be set before QApplication is created — QWebEngineView requires
    # shared OpenGL contexts. Without this, Qt recreates window surfaces when
    # the first web view is shown, causing a Wayland unmap/remap that triggers
    # KDE's close animation.
    Application.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)

    app = Application()

    # Single-instance guard (after QApplication exists for QLocalServer/QMessageBox)
    guard: SingleInstanceGuard | None = None
    if not allow_multiple:
        from ..core.single_instance import SingleInstanceGuard

        guard = SingleInstanceGuard(parent=app)
        if guard.is_already_running():
            QMessageBox.warning(
                None,
                "Already Running",
                "Livestream List is already running.\n\n"
                "The existing window has been brought to the foreground.\n\n"
                "Use --allow-multiple to run multiple instances.",
            )
            return 0
        guard.start_listening()

    app.initialize()

    # Set application icon (used for taskbar/window icon)
    app.setWindowIcon(create_app_icon(64))

    # Create main window
    main_window = MainWindow(app)
    app.main_window = main_window

    # Connect single-instance raise signal to window focus
    if guard is not None:

        def _raise_window() -> None:
            main_window.showNormal()
            main_window.raise_()
            main_window.activateWindow()

        guard.raise_requested.connect(_raise_window)

    # Create tray icon if available
    if is_tray_available():

        def restore_window() -> None:
            """Restore and focus the main window.

            Uses showNormal() to restore from minimized state. This preserves
            window position on Wayland where hidden windows lose their geometry
            but minimized windows retain it.
            """
            main_window.showNormal()
            main_window.raise_()
            main_window.activateWindow()

        def _set_notif_enabled(enabled: bool) -> None:
            app.settings.notifications.enabled = enabled
            app.save_settings()

        tray = TrayIcon(
            main_window,
            on_open=restore_window,
            on_quit=main_window._quit_app,
            get_notifications_enabled=lambda: app.settings.notifications.enabled,
            set_notifications_enabled=_set_notif_enabled,
            on_show_notification_log=app.show_notification_log,
        )
        tray.show()
        app.tray_icon = tray

    # Show window
    main_window.show()

    # Connect cleanup
    app.aboutToQuit.connect(app.cleanup)

    # Clean up guard on quit
    if guard is not None:
        app.aboutToQuit.connect(guard.cleanup)

    # Start async initialization
    def on_channels_loaded(count: int) -> None:
        main_window.set_loading_complete()
        if count > 0:
            main_window.set_status("Updating stream status...")

    def on_init_complete() -> None:
        main_window._initial_check_complete = True
        main_window.refresh_stream_list()
        main_window.set_status("Ready")
        app.start_refresh_timer()
        # Mark initial load complete for notifications
        assert app.monitor is not None
        app.monitor.set_initial_load_complete()

    app.start_async_init(
        on_channels_loaded=on_channels_loaded,
        on_init_complete=on_init_complete,
    )

    # Once the event loop runs and the window is on screen: if settings.json
    # could not be read, say so before the user wonders where everything went.
    QTimer.singleShot(0, lambda: show_settings_load_problems(main_window))

    return app.exec()
