"""Shared scaffolding for the main-window usability tests (not a test module).

The real MainWindow runs offscreen against a stand-in application. Nothing
may reach the desktop, the network or the user's files: HOME and the XDG
directories are temporary, browsers and processes are blocked, and every
message box is answered by the test instead of being shown.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import subprocess
import time
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from livestream_list.core import urls
from livestream_list.core.chat import ChatLauncher
from livestream_list.core.models import Channel, Livestream, StreamPlatform
from livestream_list.core.monitor import StreamMonitor
from livestream_list.core.settings import Settings
from livestream_list.gui import window_utils
from livestream_list.gui.main_window import MainWindow
from livestream_list.gui.theme import ThemeManager


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        # A QGuiApplication left behind by another test cannot host widgets.
        app.shutdown()
        app = None
    return app or QApplication([])


@dataclass
class ShownBox:
    """One message box the code under test put up."""

    title: str
    text: str
    buttons: list[str]
    default: str
    clicked: str


@dataclass
class Boxes:
    """Answers message boxes and remembers them.

    ``answers`` are button labels, used in order. A box with no answer left
    is dismissed the way Escape would dismiss it.
    """

    answers: list[str] = field(default_factory=list)
    shown: list[ShownBox] = field(default_factory=list)

    @property
    def texts(self) -> list[str]:
        return [box.text for box in self.shown]

    @property
    def last(self) -> ShownBox:
        return self.shown[-1]

    def _exec(self, box: QMessageBox) -> int:
        labels = {button.text().replace("&", ""): button for button in box.buttons()}
        text = box.text()
        if box.informativeText():
            text += "\n\n" + box.informativeText()
        default = box.defaultButton()
        answer = self.answers.pop(0) if self.answers else ""
        if answer:
            assert answer in labels, f"no button {answer!r} among {sorted(labels)}"
            labels[answer].click()
        else:
            box.reject()
        self.shown.append(
            ShownBox(
                title=box.windowTitle(),
                text=text,
                buttons=list(labels),
                default=default.text().replace("&", "") if default else "",
                clicked=answer,
            )
        )
        return 0


def install_boxes(monkeypatch) -> Boxes:
    """Answer every message box from a script; wrap this in a ``boxes`` fixture."""
    recorder = Boxes()
    monkeypatch.setattr(QMessageBox, "exec", lambda box: recorder._exec(box))

    def static_box_used(*_args, **_kwargs):
        raise AssertionError("a Yes/No or OK static message box was used; name the buttons")

    for name in ("question", "information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, static_box_used)
    return recorder


@pytest.fixture(autouse=True)
def isolated(qapp, tmp_path, monkeypatch):
    """Throwaway config/data dirs, no desktop integration, theme state reset."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("XDG_CURRENT_DESKTOP", raising=False)

    def no_kwin(*_args, **_kwargs):
        raise AssertionError("a test tried to run qdbus6")

    monkeypatch.setattr(window_utils, "_qdbus6", no_kwin)

    # Nothing here may open a browser, start a player or any other program,
    # whatever a click happens to land on.
    def blocked(*_args, **_kwargs):
        return False

    def no_process(*args, **_kwargs):
        raise AssertionError(f"a test tried to start a process: {args!r}")

    monkeypatch.setattr(webbrowser, "open", blocked)
    monkeypatch.setattr(webbrowser, "open_new", blocked)
    monkeypatch.setattr(urls, "_open", blocked)
    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, no_process)
    for name in ("_open_url_in_browser", "open_chat", "open_channel", "open_chat_app_mode"):
        monkeypatch.setattr(ChatLauncher, name, blocked)
    monkeypatch.setattr(MainWindow, "_check_chaturbate_room_status", staticmethod(lambda _id: ""))

    # A message box nobody answers would block the test run for good. Tests
    # that expect one take the ``boxes`` fixture, which replaces this.
    def unexpected_box(box):
        raise AssertionError(f"unexpected message box: {box.text()!r}")

    monkeypatch.setattr(QMessageBox, "exec", unexpected_box)
    yield
    for widget in QApplication.topLevelWidgets():
        widget.hide()
        widget.deleteLater()
    pump(0)
    # Outside a running event loop a deferred delete waits until it is asked
    # for. Without this every window of every test stayed alive, and each
    # application-wide restyle got slower as they piled up.
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.setStyleSheet("")
    ThemeManager._settings = None
    ThemeManager._custom_theme_colors = None
    ThemeManager.invalidate_cache()


def pump(ms: int = 0) -> None:
    """Run the event loop for ``ms`` milliseconds."""
    end = time.monotonic() + ms / 1000
    while True:
        QApplication.processEvents()
        if time.monotonic() >= end:
            break
        time.sleep(0.005)


def pump_until(condition, timeout: float = 5.0) -> None:
    """Run the event loop until ``condition()`` is true."""
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out waiting for the GUI"
        QApplication.processEvents()
        time.sleep(0.005)


class FakePlacement:
    available = False

    def register_window(self, role, title, saved):
        pass

    def position(self, role):
        return None


class FakeStreamlink:
    """A launcher that never starts anything and fails the way a test asks."""

    def __init__(self, settings):
        self.settings = settings
        self.playing: set[str] = set()
        self.stopped: list[str] = []
        self.launched: list[str] = []
        self.preflight_problem: str | None = None
        self.launch_error = ""
        self.last_error = ""
        self.process: object | None = None

    def get_playing_streams(self):
        return list(self.playing)

    def is_playing(self, key):
        return key in self.playing

    def stop_stream(self, key):
        self.stopped.append(key)
        self.playing.discard(key)
        return True

    def preflight(self, livestream):
        return self.preflight_problem

    def launch(self, livestream, quality=None):
        self.launched.append(livestream.stream_key)
        self.last_error = self.launch_error
        if self.launch_error or self.process is None:
            return None
        self.playing.add(livestream.stream_key)
        return self.process


class FakeProcess:
    """What a started player looks like to the window: no output pipe."""

    stdout = None


class FakeTray:
    def __init__(self):
        self.notification_refreshes = 0

    def update_notifications_state(self):
        self.notification_refreshes += 1

    def refresh_icon(self):
        pass


class FakeApp(QObject):
    """What MainWindow reads off ``self.app``, and nothing else."""

    stream_online = Signal(object)
    refresh_complete = Signal()
    refresh_error = Signal(str)

    def __init__(self, settings: Settings, monitor: StreamMonitor):
        super().__init__()
        self.settings = settings
        self.monitor = monitor
        self.streamlink = FakeStreamlink(settings.streamlink)
        self.chat_manager = None
        self._chat_window = None
        self.tray_icon = None
        self.placement = FakePlacement()
        self.exit_codes: list[int] = []
        self.channel_saves = 0
        self.settings_saves = 0
        self.refreshes = 0
        self.refresh_timer_restarts = 0
        # Set to hold a manual refresh open: its callbacks wait here
        self.hold_refresh = False
        self.pending_refresh_callbacks: list = []

    def styleSheet(self):  # noqa: N802
        return QApplication.instance().styleSheet()

    def setStyleSheet(self, stylesheet):  # noqa: N802
        QApplication.instance().setStyleSheet(stylesheet)

    def setWindowIcon(self, icon):  # noqa: N802
        QApplication.instance().setWindowIcon(icon)

    def save_settings(self):
        self.settings_saves += 1

    def save_channels(self):
        self.channel_saves += 1

    def refresh(self, on_complete=None):
        self.refreshes += 1
        if self.hold_refresh:
            if on_complete:
                self.pending_refresh_callbacks.append(on_complete)
        elif on_complete:
            on_complete()

    def start_refresh_timer(self):
        self.refresh_timer_restarts += 1

    def exit(self, code=0):
        self.exit_codes.append(code)


def go_live(stream: Livestream) -> None:
    stream.live = True
    stream.title = "A title"
    stream.game = "Game"
    stream.viewers = 10
    stream.start_time = datetime.now(timezone.utc)


def add_channel(
    app: FakeApp,
    name: str,
    platform: StreamPlatform = StreamPlatform.TWITCH,
    live: bool = False,
    **channel_fields,
) -> Livestream:
    channel = Channel(
        channel_id=name.lower(), platform=platform, display_name=name, **channel_fields
    )
    stream = Livestream(channel=channel)
    if live:
        go_live(stream)
    app.monitor._channels[channel.unique_key] = channel
    app.monitor._livestreams[channel.unique_key] = stream
    return stream


def make_app(channels: int = 4, live: tuple[int, ...] = ()) -> FakeApp:
    settings = Settings()
    settings.streamlink.preview_on_hover = False
    ThemeManager.set_settings(settings)
    app = FakeApp(settings, StreamMonitor(settings))
    for i in range(channels):
        add_channel(app, f"Chan{i}", live=i in live)
    return app


def show(app: FakeApp, width: int = 600) -> MainWindow:
    window = MainWindow(app)
    window._initial_check_complete = True
    window.resize(width, 500)
    window.show()
    window.refresh_stream_list()
    pump(200)
    return window


def refresh(window: MainWindow) -> None:
    window.refresh_stream_list()
    pump(250)
