"""Chat window: menus that say what they do, ways out of dead ends, window position.

Driven offscreen against the stand-in ChatManager from ``test_chatwindow_tabs``.
Nothing here opens a dialog, a browser or a connection.
"""

# ruff: noqa: F811
# (pytest fixtures imported from the shared support module are requested by name)

from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QMenu
from test_chatwindow_tabs import (  # noqa: F401
    _FakeChat,
    _FakeChatManager,
    _isolated,
    _livestream,
    _settle,
    qapp,
)

from livestream_list.chat.models import ChatMessage, ChatUser
from livestream_list.core.models import StreamPlatform
from livestream_list.core.settings import Settings
from livestream_list.gui.chat import chat_window as cw
from livestream_list.gui.chat.chat_widget import LOGIN_LINK, ChatWidget


class _Manager(_FakeChatManager):
    """The stand-in manager, plus what a real ChatWidget's tab needs from it."""

    def __init__(self) -> None:
        super().__init__()
        self.reconnects: list[str] = []
        self.chat_log_writer = _NoHistory()

    def reconnect_chat(self, channel_key: str) -> None:
        self.reconnects.append(channel_key)


class _NoHistory:
    class settings:  # noqa: N801 - attribute of the real writer
        enabled = False
        load_history_on_open = False


class _Placement:
    """What ChatWindow uses of KWinPlacement."""

    def __init__(self, available: bool, position: tuple[int, int] | None = None) -> None:
        self.available = available
        self._position = position
        self.registered: list[tuple[str, str, Any]] = []

    def register_window(self, role: str, title: str, saved: Any) -> None:
        self.registered.append((role, title, saved))

    def position(self, role: str) -> tuple[int, int] | None:
        return self._position


def _settings(x: int | None = None, y: int | None = None) -> Settings:
    settings = Settings()
    settings.save = lambda *args, **kwargs: None  # type: ignore[method-assign]
    settings.twitch.access_token = "token"
    window = settings.chat.builtin.window
    window.x, window.y, window.width, window.height = x, y, 420, 560
    # No spellcheck backend, no title or socials fetches in a real ChatWidget
    settings.chat.builtin.spellcheck_enabled = False
    settings.chat.builtin.autocorrect_enabled = False
    return settings


@pytest.fixture
def make_window(qapp: QApplication):  # type: ignore[no-untyped-def]
    made: list[cw.ChatWindow] = []

    def make(settings: Settings | None = None, placement: Any = None) -> cw.ChatWindow:
        win = cw.ChatWindow(_Manager(), settings or _settings(), placement)  # type: ignore[arg-type]
        made.append(win)
        return win

    yield make
    for win in made:
        for popout in list(win._popout_windows.values()):
            popout.closed.disconnect()
            popout.close()
        win._metrics_timer.stop()  # type: ignore[union-attr]
        win.hide()
        win.deleteLater()
    _settle(qapp)


@pytest.fixture
def fake_tabs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Channel tabs hold a bare stand-in widget instead of a ChatWidget."""

    def fake_widget(self: cw.ChatWindow, channel_key: str, livestream: Any) -> _FakeChat:
        return _FakeChat(channel_key, livestream, self._tab_widget)

    monkeypatch.setattr(cw.ChatWindow, "_create_native_chat_widget", fake_widget)


def _labels(menu: Any) -> list[str]:
    return [action.text() for action in menu.actions() if not action.isSeparator()]


def _chat_menu(win: cw.ChatWindow) -> QMenu:
    return next(menu for menu in win.menuBar().findChildren(QMenu) if menu.title() == "Chat")


# --- menus ---------------------------------------------------------------------


def test_chat_menu_calls_the_dialog_preferences(make_window: Any) -> None:
    win = make_window()
    asked: list[bool] = []
    win.chat_settings_requested.connect(lambda: asked.append(True))
    chat_menu = _chat_menu(win)
    actions = {action.text(): action for action in chat_menu.actions()}

    assert "Preferences..." in actions
    assert "Settings..." not in actions

    actions["Preferences..."].trigger()

    assert asked == [True]


def test_chat_menu_shortcuts_are_unchanged(make_window: Any) -> None:
    win = make_window()
    chat_menu = _chat_menu(win)
    shortcuts = {action.text(): action.shortcut().toString() for action in chat_menu.actions()}

    assert shortcuts["New Whisper..."] == "Ctrl+W"
    assert shortcuts["Preferences..."] == "Ctrl+,"
    assert shortcuts["Zoom In"] == "Ctrl+="
    assert shortcuts["Zoom Out"] == "Ctrl+-"


def test_tab_menu_can_close_the_tab(make_window: Any, fake_tabs: None) -> None:
    win = make_window()
    for name in ("one", "two", "three"):
        win.open_chat(_livestream(name))

    menu = win._build_tab_context_menu(1)

    assert _labels(menu) == ["Pop Out", "Close Tab"]

    menu.actions()[-1].trigger()

    assert win.chat_manager.closed == ["twitch:two"]
    assert sorted(win._widgets) == ["twitch:one", "twitch:three"]


def test_tab_menu_pop_out_still_pops_out(make_window: Any, fake_tabs: None) -> None:
    win = make_window()
    win.open_chat(_livestream("one"))
    win.open_chat(_livestream("two"))

    win._build_tab_context_menu(0).actions()[0].trigger()

    assert list(win._popout_windows) == ["twitch:one"]


def test_tab_menu_for_a_tab_that_is_gone_is_empty(make_window: Any, fake_tabs: None) -> None:
    win = make_window()

    assert win._build_tab_context_menu(3) is None


# --- ways out of a dead end ------------------------------------------------------


def _real_tab(win: cw.ChatWindow, authenticated: bool) -> ChatWidget:
    win.settings.twitch.access_token = "token" if authenticated else ""
    win.open_chat(_livestream("somechan"))
    widget = win._widgets["twitch:somechan"]
    assert isinstance(widget, ChatWidget)
    return widget


def test_log_in_link_opens_preferences_on_the_accounts_tab(
    qapp: QApplication,
    make_window: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = make_window()
    opened: list[bool] = []
    monkeypatch.setattr(win, "_show_accounts_preferences", lambda: opened.append(True))
    widget = _real_tab(win, authenticated=False)

    widget._auth_banner.linkActivated.emit(LOGIN_LINK)

    # Not from inside the click: the dialog runs its own event loop.
    assert opened == []
    _settle(qapp)
    assert opened == [True]


class _MainWindow:
    def __init__(self) -> None:
        self.tabs: list[int] = []

    def show_preferences_dialog(self, initial_tab: int = 0) -> None:
        self.tabs.append(initial_tab)


def test_accounts_preferences_go_through_the_main_window(
    qapp: QApplication,
    make_window: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = make_window()
    main_window = _MainWindow()
    monkeypatch.setattr(qapp, "main_window", main_window, raising=False)

    win._show_accounts_preferences()

    assert main_window.tabs == [cw.PREFERENCES_ACCOUNTS_TAB]


def test_accounts_tab_index_matches_the_preferences_dialog() -> None:
    # The chat window can only name the tab by position. If the dialog's tabs
    # are reordered, this fails rather than "Log in..." opening the wrong tab.
    import inspect
    import re

    from livestream_list.gui.dialogs.preferences import dialog

    source = inspect.getsource(dialog.PreferencesDialog.__init__)
    titles = re.findall(r'tabs\.addTab\([^,]+,\s*"([^"]+)"\)', source)

    assert "Accounts" in titles, f"could not read the tab order from the dialog: {titles}"
    assert titles.index("Accounts") == cw.PREFERENCES_ACCOUNTS_TAB


def test_without_a_main_window_preferences_still_open(
    qapp: QApplication,
    make_window: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = make_window()
    monkeypatch.setattr(qapp, "main_window", None, raising=False)
    asked: list[bool] = []
    win.chat_settings_requested.connect(lambda: asked.append(True))

    win._show_accounts_preferences()

    assert asked == [True]


def test_reconnect_button_reaches_the_chat_manager(make_window: Any) -> None:
    win = make_window()
    widget = _real_tab(win, authenticated=True)
    widget.set_reconnecting(30.0)

    widget._reconnect_button.click()

    assert win.chat_manager.reconnects == ["twitch:somechan"]


def test_new_whisper_without_a_login_says_so_and_offers_to_log_in(
    make_window: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_window()
    win.settings.twitch.access_token = ""
    asked: list[bool] = []
    opened: list[bool] = []
    monkeypatch.setattr(win, "_ask_to_log_in_for_whispers", lambda: asked.append(True) or True)
    monkeypatch.setattr(win, "_show_accounts_preferences", lambda: opened.append(True))

    win._show_new_whisper_dialog()  # used to do nothing at all

    assert asked == [True]
    assert opened == [True]


def test_new_whisper_login_prompt_can_be_declined(
    make_window: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    win = make_window()
    win.settings.twitch.access_token = ""
    opened: list[bool] = []
    monkeypatch.setattr(win, "_ask_to_log_in_for_whispers", lambda: False)
    monkeypatch.setattr(win, "_show_accounts_preferences", lambda: opened.append(True))

    win._show_new_whisper_dialog()

    assert opened == []


# --- one word for a whisper ------------------------------------------------------


def test_whisper_tab_is_labelled_whisper(qapp: QApplication, make_window: Any) -> None:
    win = make_window()

    win.open_dm_tab("Bobby", "42")

    assert win._tab_widget._tab_bar._tabs[0]._label.text() == "Whisper: Bobby"


def test_incoming_whisper_still_opens_in_the_background(
    qapp: QApplication,
    make_window: Any,
    fake_tabs: None,
) -> None:
    from datetime import datetime, timezone

    win = make_window()
    win.open_chat(_livestream("one"))
    user = ChatUser(id="42", name="bobby", display_name="Bobby", platform=StreamPlatform.TWITCH)
    whisper = ChatMessage(
        id="w1",
        user=user,
        text="psst",
        timestamp=datetime.now(timezone.utc),
        platform=StreamPlatform.TWITCH,
        is_whisper=True,
    )

    win._on_whisper_received("twitch", whisper)

    assert win._tab_widget.currentIndex() == 0  # the tab being read stays in front
    assert win._tab_widget.count() == 2


# --- which platform is logged in -------------------------------------------------


class _AuthProbe(_FakeChat):
    def __init__(self, channel_key: str, livestream: Any, parent: Any) -> None:
        super().__init__(channel_key, livestream, parent)
        self.authenticated: list[bool] = []

    def set_authenticated(self, state: bool) -> None:
        self.authenticated.append(state)


@pytest.mark.parametrize(
    ("platform", "module", "check"),
    [
        (StreamPlatform.YOUTUBE, "youtube_web_chat", "has_youtube_login"),
        (StreamPlatform.CHATURBATE, "chaturbate_web_chat", "has_chaturbate_login"),
    ],
)
@pytest.mark.parametrize("logged_in", [True, False])
def test_web_chat_login_state_comes_from_the_web_profile(
    make_window: Any,
    monkeypatch: pytest.MonkeyPatch,
    platform: StreamPlatform,
    module: str,
    check: str,
    logged_in: bool,
) -> None:
    import importlib

    web_chat = importlib.import_module(f"livestream_list.gui.chat.{module}")
    monkeypatch.setattr(web_chat, check, lambda: logged_in)
    win = make_window()
    # What the old check read: empty for a login made in the app.
    win.settings.youtube.cookies = "" if logged_in else "SID=stale"
    win.settings.chaturbate.login_name = "" if logged_in else "stale"
    probe = _AuthProbe(f"{platform.value}:chan", _livestream("chan", platform), win._tab_widget)
    win._widgets[probe.channel_key] = probe

    win._on_auth_state_changed(True)

    assert probe.authenticated == [logged_in]
    del win._widgets[probe.channel_key]


# --- window position (Windows, X11, non-KDE desktops) ----------------------------


def test_saved_position_is_restored_without_a_placement_object(make_window: Any) -> None:
    win = make_window(_settings(100, 120))

    assert win.pos() == QPoint(100, 120)


def test_saved_position_is_restored_when_kwin_is_unavailable(make_window: Any) -> None:
    # The app always passes a placement object; off KDE it is just not available.
    placement = _Placement(available=False)

    win = make_window(_settings(100, 120), placement)

    assert win.pos() == QPoint(100, 120)
    assert len(placement.registered) == 1  # still told, in the one way it is told


def test_window_is_not_moved_by_qt_when_kwin_does_the_placing(make_window: Any) -> None:
    win = make_window(_settings(100, 120), _Placement(available=True))

    assert win.pos() == QPoint(0, 0)


def test_position_that_is_no_longer_on_any_screen_is_not_restored(make_window: Any) -> None:
    win = make_window(_settings(50_000, 50_000), _Placement(available=False))

    assert win.pos() == QPoint(0, 0)


def test_position_and_size_from_qt_are_saved_when_kwin_reports_none(
    qapp: QApplication,
    make_window: Any,
) -> None:
    settings = _settings(100, 120)
    win = make_window(settings, _Placement(available=False))
    win.show()
    win.resize(500, 640)
    win.move(210, 230)
    _settle(qapp)

    win.save_window_state()

    saved = settings.chat.builtin.window
    assert (saved.x, saved.y) == (210, 230)
    assert (saved.width, saved.height) == (500, 640)


def test_maximized_window_does_not_overwrite_the_normal_geometry(make_window: Any) -> None:
    settings = _settings(100, 120)
    win = make_window(settings, _Placement(available=False))
    win.show()
    win.setWindowState(Qt.WindowState.WindowMaximized)

    win.save_window_state()

    saved = settings.chat.builtin.window
    assert (saved.x, saved.y) == (100, 120)
    assert (saved.width, saved.height) == (420, 560)


def test_minimized_window_keeps_its_saved_position(make_window: Any) -> None:
    settings = _settings(100, 120)
    win = make_window(settings, _Placement(available=False))
    win.show()
    win.setWindowState(Qt.WindowState.WindowMinimized)
    win.move(-32000, -32000)  # where Windows parks a minimized window

    win.save_window_state()

    saved = settings.chat.builtin.window
    assert (saved.x, saved.y) == (100, 120)


def test_window_that_was_never_shown_does_not_save_a_position(make_window: Any) -> None:
    # The app saves the chat window's state at quit whether or not it was ever
    # opened. Its pos() is then (0, 0), which would be restored as the corner.
    settings = _settings()
    win = make_window(settings, _Placement(available=False))

    win.save_window_state()

    saved = settings.chat.builtin.window
    assert (saved.x, saved.y) == (None, None)


def test_kwin_position_still_wins_when_available(make_window: Any) -> None:
    settings = _settings(100, 120)
    win = make_window(settings, _Placement(available=True, position=(5484, 894)))
    win.show()

    win.save_window_state()

    saved = settings.chat.builtin.window
    assert (saved.x, saved.y) == (5484, 894)
