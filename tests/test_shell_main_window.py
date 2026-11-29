"""Tests that drive the real MainWindow offscreen against a stand-in application.

No network, no KWin, no real config: HOME and the XDG directories point at a
temporary directory, and the application object is a small fake that records
what the window asks of it.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import subprocess
import sys
import time
import webbrowser
from datetime import datetime, timezone

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget
from test_ux_main_support import install_boxes

from livestream_list.core import urls
from livestream_list.core.chat import ChatLauncher
from livestream_list.core.models import Channel, Livestream, StreamPlatform
from livestream_list.core.monitor import StreamMonitor
from livestream_list.core.settings import Settings, ThemeMode
from livestream_list.core.theme_data import BUILTIN_THEMES, theme_data_to_theme_colors
from livestream_list.gui import window_utils
from livestream_list.gui.main_window import MainWindow
from livestream_list.gui.theme import ThemeManager, get_app_stylesheet, get_theme


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        # A QGuiApplication left behind by another test cannot host widgets.
        app.shutdown()
        app = None
    return app or QApplication([])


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

    # Nothing here may reach the desktop or the network, whatever a click
    # happens to land on and whatever version of the code is under test: a
    # stray click on a row's browser or chat button would otherwise open a
    # real browser tab, and a play would start a real player.
    def blocked(*_args, **_kwargs):
        return False

    monkeypatch.setattr(webbrowser, "open", blocked)
    monkeypatch.setattr(webbrowser, "open_new", blocked)
    monkeypatch.setattr(urls, "_open", blocked)
    for name in ("_open_url_in_browser", "open_chat", "open_channel", "open_chat_app_mode"):
        monkeypatch.setattr(ChatLauncher, name, blocked)
    monkeypatch.setattr(MainWindow, "_check_chaturbate_room_status", staticmethod(lambda _id: ""))

    # A message box nobody answers would block the test run for good.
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


class FakePlacement:
    def __init__(self, available: bool = False, position: tuple[int, int] | None = None):
        self.available = available
        self._position = position

    def register_window(self, role, title, saved):
        pass

    def position(self, role):
        return self._position


class FakeStreamlink:
    def __init__(self):
        self.playing: set[str] = set()
        self.stopped: list[str] = []
        self.launched: list[str] = []
        self.last_error = ""

    def preflight(self, livestream):
        return None  # every program the launch needs is there

    def get_playing_streams(self):
        return list(self.playing)

    def is_playing(self, key):
        return key in self.playing

    def stop_stream(self, key):
        self.stopped.append(key)
        self.playing.discard(key)
        return True

    def launch(self, livestream, quality=None):
        # Never starts a player, whatever a test ends up clicking
        self.launched.append(livestream.stream_key)
        return None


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
        self.streamlink = FakeStreamlink()
        self.chat_manager = None
        self._chat_window = None
        self.tray_icon = None
        self.placement = FakePlacement()
        self.app_stylesheets_set = 0
        self.exit_codes: list[int] = []
        self.channel_saves = 0

    def styleSheet(self):  # noqa: N802
        return QApplication.instance().styleSheet()

    def setStyleSheet(self, stylesheet):  # noqa: N802
        self.app_stylesheets_set += 1
        QApplication.instance().setStyleSheet(stylesheet)

    def setWindowIcon(self, icon):  # noqa: N802
        QApplication.instance().setWindowIcon(icon)

    def save_settings(self):
        pass

    def save_channels(self):
        self.channel_saves += 1

    def refresh(self, on_complete=None):
        if on_complete:
            on_complete()

    def exit(self, code=0):
        self.exit_codes.append(code)


def make_app(channels: int = 4, live: tuple[int, ...] = (), hide_offline: bool = False) -> FakeApp:
    settings = Settings()
    settings.hide_offline = hide_offline
    settings.streamlink.preview_on_hover = False
    ThemeManager.set_settings(settings)
    monitor = StreamMonitor(settings)
    for i in range(channels):
        channel = Channel(
            channel_id=f"chan{i}", platform=StreamPlatform.TWITCH, display_name=f"Chan{i}"
        )
        stream = Livestream(channel=channel)
        if i in live:
            go_live(stream)
        monitor._channels[channel.unique_key] = channel
        monitor._livestreams[channel.unique_key] = stream
    return FakeApp(settings, monitor)


def go_live(stream: Livestream) -> None:
    stream.live = True
    stream.title = "A title"
    stream.game = "Game"
    stream.viewers = 10
    stream.start_time = datetime.now(timezone.utc)


def show(app: FakeApp) -> MainWindow:
    window = MainWindow(app)
    window._initial_check_complete = True
    window.resize(600, 500)
    window.show()
    window.refresh_stream_list()
    pump(200)
    return window


def refresh(window: MainWindow) -> None:
    window.refresh_stream_list()
    pump(250)


def row_of(window: MainWindow, stream_key: str) -> int:
    row = window._stream_model.row_for_stream_key(stream_key)
    assert row is not None
    return row


def row_center(window: MainWindow, row: int) -> QPoint:
    return window.stream_list.visualRect(window._stream_model.index(row)).center()


def double_click(window: MainWindow, pos: QPoint) -> None:
    """A real double-click: press, release, double-click, release."""
    viewport = window.stream_list.viewport()
    left, none = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    QTest.mousePress(viewport, left, none, pos)
    pump(20)
    QTest.mouseRelease(viewport, left, none, pos)
    pump(40)
    event = QMouseEvent(
        QEvent.Type.MouseButtonDblClick,
        QPointF(pos),
        QPointF(viewport.mapToGlobal(pos)),
        left,
        left,
        none,
    )
    QApplication.sendEvent(viewport, event)
    pump(20)
    QTest.mouseRelease(viewport, left, none, pos)
    pump(250)


# --- row height (finding: live rows lose their title line) -------------------


def test_row_gets_taller_in_the_list_when_its_channel_goes_live():
    app = make_app()
    window = show(app)
    key = "twitch:chan2"
    offline = window.stream_list.visualRect(window._stream_model.index(row_of(window, key)))

    go_live(app.monitor._livestreams[key])
    refresh(window)

    live = window.stream_list.visualRect(window._stream_model.index(row_of(window, key)))
    assert live.height() > offline.height()


# --- theme --------------------------------------------------------------------


def test_window_is_themed_at_startup():
    # Application.initialize() sets the app stylesheet before the window
    # exists. _apply_theme saw a matching app stylesheet and skipped the
    # window's own styling until a theme was picked from the menu.
    settings = Settings()
    ThemeManager.set_settings(settings)
    QApplication.instance().setStyleSheet(get_app_stylesheet())
    app = FakeApp(settings, StreamMonitor(settings))

    window = MainWindow(app)

    assert get_theme().toolbar_bg in window.styleSheet()
    assert get_theme().text_secondary in window.all_offline_label.styleSheet()
    assert get_theme().accent in window.auto_play_btn.styleSheet()


def test_theme_applied_behind_the_windows_back_still_reaches_the_stream_list():
    # The theme editor sets the app stylesheet itself and then calls
    # _apply_theme, which used to return early on the match.
    app = make_app()
    app.settings.theme_mode = ThemeMode.DARK
    ThemeManager.set_settings(app.settings)
    window = show(app)
    before = window._stream_delegate._widget_bg.name()

    theme = next(td for td in BUILTIN_THEMES.values() if td.base == "light")
    ThemeManager.set_custom_theme(theme_data_to_theme_colors(theme))
    app.settings.theme_mode = ThemeMode.CUSTOM
    app.settings.custom_theme_slug = theme.slug
    app.settings.custom_theme_base = theme.base
    ThemeManager.invalidate_cache()
    QApplication.instance().setStyleSheet(get_app_stylesheet())
    window._apply_theme()

    after = window._stream_delegate._widget_bg.name()
    assert after != before
    assert after == get_theme().widget_bg.lower()
    assert get_theme().toolbar_bg in window.styleSheet()


def test_unchanged_theme_is_not_reapplied():
    # setStyleSheet() costs a second or two on a full window, and
    # _apply_theme runs every time Preferences closes.
    app = make_app()
    window = show(app)
    applied = app.app_stylesheets_set
    delegate_calls = []
    window._stream_delegate.apply_theme = lambda: delegate_calls.append(1)

    window._apply_theme()

    assert app.app_stylesheets_set == applied
    assert delegate_calls == []


# --- YouTube keys ---------------------------------------------------------------


def test_deleting_a_live_youtube_channel_moves_it_to_the_trash(monkeypatch):
    settings = Settings()
    ThemeManager.set_settings(settings)
    monitor = StreamMonitor(settings)
    channel = Channel(channel_id="UCabc", platform=StreamPlatform.YOUTUBE, display_name="YT")
    stream = Livestream(channel=channel, live=True, video_id="VID123", title="t")
    monitor._channels[channel.unique_key] = channel
    monitor._livestreams[stream.stream_key] = stream
    app = FakeApp(settings, monitor)
    window = show(app)
    install_boxes(monkeypatch).answers = ["Move to Trash"]

    window._toggle_selection_mode()
    window._stream_model.toggle_selection(window._stream_model.index(0))
    window._delete_selected()

    assert monitor.channels == []
    assert [entry["channel_id"] for entry in monitor.get_trash()] == ["UCabc"]
    assert monitor.livestreams == []


def test_stop_button_stops_a_playing_youtube_stream():
    settings = Settings()
    settings.streamlink.preview_on_hover = False
    ThemeManager.set_settings(settings)
    monitor = StreamMonitor(settings)
    channel = Channel(channel_id="UCabc", platform=StreamPlatform.YOUTUBE, display_name="YT")
    stream = Livestream(channel=channel, live=True, video_id="VID123", title="t")
    monitor._channels[channel.unique_key] = channel
    monitor._livestreams[stream.stream_key] = stream
    app = FakeApp(settings, monitor)
    app.streamlink.playing.add(stream.stream_key)
    window = show(app)

    play_rect = window._stream_delegate._button_rects[0]["play"]
    QTest.mouseClick(
        window.stream_list.viewport(),
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        play_rect.center(),
    )
    pump(50)

    assert app.streamlink.stopped == ["youtube:UCabc:VID123"]
    assert app.streamlink.playing == set()


# --- double-click ---------------------------------------------------------------


def test_double_clicking_a_row_plays_it():
    app = make_app(live=(1,))
    window = show(app)
    launched = []
    window.play_stream = lambda ls: launched.append(ls.stream_key)
    row = row_of(window, "twitch:chan1")
    # Left part of the row, well clear of the buttons on the right
    pos = QPoint(120, row_center(window, row).y())

    double_click(window, pos)

    assert launched == ["twitch:chan1"]


def test_double_clicking_the_favourite_star_does_not_play_the_stream():
    app = make_app(live=(1,))
    window = show(app)
    launched = []
    window.play_stream = lambda ls: launched.append(ls.stream_key)
    row = row_of(window, "twitch:chan1")
    star = window._stream_delegate._button_rects[row]["favorite"].center()

    double_click(window, star)

    assert launched == []
    assert app.monitor._channels["twitch:chan1"].favorite is True


def test_double_clicking_in_selection_mode_does_not_play_the_stream():
    app = make_app(live=(1,))
    window = show(app)
    launched = []
    window.play_stream = lambda ls: launched.append(ls.stream_key)
    window._toggle_selection_mode()
    pump(100)
    row = row_of(window, "twitch:chan1")

    double_click(window, QPoint(160, row_center(window, row).y()))

    assert launched == []


def test_favourite_click_does_not_start_a_save_worker():
    # monitor.set_favorite already schedules a debounced save. The extra
    # app.save_channels() started a worker thread per click, and that worker
    # reset the API sessions a running refresh was using.
    app = make_app()
    window = show(app)

    window._on_toggle_favorite("twitch:chan0")
    window._on_toggle_auto_launch("twitch:chan0")

    assert app.monitor._channels["twitch:chan0"].favorite is True
    assert app.monitor._channels["twitch:chan0"].auto_launch is True
    assert app.channel_saves == 0
    app.monitor.flush_pending_save()


# --- selection mode -------------------------------------------------------------


def test_ticking_a_checkbox_updates_the_selected_count():
    app = make_app()
    window = show(app)
    window._toggle_selection_mode()
    pump(150)

    checkbox = window._stream_delegate._button_rects[1]["checkbox"]
    QTest.mouseClick(
        window.stream_list.viewport(),
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        checkbox.center(),
    )
    pump(50)

    assert window._stream_model.get_selection_count() == 1
    assert window.selection_count_label.text() == "1 selected"


def test_filtering_keeps_the_selection_and_the_count_stays_right():
    app = make_app()
    window = show(app)
    window._toggle_selection_mode()
    window._select_all()
    assert window.selection_count_label.text() == "4 selected"

    window.name_filter_edit.setText("chan3")
    pump(450)

    assert window._stream_model.rowCount() == 1
    assert window._stream_model.get_selection_count() == 4
    assert window.selection_count_label.text() == "4 selected"


def test_selection_forgets_channels_that_were_removed():
    app = make_app()
    window = show(app)
    window._toggle_selection_mode()
    window._select_all()

    app.monitor.remove_channels(["twitch:chan0"])
    refresh(window)

    assert window.selection_count_label.text() == "3 selected"


def test_shift_click_ranges_from_the_anchor_channel_not_its_old_row():
    app = make_app()
    window = show(app)
    window._toggle_selection_mode()
    pump(150)
    viewport = window.stream_list.viewport()
    left = Qt.MouseButton.LeftButton
    model = window._stream_model

    # Plain click on chan0 (row 0) makes it the anchor
    QTest.mouseClick(
        viewport, left, Qt.KeyboardModifier.NoModifier, QPoint(160, row_center(window, 0).y())
    )
    pump(50)
    # The list is re-sorted: chan0 is now the last row
    model.set_streams(list(reversed(model.get_streams())))
    pump(100)
    assert row_of(window, "twitch:chan0") == 3

    # Shift+click chan1 (row 2): the range is chan1..chan0, rows 2-3
    QTest.mouseClick(
        viewport, left, Qt.KeyboardModifier.ShiftModifier, QPoint(160, row_center(window, 2).y())
    )
    pump(50)

    assert sorted(model.get_selected_keys()) == ["twitch:chan0", "twitch:chan1"]


def test_leaving_selection_mode_forgets_the_anchor():
    app = make_app()
    window = show(app)
    window._toggle_selection_mode()
    pump(150)
    QTest.mouseClick(
        window.stream_list.viewport(),
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        QPoint(160, row_center(window, 1).y()),
    )
    pump(50)
    assert window._selection_anchor_key == window._stream_model.get_streams()[1].stream_key

    window._exit_selection_mode()

    assert window._selection_anchor_key is None


# --- status bar -----------------------------------------------------------------


def test_live_count_follows_the_list_when_everything_goes_offline():
    app = make_app(channels=3, live=(0,), hide_offline=True)
    window = show(app)
    assert window.live_count_label.text() == "1 live / 3 total"

    app.monitor._livestreams["twitch:chan0"].live = False
    refresh(window)

    assert window.stack.currentIndex() == 2  # "All channels are offline"
    assert window.live_count_label.text() == "0 live / 3 total"


def test_status_bar_shows_channel_names_literally():
    app = make_app()
    window = show(app)

    window.set_status("<i>Chan</i> is live!")

    assert window.status_label.textFormat() == Qt.TextFormat.PlainText
    assert window.status_label.text() == "<i>Chan</i> is live!"


def test_whisper_banner_shows_the_sender_name_literally():
    app = make_app()
    window = show(app)

    window.show_whisper_banner("<b>mallory</b>", "42")
    label = window._whisper_banner._label
    window._whisper_banner._dismiss()

    assert label.textFormat() == Qt.TextFormat.PlainText
    assert label.text() == "Whisper from <b>mallory</b>"


def test_tray_notifications_tick_is_refreshed_when_settings_are_applied():
    app = make_app()
    window = show(app)
    app.tray_icon = FakeTray()

    window._apply_settings()

    assert app.tray_icon.notification_refreshes == 1


# --- window position without KWin ------------------------------------------------


def _positioned_app(x: int, y: int, available: bool) -> FakeApp:
    app = make_app()
    app.settings.window.x = x
    app.settings.window.y = y
    app.placement = FakePlacement(available=available)
    return app


def test_saved_position_is_restored_when_kwin_placement_is_unavailable():
    # Windows, X11, non-KDE desktops: move() works there, and nothing else
    # is going to put the window back.
    window = MainWindow(_positioned_app(100, 120, available=False))

    assert window.pos() == QPoint(100, 120)


def test_window_is_not_moved_by_qt_when_kwin_does_the_placing():
    window = MainWindow(_positioned_app(100, 120, available=True))

    assert window.pos() == QPoint(0, 0)


def test_position_that_is_no_longer_on_any_screen_is_not_restored():
    window = MainWindow(_positioned_app(50_000, 50_000, available=False))

    assert window.pos() == QPoint(0, 0)


def test_position_from_qt_is_saved_when_kwin_reports_none():
    app = _positioned_app(100, 120, available=False)
    window = MainWindow(app)
    window.resize(640, 480)
    window.move(210, 230)

    window._save_window_geometry()

    assert (app.settings.window.x, app.settings.window.y) == (210, 230)
    assert (app.settings.window.width, app.settings.window.height) == (640, 480)


def test_maximized_window_does_not_overwrite_the_normal_geometry():
    app = _positioned_app(100, 120, available=False)
    app.settings.window.width, app.settings.window.height = 640, 480
    window = MainWindow(app)
    window.setWindowState(Qt.WindowState.WindowMaximized)

    window._save_window_geometry()

    assert (app.settings.window.x, app.settings.window.y) == (100, 120)
    assert (app.settings.window.width, app.settings.window.height) == (640, 480)


def test_minimized_window_keeps_its_saved_position():
    app = _positioned_app(100, 120, available=False)
    window = MainWindow(app)
    window.setWindowState(Qt.WindowState.WindowMinimized)
    window.move(-32000, -32000)  # where Windows parks a minimized window

    window._save_window_geometry()

    assert (app.settings.window.x, app.settings.window.y) == (100, 120)


def test_kwin_position_still_wins_when_available():
    app = _positioned_app(100, 120, available=True)
    app.placement = FakePlacement(available=True, position=(5484, 894))
    window = MainWindow(app)

    window._save_window_geometry()

    assert (app.settings.window.x, app.settings.window.y) == (5484, 894)


# --- quitting ---------------------------------------------------------------------


def test_quit_closes_every_other_window_and_exits():
    # A chat pop-out is an independent top-level window. With one open, Qt's
    # "last window closed" never came and the process stayed alive behind a
    # closed main window.
    app = make_app()
    window = show(app)
    popout = QWidget()
    popout.setWindowTitle("Chat - somebody")
    popout.show()
    hidden = QWidget()
    pump(20)

    window._quit_app()

    assert not window.isVisible()
    assert not popout.isVisible()
    assert not hidden.isVisible()
    assert app.exit_codes == [0]


def test_closing_to_the_tray_does_not_quit():
    app = make_app()
    app.settings.close_to_tray = True
    app.settings.close_to_tray_asked = True
    window = show(app)
    app.tray_icon = FakeTray()
    popout = QWidget()
    popout.show()

    window.close()

    assert popout.isVisible()
    assert app.exit_codes == []


def test_quitting_with_a_console_open_neither_blocks_nor_keeps_the_window():
    # The console used to wait two seconds for a reader thread that is
    # blocked for as long as the stream plays, and then the reader (a QThread
    # owned by the window) was destroyed while running: SIGABRT, and none of
    # the application's cleanup ran.
    app = make_app(live=(1,))
    window = show(app)
    stream = app.monitor._livestreams["twitch:chan1"]
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; print('hello', flush=True); time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        app.settings.streamlink.show_console = True
        window.attach_console(stream, process)
        pump(400)
        console = window._console_windows["twitch:chan1"]
        assert console.isVisible()
        assert "hello" in console._text.toPlainText()

        started = time.monotonic()
        window._quit_app()
        elapsed = time.monotonic() - started
        pump(50)

        assert elapsed < 0.5
        assert window._console_windows == {}
        assert app.exit_codes == [0]
    finally:
        process.kill()
        process.wait()


def test_stopping_a_stream_closes_its_console():
    app = make_app(live=(1,))
    window = show(app)
    stream = app.monitor._livestreams["twitch:chan1"]
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        app.settings.streamlink.show_console = True
        window.attach_console(stream, process)
        pump(100)
        console = window._console_windows["twitch:chan1"]

        window._on_stop_stream("twitch:chan1")

        assert not console.isVisible()
        assert window._console_windows == {}
    finally:
        process.kill()
        process.wait()


def test_closing_a_console_by_hand_forgets_it():
    app = make_app(live=(1,))
    window = show(app)
    stream = app.monitor._livestreams["twitch:chan1"]
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        app.settings.streamlink.show_console = True
        window.attach_console(stream, process)
        pump(100)

        window._console_windows["twitch:chan1"].close()

        assert window._console_windows == {}
    finally:
        process.kill()
        process.wait()
