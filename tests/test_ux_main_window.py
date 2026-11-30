"""The main window says what happened, names things once, and offers the next step."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QMenu, QToolButton
from test_ux_main_support import (  # noqa: F401
    FakeProcess,
    FakeTray,
    add_channel,
    install_boxes,
    isolated,
    make_app,
    pump,
    pump_until,
    qapp,
    refresh,
    show,
)

from livestream_list.core.models import StreamPlatform
from livestream_list.gui import main_window as main_window_module
from livestream_list.gui.main_window import (
    KEYBOARD_SHORTCUTS,
    WIKI_URL,
    KeyboardShortcutsDialog,
    MainWindow,
    TrashDialog,
)


@pytest.fixture
def boxes(monkeypatch):
    return install_boxes(monkeypatch)


@pytest.fixture
def preferences(monkeypatch):
    """Record which Preferences tab was asked for instead of opening the dialog."""
    opened: list[int] = []
    monkeypatch.setattr(
        MainWindow,
        "show_preferences_dialog",
        lambda self, initial_tab=0: opened.append(initial_tab),
    )
    return opened


def live(app, index: int = 0):
    return app.monitor.livestreams[index]


# --- playing ----------------------------------------------------------------------

MISSING = (
    'Streamlink was not found: looked for "streamlink" on the PATH. '
    "Install it, or set where it is in Preferences > Playback."
)


def test_missing_player_is_reported_before_anything_is_launched(boxes, preferences):
    app = make_app(live=(0,))
    app.streamlink.preflight_problem = MISSING
    window = show(app)

    window.play_stream(live(app))

    assert app.streamlink.launched == []
    box = boxes.last
    assert box.title == "Can't Start Playback"
    assert "Chan0 could not be played" in box.text
    assert MISSING in box.text
    assert box.buttons == ["Open Playback Preferences", "Close"]
    # The status bar used to stay on "Launching Chan0..." for good
    assert window.status_label.text() == "Could not play Chan0"
    assert preferences == []


def test_playback_problem_offers_the_playback_preferences(boxes, preferences):
    app = make_app(live=(0,))
    app.streamlink.preflight_problem = MISSING
    window = show(app)
    boxes.answers = ["Open Playback Preferences"]

    window.play_stream(live(app))

    assert preferences == [main_window_module.PREFERENCES_TAB_PLAYBACK]


def test_preferences_tab_numbers_match_the_dialog():
    # The numbers are the dialog's tab order; this is what keeps them honest.
    from PySide6.QtWidgets import QTabWidget

    from livestream_list.gui.dialogs.preferences.dialog import PreferencesDialog

    app = make_app(channels=0)
    app.main_window = None
    app.notifier = None
    app.notification_bridge = None
    dialog = PreferencesDialog(None, app)
    tabs = dialog.findChild(QTabWidget)

    assert tabs.tabText(main_window_module.PREFERENCES_TAB_PLAYBACK) == "Playback"
    assert tabs.tabText(main_window_module.PREFERENCES_TAB_CHAT) == "Chat"
    assert tabs.tabText(main_window_module.PREFERENCES_TAB_ACCOUNTS) == "Accounts"


def test_launch_that_starts_nothing_shows_the_launchers_reason(boxes):
    app = make_app(live=(0,))
    app.streamlink.launch_error = 'Could not start "mpv": [Errno 13] Permission denied'
    window = show(app)

    window.play_stream(live(app))
    pump_until(lambda: boxes.shown)

    assert app.streamlink.launched == ["twitch:chan0"]
    assert boxes.last.title == "Can't Start Playback"
    assert "Permission denied" in boxes.last.text
    assert window.status_label.text() == "Could not play Chan0"


def test_failed_launch_is_reported_on_the_gui_thread(boxes, monkeypatch):
    import threading

    app = make_app(live=(0,))
    app.streamlink.launch_error = "nope"
    window = show(app)
    threads: list[bool] = []
    real = MainWindow.report_playback_problem

    def spy(self, name, reason):
        threads.append(threading.current_thread() is threading.main_thread())
        real(self, name, reason)

    monkeypatch.setattr(MainWindow, "report_playback_problem", spy)

    window.play_stream(live(app))
    pump_until(lambda: threads)

    assert threads == [True]


def test_offline_channel_is_not_launched_without_asking(boxes):
    app = make_app(live=())
    window = show(app)

    window.play_stream(live(app))
    pump(50)

    assert app.streamlink.launched == []
    assert window.status_label.text().startswith("Chan0 is offline")
    assert [box.title for box in boxes.shown] == ["Channel Shown as Offline"]
    assert boxes.last.buttons == ["Play Anyway", "Cancel"]
    assert "was offline when the list was last refreshed" in boxes.last.text


def test_offline_channel_can_be_played_anyway(boxes):
    # The list can be behind or wrong (a status lookup that is failing);
    # that must not take playback away.
    app = make_app(live=())
    app.streamlink.process = FakeProcess()
    window = show(app)
    boxes.answers = ["Play Anyway"]

    window.play_stream(live(app))
    pump_until(lambda: app.streamlink.launched)

    assert len(app.streamlink.launched) == 1


def test_channel_whose_check_failed_says_so_before_playing(boxes):
    app = make_app(live=())
    live(app).error_message = "HTTP 400"
    window = show(app)

    window.play_stream(live(app))

    assert "The last check of Chan0 failed" in boxes.last.text
    assert window.status_label.text().startswith("Chan0 could not be checked")
    assert app.streamlink.launched == []


def test_offline_before_the_first_check_does_not_claim_to_know(boxes):
    app = make_app(live=())
    window = show(app)
    window._initial_check_complete = False

    window.play_stream(live(app))

    assert app.streamlink.launched == []
    assert "has not finished checking" in boxes.last.text
    assert "offline" not in window.status_label.text()
    assert "checking" in window.status_label.text().lower()


def test_going_live_does_not_wipe_out_why_auto_play_failed(boxes):
    app = make_app(live=(0,))
    window = show(app)
    window.set_status("Could not play Chan0: Streamlink was not found.")

    window._on_stream_online(live(app))
    assert window.status_label.text() == "Could not play Chan0: Streamlink was not found."

    window.set_status("Ready")
    window._on_stream_online(live(app))
    assert window.status_label.text() == "Chan0 is live!"


def test_successful_launch_ends_on_playing(boxes):
    app = make_app(live=(0,))
    app.streamlink.process = FakeProcess()
    window = show(app)

    window.play_stream(live(app))
    pump_until(lambda: window.status_label.text() == "Playing Chan0")

    assert boxes.shown == []


def test_repeat_click_during_a_launch_does_not_leave_launching_behind(boxes):
    # The launcher drops a second request for a stream it is already
    # starting: it returns nothing and records no error.
    app = make_app(live=(0,))
    window = show(app)

    window.play_stream(live(app))
    pump_until(lambda: not window.status_label.text().startswith("Launching"))

    assert boxes.shown == []
    assert window.status_label.text() == "Ready"


def test_chaturbate_private_show_replaces_the_launching_status(boxes, monkeypatch):
    app = make_app(channels=0)
    add_channel(app, "Room", platform=StreamPlatform.CHATURBATE, live=True)
    monkeypatch.setattr(
        MainWindow, "_check_chaturbate_room_status", staticmethod(lambda _id: "private")
    )
    window = show(app)

    window.play_stream(live(app))
    pump_until(lambda: "show" in window.status_label.text())

    assert window.status_label.text() == "Room is in a Private show"
    assert app.streamlink.launched == []


# --- refresh problems in the status bar ----------------------------------------------


def test_refresh_warning_is_cleared_by_the_next_clean_refresh():
    app = make_app()
    window = show(app)

    app.refresh_complete.emit()
    app.refresh_error.emit("Could not update Twitch: HTTP 503. Showing last known status.")
    assert window.status_label.text().startswith("⚠ Could not update Twitch")

    # A timed refresh that worked: nothing else would take the warning down
    app.refresh_complete.emit()

    assert window.status_label.text() == "Ready"


def test_refresh_warning_stays_while_refreshes_keep_failing():
    app = make_app()
    window = show(app)
    message = "Could not update Kick: timed out. Showing last known status."

    for _ in range(2):
        app.refresh_complete.emit()
        app.refresh_error.emit(message)

    assert window.status_label.text() == f"⚠ {message}"


def test_clean_refresh_does_not_wipe_a_newer_status():
    app = make_app()
    window = show(app)
    app.refresh_error.emit("Could not update Kick: timed out. Showing last known status.")
    window.set_status("Playing Chan0")

    app.refresh_complete.emit()

    assert window.status_label.text() == "Playing Chan0"


def test_manual_refresh_with_a_problem_ends_on_the_problem_not_on_ready():
    app = make_app()
    app.hold_refresh = True
    window = show(app)

    window._on_refresh()
    assert window.status_label.text() == "Refreshing..."
    # What Application does when the refresh ends: finished, callback, error
    app.refresh_complete.emit()
    for callback in app.pending_refresh_callbacks:
        callback()
    app.refresh_error.emit("Could not update Twitch: HTTP 503. Showing last known status.")

    assert window.status_label.text().startswith("⚠ Could not update Twitch")


def test_long_status_does_not_widen_the_window_and_keeps_its_full_text():
    app = make_app()
    window = show(app, width=460)
    minimum = window.minimumSizeHint().width()
    long_text = "⚠ Could not update Twitch: " + "x" * 400 + ". Showing last known status."

    window.set_status(long_text)
    pump(50)

    assert window.minimumSizeHint().width() == minimum
    assert window.width() == 460
    assert window.status_label.text() == long_text
    assert window.status_label.toolTip() != ""
    window.set_status("Ready")
    assert window.status_label.toolTip() == ""


# --- empty list ---------------------------------------------------------------------


def empty_message(window: MainWindow) -> str:
    assert window.stack.currentIndex() == 2
    return window.all_offline_label.text()


def test_empty_list_names_every_filter_that_is_active():
    app = make_app(channels=3, live=(0, 1))
    window = show(app)
    window._hide_offline_action.setChecked(True)
    window.platform_combo.setCurrentIndex(window.platform_combo.findText("Twitch"))
    window._name_filter = "zzzz"

    refresh(window)

    # It used to say "All channels are offline" over a status bar reading "2 live"
    assert empty_message(window) == ('No channels match: name "zzzz", platform Twitch, live only.')
    assert window.clear_filters_btn.isVisible()
    assert window.clear_filters_btn.text() == "Clear Filters"
    assert window.live_count_label.text() == "2 live / 3 total"


def test_platform_filter_message_uses_the_platforms_proper_name():
    app = make_app(channels=2)
    window = show(app)
    window.platform_combo.setCurrentIndex(window.platform_combo.findText("YouTube"))

    refresh(window)

    assert empty_message(window) == "You have no YouTube channels."


def test_only_hide_offline_says_so_and_offers_to_show_them():
    app = make_app(channels=2)
    window = show(app)
    window._hide_offline_action.setChecked(True)

    refresh(window)

    assert "No channels are live right now" in empty_message(window)
    assert "Offline channels are hidden" in empty_message(window)
    assert window.clear_filters_btn.text() == "Show Offline Channels"


def test_hide_offline_before_the_first_check_does_not_say_nobody_is_live():
    app = make_app(channels=2)
    window = show(app)
    window._initial_check_complete = False
    window._hide_offline_action.setChecked(True)

    refresh(window)

    assert empty_message(window) == "Checking which channels are live..."
    assert not window.clear_filters_btn.isVisible()


def test_clear_filters_brings_the_channels_back_and_saves_the_filters():
    app = make_app(channels=3, live=(0,))
    window = show(app)
    window._hide_offline_action.setChecked(True)
    window._favorites_action.setChecked(True)
    window.platform_combo.setCurrentIndex(window.platform_combo.findText("Kick"))
    window.name_filter_edit.setText("zzzz")
    pump(250)
    assert window.stack.currentIndex() == 2

    window.clear_filters_btn.click()
    pump(250)

    assert window.stack.currentIndex() == 3
    assert window._stream_model.rowCount() == 3
    assert window.name_filter_edit.text() == ""
    assert window.platform_combo.currentText() == "All"
    assert not window._hide_offline_action.isChecked()
    assert app.settings.hide_offline is False
    assert app.settings.favorites_only is False


def test_name_filter_is_quoted_literally():
    app = make_app(channels=1)
    window = show(app)
    window._name_filter = "<b>x</b>"

    refresh(window)

    assert window.all_offline_label.textFormat() == Qt.TextFormat.PlainText
    assert "<b>x</b>" in empty_message(window)


# --- first run ------------------------------------------------------------------------


def test_first_run_offers_adding_and_importing_as_buttons(monkeypatch, preferences):
    app = make_app(channels=0)
    added: list[bool] = []
    # Before the window exists: its buttons bind the method when they are made
    monkeypatch.setattr(MainWindow, "show_add_channel_dialog", lambda self: added.append(True))
    window = show(app)

    assert window.stack.currentIndex() == 1
    assert window.empty_add_btn.isVisible()
    assert window.empty_import_btn.isVisible()
    for platform in StreamPlatform:
        assert platform.label in window.empty_hint_label.text()

    window.empty_add_btn.click()
    window.empty_import_btn.click()

    assert added == [True]
    # Follows are imported from the Accounts tab
    assert preferences == [main_window_module.PREFERENCES_TAB_ACCOUNTS]


# --- menus, toolbar, names --------------------------------------------------------------


def menu_named(window: MainWindow, title: str) -> QMenu:
    for menu in window.menuBar().findChildren(QMenu):
        if menu.title().replace("&", "") == title:
            return menu
    raise AssertionError(f"no {title} menu")


def item_texts(menu: QMenu) -> list[str]:
    return [a.text().replace("&", "") for a in menu.actions() if not a.isSeparator()]


def test_one_name_for_each_thing_across_the_menus():
    window = show(make_app())

    assert item_texts(menu_named(window, "File")) == [
        "Add Channel...",
        "Export...",
        "Import...",
        "Quit",
    ]
    assert item_texts(menu_named(window, "Edit")) == ["Selection Mode", "Preferences..."]
    assert item_texts(menu_named(window, "Chat")) == ["New Whisper...", "Chat Preferences..."]
    view = item_texts(menu_named(window, "View"))
    assert view[0] == "Refresh"
    assert "Auto-play Only" in view
    assert "Theme" in view
    assert "Trash Bin..." in view
    assert item_texts(menu_named(window, "Help")) == [
        "Keyboard Shortcuts...",
        "Open Wiki",
        "About...",
    ]


def shortcuts_of(window: MainWindow) -> set[str]:
    """Every key sequence the main window binds, as portable text."""
    found: set[str] = set()
    for menu in window.menuBar().findChildren(QMenu):
        for action in menu.actions():
            found.update(seq.toString() for seq in action.shortcuts())
    found.update(shortcut.key().toString() for shortcut in window.findChildren(QShortcut))
    return found


def test_no_existing_shortcut_changed():
    window = show(make_app())

    assert shortcuts_of(window) == {
        "Ctrl+N",
        "Ctrl+Q",
        "Ctrl+W",
        "Ctrl+,",
        "Ctrl+R",
        "F5",
        "Ctrl+=",
        "Ctrl+-",
        "Esc",
        "Del",
        "Ctrl+A",
    }


def test_refresh_shows_f5_in_the_menu_and_both_keys_work():
    app = make_app()
    window = show(app)
    refresh_action = next(
        a for a in menu_named(window, "View").actions() if a.text().replace("&", "") == "Refresh"
    )

    assert refresh_action.shortcut() == QKeySequence("F5")
    window.activateWindow()
    window.stream_list.setFocus()
    pump(20)
    QTest.keyClick(window, Qt.Key.Key_F5)
    QTest.keyClick(window, Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)
    pump(20)

    assert app.refreshes == 2


def test_keyboard_shortcuts_dialog_lists_every_shortcut_the_window_binds():
    window = show(make_app())
    listed = " ".join(keys for _section, rows in KEYBOARD_SHORTCUTS for keys, _what in rows)
    spelled = {"Esc": "Escape", "Del": "Delete"}

    for shortcut in shortcuts_of(window):
        assert spelled.get(shortcut, shortcut) in listed, shortcut

    dialog = KeyboardShortcutsDialog(window)
    shown_text = " ".join(label.text() for label in dialog.findChildren(QLabel))
    for _section, rows in KEYBOARD_SHORTCUTS:
        for keys, what in rows:
            assert keys in shown_text
            assert what in shown_text


def test_open_wiki_goes_through_the_safe_url_opener(monkeypatch):
    window = show(make_app())
    opened: list[str] = []
    monkeypatch.setattr(main_window_module, "open_url", lambda url: opened.append(url) or True)

    window._open_wiki()

    assert opened == [WIKI_URL]
    assert WIKI_URL == "https://github.com/mkeguy106/livestream.list.qt/wiki"


def test_every_toolbar_button_has_an_accessible_name_and_a_tooltip_that_explains_it():
    window = show(make_app())

    for button in window.findChildren(QToolButton):
        if button.objectName().startswith("qt_"):
            continue  # Qt's own (toolbar overflow)
        assert button.accessibleName(), button.text()
        # More than the name again: the buttons are single glyphs
        assert len(button.toolTip()) > len(button.accessibleName()), button.text()


def test_auto_play_button_tooltip_follows_its_state():
    window = show(make_app())

    assert window.auto_play_btn.isChecked()
    assert window.auto_play_btn.toolTip().startswith("Auto-play is on")
    window.auto_play_btn.click()

    assert window.auto_play_btn.toolTip().startswith("Auto-play is paused")
    assert window.app.settings.streamlink.auto_play_enabled is False


def test_density_button_names_the_current_and_the_next_setting():
    window = show(make_app())

    assert window.style_btn.toolTip() == "Row density: Default (click for Compact 1)"
    window.style_btn.click()

    assert window.style_btn.toolTip() == "Row density: Compact 1 (click for Compact 2)"


def test_selection_mode_menu_item_and_toolbar_button_stay_in_step():
    window = show(make_app())

    window._select_action.trigger()
    assert window.select_btn.isChecked()
    assert window.selection_bar.isVisible()

    window.select_btn.click()
    assert not window._select_action.isChecked()
    assert not window.selection_bar.isVisible()


# --- context menu and moving to the trash ----------------------------------------------


def context_menu(window: MainWindow, livestream) -> QMenu:
    return window._build_stream_context_menu(livestream)


def test_context_menu_wording():
    app = make_app(live=(0,))
    window = show(app)

    assert item_texts(context_menu(window, live(app))) == [
        "Play",
        "Open Chat",
        "Open in Browser",
        "Add to Favorites",
        "Enable Auto-play",
        "Move to Trash...",
    ]

    channel = live(app).channel
    channel.favorite = True
    channel.auto_launch = True
    app.streamlink.playing.add(live(app).stream_key)
    refresh(window)

    assert item_texts(context_menu(window, live(app))) == [
        "Stop Playback",
        "Open Chat",
        "Open in Browser",
        "Remove from Favorites",
        "Disable Auto-play",
        "Move to Trash...",
    ]


def test_context_menu_still_offers_to_play_a_channel_shown_as_offline():
    # It asks first (see the playing tests); the list may simply be behind.
    app = make_app(live=())
    window = show(app)

    menu = context_menu(window, live(app))

    play = next(a for a in menu.actions() if a.text() == "Play")
    assert play.isEnabled()


def test_context_menu_moves_one_channel_to_the_trash(boxes):
    app = make_app(channels=2)
    window = show(app)
    boxes.answers = ["Move to Trash"]
    menu = context_menu(window, live(app))

    next(a for a in menu.actions() if a.text() == "Move to Trash...").trigger()

    question = boxes.last
    assert question.title == "Move to Trash"
    assert "Move Chan0 to the trash?" in question.text
    # Says where it went, so it can be found again
    assert "View > Trash Bin" in question.text
    assert question.buttons == ["Move to Trash", "Cancel"]
    assert [c.unique_key for c in app.monitor.channels] == ["twitch:chan1"]
    assert [entry["channel_id"] for entry in app.monitor.get_trash()] == ["chan0"]
    assert "View > Trash Bin" in window.status_label.text()


def test_delete_key_trashes_the_highlighted_channel_outside_selection_mode(boxes):
    app = make_app(channels=3)
    window = show(app)
    boxes.answers = ["Move to Trash"]
    row = window._stream_model.row_for_stream_key("twitch:chan1")
    window.stream_list.setCurrentIndex(window._stream_model.index(row))

    window._on_delete_key()

    assert "Move Chan1 to the trash?" in boxes.last.text
    assert {c.unique_key for c in app.monitor.channels} == {"twitch:chan0", "twitch:chan2"}


def test_delete_key_does_nothing_without_a_highlighted_row(boxes):
    app = make_app(channels=3)
    window = show(app)

    window._on_delete_key()

    assert boxes.shown == []
    assert len(app.monitor.channels) == 3


def test_delete_key_in_the_name_filter_is_left_to_the_text_field(boxes):
    app = make_app(channels=3)
    window = show(app)
    window.stream_list.setCurrentIndex(window._stream_model.index(0))
    window.activateWindow()
    window.name_filter_edit.setFocus()
    pump(20)
    if not window.name_filter_edit.hasFocus():
        pytest.skip("the offscreen platform did not give the field focus")

    window._on_delete_key()

    assert boxes.shown == []
    assert len(app.monitor.channels) == 3


def test_cancelling_the_trash_question_keeps_the_channel(boxes):
    app = make_app(channels=2)
    window = show(app)
    boxes.answers = ["Cancel"]

    assert window._move_to_trash(["twitch:chan0"]) is False

    assert len(app.monitor.channels) == 2
    assert app.monitor.get_trash() == []


def test_selection_bar_button_is_named_for_what_it_does(boxes):
    app = make_app(channels=3)
    window = show(app)
    window._toggle_selection_mode()

    assert window.delete_selected_btn.text() == "Move to Trash"
    assert not window.delete_selected_btn.isEnabled()

    window._stream_model.select_range(0, 1)
    assert window.delete_selected_btn.isEnabled()
    boxes.answers = ["Move to Trash"]
    window.delete_selected_btn.click()

    assert "Move 2 channels to the trash?" in boxes.last.text
    assert "restore them" in boxes.last.text
    assert len(app.monitor.channels) == 1
    assert not window._stream_model.is_selection_mode()


def test_cancelling_keeps_selection_mode_and_the_ticks(boxes):
    app = make_app(channels=3)
    window = show(app)
    window._toggle_selection_mode()
    window._stream_model.select_range(0, 1)
    boxes.answers = ["Cancel"]

    window._delete_selected()

    assert window._stream_model.is_selection_mode()
    assert window._stream_model.get_selection_count() == 2
    assert len(app.monitor.channels) == 3


# --- trash dialog -----------------------------------------------------------------------


def test_empty_trash_says_so_in_place_of_the_list_and_disables_its_buttons():
    app = make_app(channels=1)
    window = show(app)

    dialog = TrashDialog(window, app.monitor)
    dialog.show()
    pump(20)

    assert dialog.empty_label.isVisible()
    assert not dialog.list_widget.isVisible()
    assert "The trash is empty" in dialog.empty_label.text()
    assert not dialog.restore_btn.isEnabled()
    assert not dialog.delete_btn.isEnabled()
    assert not dialog.empty_btn.isEnabled()


def trash_with(app, *keys: str):
    app.monitor.trash_channels(list(keys))


def test_trash_buttons_need_something_to_act_on():
    app = make_app(channels=3)
    window = show(app)
    trash_with(app, "twitch:chan0", "twitch:chan1")

    dialog = TrashDialog(window, app.monitor)
    dialog.show()
    pump(20)

    assert dialog.list_widget.isVisible()
    assert dialog.empty_btn.isEnabled()
    assert not dialog.restore_btn.isEnabled()
    assert not dialog.delete_btn.isEnabled()

    dialog.list_widget.item(0).setSelected(True)

    assert dialog.restore_btn.isEnabled()
    assert dialog.delete_btn.isEnabled()
    assert "(Twitch)" in dialog.list_widget.item(0).text()


def test_permanent_delete_asks_with_named_buttons_and_cancel_as_default(boxes):
    app = make_app(channels=2)
    window = show(app)
    trash_with(app, "twitch:chan0", "twitch:chan1")
    dialog = TrashDialog(window, app.monitor)
    dialog.list_widget.item(0).setSelected(True)

    dialog.delete_btn.click()  # dismissed: nothing happens

    question = boxes.last
    assert question.buttons == ["Delete Permanently", "Cancel"]
    assert question.default == "Cancel"
    assert "cannot be undone" in question.text
    assert len(app.monitor.get_trash()) == 2

    boxes.answers = ["Delete Permanently"]
    dialog.delete_btn.click()

    assert len(app.monitor.get_trash()) == 1


def test_empty_trash_asks_with_named_buttons(boxes):
    app = make_app(channels=2)
    window = show(app)
    trash_with(app, "twitch:chan0", "twitch:chan1")
    dialog = TrashDialog(window, app.monitor)
    boxes.answers = ["Empty Trash"]

    dialog.empty_btn.click()

    assert boxes.last.buttons == ["Empty Trash", "Cancel"]
    assert "all 2 channels" in boxes.last.text
    assert app.monitor.get_trash() == []
    assert dialog.empty_label.isVisibleTo(dialog)
    assert not dialog.empty_btn.isEnabled()


def test_restoring_counts_what_was_restored():
    app = make_app(channels=2)
    window = show(app)
    trash_with(app, "twitch:chan0", "twitch:chan1")
    dialog = TrashDialog(window, app.monitor)
    dialog.list_widget.item(0).setSelected(True)

    dialog.restore_btn.click()

    assert dialog.restored_count == 1
    assert len(app.monitor.channels) == 1
    assert len(app.monitor.get_trash()) == 1


# --- closing ----------------------------------------------------------------------------


def closing_app():
    app = make_app()
    app.tray_icon = FakeTray()
    return app


def test_close_question_explains_what_keeping_it_running_means(boxes):
    app = closing_app()
    window = show(app)
    boxes.answers = ["Keep Running"]

    window.close()

    question = boxes.last
    assert question.text.startswith("Keep Livestream List running after you close its window?")
    assert "minimizes" in question.text
    assert "File > Quit (Ctrl+Q)" in question.text
    assert "tray icon" in question.text
    # (the order on screen is the desktop's, not ours)
    assert sorted(question.buttons) == ["Cancel", "Keep Running", "Quit"]
    assert app.settings.close_to_tray is True
    assert app.settings.close_to_tray_asked is True
    assert app.exit_codes == []
    assert window.isMinimized()


def test_close_question_quit_quits(boxes):
    app = closing_app()
    window = show(app)
    boxes.answers = ["Quit"]

    window.close()

    assert app.settings.close_to_tray is False
    assert app.settings.close_to_tray_asked is True
    assert app.exit_codes == [0]


def test_dismissing_the_close_question_neither_quits_nor_remembers_anything(boxes):
    # Escape used to count as "Quit", and with the box ticked it was remembered.
    app = closing_app()
    window = show(app)

    window.close()  # no answer: dismissed

    assert app.exit_codes == []
    assert window.isVisible() and not window.isMinimized()
    assert app.settings.close_to_tray_asked is False
    assert app.settings_saves == 0


def test_asking_to_quit_is_not_answered_with_a_question(boxes):
    app = closing_app()
    window = show(app)

    window._quit_app()

    assert boxes.shown == []
    assert app.exit_codes == [0]
    assert app.settings.close_to_tray_asked is False
