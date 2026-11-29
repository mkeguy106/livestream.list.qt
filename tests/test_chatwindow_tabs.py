"""Chat window behaviour: tabs, pop-outs, whispers and shared-settings relayout.

The window is driven offscreen against a stand-in ChatManager, so no network
connection, emote cache or keyring is involved.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Qt, Signal  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QMainWindow, QWidget  # noqa: E402

from livestream_list.chat.models import ChatMessage, ChatUser  # noqa: E402
from livestream_list.core import credential_store  # noqa: E402
from livestream_list.core.models import Channel, Livestream, StreamPlatform  # noqa: E402
from livestream_list.core.settings import Settings  # noqa: E402
from livestream_list.gui.chat import chat_window as cw  # noqa: E402


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    if not isinstance(app, QApplication):
        pytest.skip("a non-widget Qt application already exists in this process")
    return app


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))
    monkeypatch.delenv("XDG_CURRENT_DESKTOP", raising=False)
    # Settings.save() writes tokens to the system keyring. Nothing here may.
    monkeypatch.setattr(credential_store, "is_available", lambda: False)


def _settle(app: QApplication) -> None:
    for _ in range(5):
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class _GifTimer(QObject):
    tick = Signal(int)

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class _FakeChatManager(QObject):
    """The signals and calls ChatWindow uses, with no connections behind them."""

    messages_received = Signal(str, list)
    moderation_received = Signal(str, object)
    chat_opened = Signal(str, object)
    chat_closed = Signal(str)
    chat_connected = Signal(str)
    emote_cache_updated = Signal()
    emote_map_updated = Signal(str)
    auth_state_changed = Signal(bool)
    chat_error = Signal(str, str)
    chat_disconnected = Signal(str)
    chat_reconnecting = Signal(str, float)
    chat_reconnect_failed = Signal(str)
    socials_fetched = Signal(str, dict)
    sub_anniversary_fetched = Signal(str, dict)
    whisper_received = Signal(str, object)
    room_state_changed = Signal(str, object)
    hype_train_event = Signal(str, object)
    raid_received = Signal(str, object)
    badge_map_ready = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.emote_cache = None
        self.gif_timer = _GifTimer()
        self.closed: list[str] = []

    def get_metrics(self) -> dict[str, int]:
        return dict.fromkeys(
            (
                "disk_bytes",
                "emote_mem",
                "emote_animated",
                "emote_pending",
                "disk_limit_mb",
                "downloads_queued",
                "downloads_inflight",
                "message_queue",
            ),
            0,
        )

    def open_chat(self, livestream: Livestream) -> None:
        self.chat_opened.emit(livestream.stream_key, livestream)

    def close_chat(self, channel_key: str) -> None:
        self.closed.append(channel_key)
        self.chat_closed.emit(channel_key)

    def on_emote_settings_changed(self) -> None:
        pass

    def get_emote_map(self, _key: str) -> dict[str, object]:
        return {}

    def get_channel_emote_names(self, _key: str) -> set[str]:
        return set()

    def get_user_emote_names(self) -> set[str]:
        return set()


class _FakeChat(QWidget):
    """Stands in for a channel's ChatWidget where its internals do not matter."""

    font_size_changed = Signal(int)
    settings_changed = Signal()

    def __init__(self, channel_key: str, livestream: Livestream, parent: QWidget) -> None:
        super().__init__(parent)
        self.channel_key = channel_key
        self.livestream = livestream
        self.relayouts = 0
        self.cleaned_up = False

    def invalidate_message_layout(self) -> None:
        self.relayouts += 1

    def cleanup(self) -> None:
        self.cleaned_up = True

    def apply_theme(self) -> None:
        pass

    def update_livestream(self, livestream: Livestream) -> None:
        self.livestream = livestream

    def update_banner_settings(self) -> None:
        pass

    def has_animated_emotes(self) -> bool:
        return False

    def set_animation_enabled(self, _enabled: bool) -> None:
        pass

    def set_spellcheck_enabled(self, _enabled: bool) -> None:
        pass

    def set_autocorrect_enabled(self, _enabled: bool) -> None:
        pass


def _livestream(name: str, platform: StreamPlatform = StreamPlatform.TWITCH) -> Livestream:
    return Livestream(channel=Channel(channel_id=name, platform=platform, display_name=name))


@pytest.fixture
def window(qapp: QApplication, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    settings = Settings()
    monkeypatch.setattr(settings, "save", lambda *args, **kwargs: None)
    settings.twitch.access_token = "token"

    def fake_widget(self: cw.ChatWindow, channel_key: str, livestream: Livestream) -> _FakeChat:
        widget = _FakeChat(channel_key, livestream, self._tab_widget)
        widget.font_size_changed.connect(self._on_font_size_changed)
        widget.settings_changed.connect(self._on_settings_changed)
        return widget

    monkeypatch.setattr(cw.ChatWindow, "_create_native_chat_widget", fake_widget)
    win = cw.ChatWindow(_FakeChatManager(), settings)  # type: ignore[arg-type]
    yield win
    for popout in list(win._popout_windows.values()):
        popout.closed.disconnect()
        popout.close()
    win._metrics_timer.stop()  # type: ignore[union-attr]
    win.hide()
    win.deleteLater()
    _settle(qapp)


def _open(win: cw.ChatWindow, *names: str) -> list[_FakeChat]:
    for name in names:
        win.open_chat(_livestream(name))
    return [win._widgets[f"twitch:{name}"] for name in names]  # type: ignore[misc]


# --- shared settings -------------------------------------------------------


def test_a_settings_toggle_relayouts_every_chat_including_popouts(window: cw.ChatWindow):
    one, two, three = _open(window, "one", "two", "three")
    window._on_popout_requested("twitch:three")

    two.settings_changed.emit()

    assert (one.relayouts, two.relayouts, three.relayouts) == (1, 1, 1)


def test_zoom_in_a_popout_relayouts_every_chat(window: cw.ChatWindow):
    one, two = _open(window, "one", "two")
    window._on_popout_requested("twitch:two")

    two.font_size_changed.emit(17)

    assert window.settings.chat.builtin.font_size == 17
    assert (one.relayouts, two.relayouts) == (1, 1)


def test_the_preferences_dialog_path_relayouts_every_chat(window: cw.ChatWindow):
    """Preferences calls the window's update_* methods, never settings_changed."""
    one, two = _open(window, "one", "two")

    # Exactly what preferences/chat_tab.py does after writing the settings.
    window.update_tab_style()
    window.update_animation_state()
    window.update_banner_settings()
    window.update_metrics_bar()
    window.update_spellcheck()

    assert (one.relayouts, two.relayouts) == (1, 1)


def test_relayout_reaches_real_message_views(qapp: QApplication, window: cw.ChatWindow):
    """End to end with real ChatWidgets: a hidden tab picks the change up when shown."""
    window.show()
    for name in ("alice", "bob"):
        window._create_dm_tab(f"twitch:__dm__{name}", name, "1")
    alice = window._widgets["twitch:__dm__alice"]
    bob = window._widgets["twitch:__dm__bob"]
    text = "a message long enough to wrap onto several lines in a chat window " * 3
    for widget in (alice, bob):
        widget.add_messages([_whisper("someone", text), _whisper("someone", "ok")])  # type: ignore[attr-defined]

    def show_tab(widget: QWidget) -> None:
        window._tab_widget.setCurrentIndex(window._tab_widget.indexOf(widget))
        # Outlast the widget's own relayout-after-resize debounce, so that
        # what follows can only be explained by the settings change.
        QTest.qWait(120)

    def row_height(widget: QWidget) -> int:
        # Where the view actually placed the second row. (A row's own
        # visualRect height is asked of the delegate live, so it would not
        # show a layout that was never redone.)
        view = widget._list_view  # type: ignore[attr-defined]
        model = view.model()
        return view.visualRect(model.index(1, 0)).top() - view.visualRect(model.index(0, 0)).top()

    show_tab(bob)
    show_tab(alice)
    before = row_height(alice)
    assert row_height(bob) == before

    # Zoom from bob, which is not the current tab (as a popped-out chat is not).
    bob.settings.font_size = 22  # type: ignore[attr-defined]
    bob.font_size_changed.emit(22)  # type: ignore[attr-defined]
    _settle(qapp)
    assert row_height(alice) > before

    window._tab_widget.setCurrentIndex(window._tab_widget.indexOf(bob))
    _settle(qapp)
    assert row_height(bob) == row_height(alice)


# --- closing ---------------------------------------------------------------


def test_closing_a_channel_tab_cleans_the_widget_up(window: cw.ChatWindow):
    (one,) = _open(window, "one")
    window._on_tab_close(0)
    assert one.cleaned_up


def test_closing_a_whisper_tab_cleans_the_widget_up(
    qapp: QApplication, window: cw.ChatWindow, monkeypatch: pytest.MonkeyPatch
):
    _open(window, "one")
    window.open_dm_tab("stranger", "42")
    dm = window._widgets["twitch:__dm__stranger"]
    cleaned: list[bool] = []
    # ChatWidget.cleanup() is added by another change; any widget that has
    # one must have it called on this path too.
    monkeypatch.setattr(dm, "cleanup", lambda: cleaned.append(True), raising=False)

    window._on_tab_close(window._tab_widget.indexOf(dm))

    assert cleaned == [True]
    assert "twitch:__dm__stranger" not in window._widgets


def test_close_all_closes_popped_out_chats_too(window: cw.ChatWindow):
    one, two = _open(window, "one", "two")
    window._on_popout_requested("twitch:two")

    window.close_all()

    assert window._widgets == {}
    assert window._popout_windows == {}
    assert one.cleaned_up and two.cleaned_up


# --- pop-outs --------------------------------------------------------------


def test_opening_a_popped_out_channel_raises_its_own_window(window: cw.ChatWindow):
    _open(window, "one")
    window.show()
    window._on_popout_requested("twitch:one")
    popout = window._popout_windows["twitch:one"]
    assert not window.isVisible(), "the main window has no tabs left to show"

    popout.showMinimized()
    window.open_chat(_livestream("one"))

    assert not window.isVisible()
    assert popout.isVisible() and not popout.isMinimized()


def test_main_window_stays_when_other_tabs_remain(window: cw.ChatWindow):
    _open(window, "one", "two")
    window.show()

    window._on_popout_requested("twitch:two")

    assert window.isVisible()
    assert window._tab_widget.count() == 1


def test_popping_back_in_shows_the_main_window_again(window: cw.ChatWindow):
    _open(window, "one")
    window.show()
    window._on_popout_requested("twitch:one")

    window._on_popin_requested("twitch:one")

    assert window.isVisible()
    assert window._tab_widget.count() == 1


# --- whispers --------------------------------------------------------------


def _whisper(sender: str, text: str = "psst", target: str | None = None) -> ChatMessage:
    return ChatMessage(
        id=f"w-{sender}-{target}-{len(text)}",
        user=ChatUser(id="42", name=sender, display_name=sender, platform=StreamPlatform.TWITCH),
        text=text,
        timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        platform=StreamPlatform.TWITCH,
        is_whisper=True,
        whisper_target=target,
    )


def test_incoming_whisper_does_not_take_the_tab_or_the_keyboard(
    qapp: QApplication, window: cw.ChatWindow
):
    window.show()
    window.open_dm_tab("friend", "7")  # a real ChatWidget the user is typing in
    friend = window._widgets["twitch:__dm__friend"]
    _settle(qapp)
    friend._input.setFocus()  # type: ignore[attr-defined]
    _settle(qapp)
    assert window.focusWidget() is friend._input  # type: ignore[attr-defined]

    window._on_whisper_received("twitch", _whisper("stranger"))
    _settle(qapp)

    stranger = window._widgets["twitch:__dm__stranger"]
    stranger_index = window._tab_widget.indexOf(stranger)
    assert window._tab_widget.currentWidget() is friend
    assert window.focusWidget() is friend._input  # type: ignore[attr-defined]
    assert window._tab_widget.tabBar()._tabs[stranger_index]._flash_timer is not None


def test_first_whisper_into_an_empty_window_is_shown(qapp: QApplication, window: cw.ChatWindow):
    window._on_whisper_received("twitch", _whisper("stranger"))
    assert window._tab_widget.currentWidget() is window._widgets["twitch:__dm__stranger"]
    assert window.isVisible()


def test_a_whisper_we_send_opens_its_tab(qapp: QApplication, window: cw.ChatWindow):
    _open(window, "one")
    window._on_whisper_received("twitch", _whisper("me", target="buddy"))
    assert window._tab_widget.currentWidget() is window._widgets["twitch:__dm__buddy"]


def test_opening_a_whisper_tab_on_purpose_switches_to_it(window: cw.ChatWindow):
    _open(window, "one")
    window.open_dm_tab("buddy", "9")
    assert window._tab_widget.currentWidget() is window._widgets["twitch:__dm__buddy"]


# --- tab bar ---------------------------------------------------------------


def test_tab_added_in_the_background_keeps_the_current_tab(qapp: QApplication):
    tabs = cw.FlowTabWidget()
    first, second = QWidget(), QWidget()
    icon = cw._create_dot_icon(Qt.GlobalColor.red)  # type: ignore[arg-type]

    assert tabs.addTab(first, icon, "first", activate=False) == 0
    assert tabs.currentWidget() is first  # the only tab is always shown

    assert tabs.addTab(second, icon, "second", activate=False) == 1
    assert tabs.currentWidget() is first
    assert tabs._stack.currentWidget() is first


def _drag_bar(qapp: QApplication) -> tuple[QMainWindow, cw._FlowTabBar, list[tuple[int, int]]]:
    host = QMainWindow()
    tabs = cw.FlowTabWidget()
    host.setCentralWidget(tabs)
    host.resize(600, 400)
    icon = cw._create_dot_icon(Qt.GlobalColor.red)  # type: ignore[arg-type]
    tabs.addTab(QWidget(), icon, "xqc")
    tabs.addTab(QWidget(), icon, "a_very_long_channel_display_name")
    host.show()
    qapp.processEvents()
    bar = tabs.tabBar()
    moves: list[tuple[int, int]] = []
    bar.tab_moved.connect(lambda a, b: moves.append((a, b)))
    return host, bar, moves


def _move(bar: cw._FlowTabBar, x: int, y: int = 10) -> None:
    point = QPointF(x, y)
    bar.mouseMoveEvent(
        QMouseEvent(
            QEvent.Type.MouseMove,
            point,
            point,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )


def test_dragging_a_tab_onto_a_wider_one_does_not_flip_flop(qapp: QApplication):
    host, bar, moves = _drag_bar(qapp)
    wide = bar._tabs[1].geometry()
    bar._start_tab_drag(bar._tabs[0])

    for jitter in range(10):  # the pointer has only just crossed into the wide tab
        _move(bar, wide.x() + 5 + jitter % 2)
    assert moves == []

    for jitter in range(10):  # now past its midpoint
        _move(bar, wide.center().x() + 5 + jitter % 2)
    assert moves == [(0, 1)]
    host.close()


def test_dragging_a_wide_tab_back_over_a_narrow_one_swaps_once(qapp: QApplication):
    host, bar, moves = _drag_bar(qapp)
    narrow = bar._tabs[0].geometry()
    bar._start_tab_drag(bar._tabs[1])

    _move(bar, narrow.right() - 3)
    assert moves == []
    for jitter in range(10):
        _move(bar, narrow.center().x() - 3 - jitter % 2)
    assert moves == [(1, 0)]
    host.close()
