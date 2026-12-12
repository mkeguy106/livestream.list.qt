"""Preferences: dependent controls, plain labels, login feedback and theme colours.

The real PreferencesDialog is built offscreen against a stand-in application.
Web profiles, the keyring, browsers and the network are all kept out of it.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import webbrowser
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QLineEdit, QPushButton

from livestream_list.core import urls
from livestream_list.core.settings import Settings, ThemeMode
from livestream_list.gui.chat import chaturbate_web_chat, youtube_web_chat
from livestream_list.gui.dialogs.preferences import accounts_tab, playback_tab
from livestream_list.gui.dialogs.preferences.chat_tab import ChatTab
from livestream_list.gui.dialogs.preferences.dialog import PreferencesDialog
from livestream_list.gui.dialogs.preferences.playback_tab import (
    recording_problem,
    recording_scope_note,
)
from livestream_list.gui.dialogs.themed import set_tone, tone_color
from livestream_list.gui.theme import ThemeManager, get_app_stylesheet


def _delete_closed_widgets() -> None:
    """Really delete what deleteLater() queued: outside exec() nothing else does."""
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        app.shutdown()
        app = None
    return app or QApplication([])


class FakeChatWindow:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args: self.calls.append(name)


class FakeApp:
    """The parts of Application that Preferences touches."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.monitor = None
        self.chat_manager = None
        self._chat_window: Any = None
        self.main_window = None
        self.tray_icon: Any = None
        self.notifier = None
        self.notification_bridge = None
        self.calls: list[str] = []

    def save_settings(self) -> None:
        self.calls.append("save_settings")

    def update_refresh_interval(self, _value: int) -> None:
        pass

    def refresh_twitch_browser_token(self) -> None:
        self.calls.append("refresh_twitch_browser_token")

    def setStyleSheet(self, sheet: str) -> None:  # noqa: N802
        QApplication.instance().setStyleSheet(sheet)

    def styleSheet(self) -> str:  # noqa: N802
        return QApplication.instance().styleSheet()


@pytest.fixture
def app(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    # No browser, no web profile, no network, whatever a handler does.
    monkeypatch.setattr(webbrowser, "open", lambda *_a, **_k: False)
    monkeypatch.setattr(urls, "_open", lambda *_a, **_k: False)
    for module in (youtube_web_chat, chaturbate_web_chat):
        monkeypatch.setattr(module, "_ensure_webengine", lambda: False)
    monkeypatch.setattr(youtube_web_chat, "has_youtube_login", lambda: False)
    monkeypatch.setattr(chaturbate_web_chat, "has_chaturbate_login", lambda: False)

    settings = Settings()
    settings.theme_mode = ThemeMode.DARK
    ThemeManager.set_settings(settings)
    ThemeManager.invalidate_cache()
    qapp.setStyleSheet(get_app_stylesheet())
    yield FakeApp(settings)
    for widget in QApplication.topLevelWidgets():
        widget.hide()
        widget.deleteLater()
    _delete_closed_widgets()
    qapp.setStyleSheet("")
    ThemeManager._settings = None
    ThemeManager._custom_theme_colors = None
    ThemeManager.invalidate_cache()


@pytest.fixture
def prefs(app: FakeApp) -> PreferencesDialog:
    dialog = PreferencesDialog(None, app)  # type: ignore[arg-type]
    dialog.show()
    QApplication.processEvents()
    return dialog


def _label_texts(widget: Any) -> str:
    return " | ".join(label.text() for label in widget.findChildren(QLabel))


def _switch_theme(app: FakeApp, mode: ThemeMode) -> None:
    """What a theme switch does: new colours, then a new application style sheet."""
    app.settings.theme_mode = mode
    ThemeManager.set_settings(app.settings)
    ThemeManager.invalidate_cache()
    QApplication.instance().setStyleSheet(get_app_stylesheet())
    QApplication.processEvents()


# --- Theme colours (finding 19) -------------------------------------------------


def test_a_tone_is_the_themes_colour_and_follows_a_theme_change(app: FakeApp) -> None:
    label = QLabel("Status: Logged in")
    set_tone(label, "success")
    dark = tone_color("success")
    assert dark in label.styleSheet()
    assert "green" not in label.styleSheet()

    _switch_theme(app, ThemeMode.LIGHT)

    light = tone_color("success")
    assert light != dark
    assert light in label.styleSheet() and dark not in label.styleSheet()


def test_changing_a_tone_replaces_it_and_none_removes_it(app: FakeApp) -> None:
    label = QLabel("x")
    set_tone(label, "success")
    set_tone(label, "error", "font-style: italic;")
    assert tone_color("error") in label.styleSheet()
    assert "italic" in label.styleSheet()

    _switch_theme(app, ThemeMode.LIGHT)
    # Only the latest tone is kept up to date.
    assert tone_color("error") in label.styleSheet()
    assert tone_color("success") not in label.styleSheet()

    set_tone(label, None)
    assert label.styleSheet() == ""


def test_account_status_lines_follow_the_theme_while_preferences_is_open(
    prefs: PreferencesDialog, app: FakeApp
) -> None:
    tab = prefs.accounts_tab
    dark = tab.twitch_status.styleSheet()
    assert "gray" not in dark and "green" not in dark

    _switch_theme(app, ThemeMode.LIGHT)

    for label in (tab.twitch_status, tab.yt_status, tab.kick_status, tab.cb_status):
        assert label.styleSheet() == f"color: {tone_color('hint')};"
    assert tab.twitch_status.styleSheet() != dark


def test_no_named_colours_are_left_on_the_accounts_tab(prefs: PreferencesDialog) -> None:
    tab = prefs.accounts_tab
    for widget in [*tab.findChildren(QLabel), *tab.findChildren(QPushButton)]:
        sheet = widget.styleSheet()
        for named in ("green", "gray", "orange", "red"):
            assert named not in sheet, f"{widget.text()!r} is styled {sheet!r}"


# --- Accounts (findings 7, 8, 15) ------------------------------------------------


def test_accounts_tab_explains_itself_and_uses_one_word_for_logging_in(
    prefs: PreferencesDialog,
) -> None:
    tab = prefs.accounts_tab
    text = _label_texts(tab)

    assert text.startswith("Accounts are optional.")
    assert "Kick has no follow import. Add Kick channels with the + button." in text
    assert "via the main window" not in text
    buttons = {button.text() for button in tab.findChildren(QPushButton)}
    assert "Log in" in buttons and "Log out" in buttons
    assert not buttons & {"Login", "Logout", "Sign in", "Login to Kick"}


def test_missing_webengine_and_the_youtube_handle_are_explained(
    prefs: PreferencesDialog,
) -> None:
    text = _label_texts(prefs.accounts_tab)

    assert "YouTube login needs the Qt WebEngine component" in text
    assert "QWebEngine not installed" not in text
    assert "Not detected yet (filled in the first time you open a YouTube chat)" in text


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ((False, "timed_out", ""), "Kick login was not completed (timed out after 2 minutes)."),
        ((False, "denied", "access_denied"), "denied or rejected in the browser. (access_denied)"),
        ((False, "rejected", ""), "Kick did not accept the authorization."),
    ],
)
def test_a_failed_kick_login_leaves_a_message(
    prefs: PreferencesDialog, result: tuple[bool, str, str], expected: str
) -> None:
    tab = prefs.accounts_tab

    tab._on_kick_login_done(result)

    assert not tab.kick_message.isHidden()
    assert expected in tab.kick_message.text()
    assert tab.kick_status.text() == "Status: Not logged in"
    assert tab.kick_login_btn.isEnabled()


def test_a_kick_login_error_is_a_sentence_then_the_reason(prefs: PreferencesDialog) -> None:
    tab = prefs.accounts_tab

    tab._on_kick_login_error("[Errno 98] Address already in use")

    assert tab.kick_message.text().startswith("Kick login could not be completed.")
    assert tab.kick_message.text().endswith("([Errno 98] Address already in use)")
    assert not tab.kick_status.text().startswith("Error:")


def test_a_successful_kick_login_shows_no_failure(prefs: PreferencesDialog, app: FakeApp) -> None:
    tab = prefs.accounts_tab
    tab._on_kick_login_done((False, "timed_out", ""))
    app.settings.kick.access_token = "k" * 30
    app.settings.kick.login_name = "somebody"

    tab._show_message(tab.kick_message, "")  # what starting a new attempt does
    tab._on_kick_login_done((True, "", ""))

    assert tab.kick_message.isHidden()
    assert tab.kick_status.text() == "Status: Logged in as somebody"
    assert tone_color("success") in tab.kick_status.styleSheet()


def test_closing_the_youtube_or_chaturbate_login_window_says_so(
    prefs: PreferencesDialog,
) -> None:
    tab = prefs.accounts_tab

    tab._on_yt_login_finished(False)
    tab._on_cb_login_finished(False)

    assert "YouTube login was not completed (the login window was closed)" in tab.yt_message.text()
    assert "Chaturbate login was not completed" in tab.cb_message.text()
    assert not tab.yt_message.isHidden() and not tab.cb_message.isHidden()


def test_chaturbate_status_reads_well_without_a_name(
    prefs: PreferencesDialog, app: FakeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(chaturbate_web_chat, "has_chaturbate_login", lambda: True)
    app.settings.chaturbate.login_name = ""

    prefs.accounts_tab._update_cb_status()

    assert prefs.accounts_tab.cb_status.text() == "Status: Logged in"


def test_twitch_login_leaves_the_browser_cookie_lookup_to_the_application(
    prefs: PreferencesDialog, app: FakeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It used to read every browser's cookie store on the GUI thread, right here."""
    from livestream_list.gui import youtube_login

    def forbidden() -> str:
        raise AssertionError("the cookie stores were read on the GUI thread")

    monkeypatch.setattr(youtube_login, "extract_twitch_auth_token", forbidden)

    class FakeLoginDialog:
        _added_count = 0

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            app.settings.twitch.access_token = "t" * 30

        def exec(self) -> int:
            return 0

    monkeypatch.setattr(accounts_tab, "ImportFollowsDialog", FakeLoginDialog)

    prefs.accounts_tab._on_twitch_login()

    assert "refresh_twitch_browser_token" in app.calls
    assert prefs.accounts_tab.twitch_status.text() == "Status: Logged in"


# --- General (findings 11, 18) -----------------------------------------------------


def _set_notifications(tab: Any, *, live: bool, raids: bool, mentions: bool) -> None:
    tab.notif_enabled_cb.setChecked(live)
    tab.notif_raid_cb.setChecked(raids)
    tab.notif_mention_cb.setChecked(mentions)


def test_with_every_kind_of_notification_off_the_delivery_settings_are_disabled(
    prefs: PreferencesDialog,
) -> None:
    tab = prefs.general_tab
    _set_notifications(tab, live=False, raids=False, mentions=False)

    for child in (
        tab.notif_platform_row,
        tab.notif_sound_cb,
        tab.notif_sound_row,
        tab.notif_backend_combo,
        tab.notif_urgency_combo,
        tab.notif_timeout_spin,
        tab.notif_quiet_cb,
        tab.notif_quiet_row,
        tab.notif_mention_sound_row,
    ):
        assert not child.isEnabled(), child
    # The test buttons send a notification whatever the switches say.
    assert tab.test_live_btn.isEnabled() and tab.test_mention_btn.isEnabled()


def test_enable_notifications_switches_its_own_children(prefs: PreferencesDialog) -> None:
    tab = prefs.general_tab
    _set_notifications(tab, live=True, raids=False, mentions=False)

    assert tab.notif_platform_row.isEnabled()
    assert tab.notif_sound_cb.isEnabled()
    assert tab.notif_urgency_combo.isEnabled() and tab.notif_timeout_spin.isEnabled()
    assert tab.notif_quiet_cb.isEnabled()


def test_raid_notifications_alone_keep_delivery_settings_but_not_the_platform_filter(
    prefs: PreferencesDialog,
) -> None:
    """Raid notifications do not depend on "Enable notifications" and use the same delivery."""
    tab = prefs.general_tab
    _set_notifications(tab, live=False, raids=True, mentions=False)

    assert not tab.notif_platform_row.isEnabled()  # only filters "now live"
    assert tab.notif_sound_cb.isEnabled()  # raids play this sound too
    assert tab.notif_urgency_combo.isEnabled()
    assert tab.notif_quiet_cb.isEnabled()


def test_quiet_hour_times_follow_the_quiet_hours_switch(prefs: PreferencesDialog) -> None:
    tab = prefs.general_tab
    _set_notifications(tab, live=True, raids=False, mentions=False)

    tab.notif_quiet_cb.setChecked(False)
    assert not tab.notif_quiet_row.isEnabled()
    assert not tab.notif_quiet_start.isEnabled()

    tab.notif_quiet_cb.setChecked(True)
    assert tab.notif_quiet_row.isEnabled()
    assert tab.notif_quiet_start.isEnabled() and tab.notif_quiet_end.isEnabled()


def test_custom_sounds_follow_their_sound_switches(prefs: PreferencesDialog) -> None:
    tab = prefs.general_tab
    _set_notifications(tab, live=True, raids=False, mentions=True)

    tab.notif_sound_cb.setChecked(False)
    assert not tab.notif_sound_path.isEnabled()
    tab.notif_sound_cb.setChecked(True)
    assert tab.notif_sound_path.isEnabled()

    assert tab.notif_mention_sound_path.isEnabled()
    tab.notif_mention_cb.setChecked(False)
    assert not tab.notif_mention_sound_path.isEnabled()


def test_run_in_background_is_disabled_and_explained_without_a_tray(
    prefs: PreferencesDialog,
) -> None:
    tab = prefs.general_tab

    assert not tab.background_cb.isEnabled()
    assert not tab.background_note.isHidden()
    assert "No system tray available" in tab.background_note.text()


def test_run_in_background_is_available_with_a_tray(app: FakeApp) -> None:
    app.tray_icon = object()
    dialog = PreferencesDialog(None, app)  # type: ignore[arg-type]

    assert dialog.general_tab.background_cb.isEnabled()
    assert dialog.general_tab.background_note.isHidden()


def test_general_labels_are_plain_words(prefs: PreferencesDialog) -> None:
    tab = prefs.general_tab
    form_labels = _label_texts(tab)

    assert "Row density:" in form_labels and "UI Style:" not in form_labels
    assert "Send notifications via:" in form_labels and "Backend:" not in form_labels
    assert "Emote disk cache limit:" in form_labels
    assert tab.platform_colors_cb.text() == "Color channel names by platform"
    assert tab.notif_raid_cb.text() == "Notify about raids in channels whose chat is open"
    assert tab.test_live_btn.text() == "Send test notification"
    assert tab.show_favorite_cb.text() == "Show favorite and auto-play buttons"
    assert tab.notif_urgency_combo.toolTip() and tab.notif_timeout_spin.toolTip()
    assert "Leave on Auto" in tab.notif_backend_combo.toolTip()
    # Same names as the main window's row density button.
    assert [tab.style_combo.itemText(i) for i in range(tab.style_combo.count())] == [
        "Default",
        "Compact 1",
        "Compact 2",
        "Compact 3",
    ]


# --- Playback (findings 11, 18) ------------------------------------------------------


def test_playback_children_follow_their_parents(prefs: PreferencesDialog) -> None:
    tab = prefs.playback_tab

    tab.show_console_cb.setChecked(False)
    assert not tab.auto_close_console_cb.isEnabled()
    tab.show_console_cb.setChecked(True)
    assert tab.auto_close_console_cb.isEnabled()

    tab.preview_hover_cb.setChecked(False)
    assert not tab.preview_audio_cb.isEnabled()
    tab.preview_hover_cb.setChecked(True)
    assert tab.preview_audio_cb.isEnabled()

    tab.record_streams_cb.setChecked(False)
    assert not tab.record_dir_edit.isEnabled()
    tab.record_streams_cb.setChecked(True)
    assert tab.record_dir_edit.isEnabled()


def test_recording_without_a_usable_folder_says_nothing_will_be_recorded(
    prefs: PreferencesDialog, tmp_path: Any
) -> None:
    tab = prefs.playback_tab
    tab.record_dir_edit.setText("")
    tab.record_streams_cb.setChecked(True)

    assert not tab.record_problem_label.isHidden()
    assert tab.record_problem_label.text() == "Choose a folder to enable recording."

    tab.record_dir_edit.setText(str(tmp_path / "missing"))
    assert "does not exist" in tab.record_problem_label.text()

    tab.record_dir_edit.setText(str(tmp_path))
    assert tab.record_problem_label.isHidden()

    tab.record_streams_cb.setChecked(False)
    tab.record_dir_edit.setText("")
    assert tab.record_problem_label.isHidden()  # not a problem while recording is off


def test_recording_problem_is_decided_the_way_the_launcher_decides(tmp_path: Any) -> None:
    assert recording_problem(False, "") == ""
    assert recording_problem(True, "  ") == "Choose a folder to enable recording."
    assert "does not exist" in recording_problem(True, str(tmp_path / "nope"))
    assert recording_problem(True, str(tmp_path)) == ""


def test_recording_note_names_the_platforms_it_skips(prefs: PreferencesDialog) -> None:
    tab = prefs.playback_tab

    # The defaults launch YouTube with yt-dlp; Chaturbate always goes through the relay.
    assert tab.record_scope_label.text() == (
        "Only applies to platforms launched with Streamlink. YouTube is set to yt-dlp "
        "below and will not be recorded. Chaturbate streams are never recorded."
    )

    tab.youtube_launch_combo.setCurrentIndex(tab.youtube_launch_combo.findData("streamlink"))
    assert tab.record_scope_label.text() == (
        "Only applies to platforms launched with Streamlink. Chaturbate streams are never recorded."
    )


def test_chaturbate_has_no_launch_method_to_choose(prefs: PreferencesDialog) -> None:
    """Streamlink and yt-dlp both fail on Chaturbate; offering them would be a trap."""
    tab = prefs.playback_tab

    assert not hasattr(tab, "chaturbate_launch_combo")
    assert "Chaturbate:" in _label_texts(tab)
    notes = [label.text() for label in tab.findChildren(QLabel)]
    assert any("Chaturbate" in text and "refuse" in text for text in notes)


def test_recording_scope_note_wording() -> None:
    assert recording_scope_note(["Kick"]).endswith(
        "Kick is set to yt-dlp below and will not be recorded. "
        "Chaturbate streams are never recorded."
    )
    assert "Twitch, YouTube and Kick are set" in recording_scope_note(["Twitch", "YouTube", "Kick"])


def test_program_locations_are_named_and_checked(
    prefs: PreferencesDialog, monkeypatch: pytest.MonkeyPatch
) -> None:
    tab = prefs.playback_tab
    labels = _label_texts(tab)
    assert "Streamlink location:" in labels and "Player location:" in labels
    assert "Path:" not in labels

    monkeypatch.setattr(
        playback_tab.shutil, "which", lambda name: "/opt/bin/" + name if name == "here" else None
    )
    tab.sl_path_edit.setText("here")
    assert tab.sl_path_status.text() == "Found: /opt/bin/here"
    tab.sl_path_edit.setText("gone")
    assert tab.sl_path_status.text().startswith("Not found.")

    tab.player_path_edit.setText("")
    assert tab.player_path_status.text().startswith("Not set.")
    tab.player_path_edit.setText("gone --fs")
    assert tab.player_path_status.text().startswith("Not found.")
    tab.player_path_edit.setText("here --fs")  # arguments after the program are allowed
    assert tab.player_path_status.text() == "Found: /opt/bin/here"


def test_long_arguments_show_their_start(prefs: PreferencesDialog) -> None:
    tab = prefs.playback_tab

    assert len(tab.player_args_edit.text()) > 40  # the default is long
    assert tab.player_args_edit.cursorPosition() == 0
    assert tab.sl_args_edit.cursorPosition() == 0


def test_new_window_option_is_only_offered_for_a_named_browser(
    prefs: PreferencesDialog, app: FakeApp
) -> None:
    # The system default browser is opened with a bare address: there is no
    # way to ask it for a new window, so the option did nothing.
    tab = prefs.chat_tab
    combo = tab.browser_combo

    combo.setCurrentIndex(combo.findData("default"))
    assert not tab.new_window_cb.isEnabled()
    assert "Pick a specific browser" in tab.new_window_cb.toolTip()

    combo.setCurrentIndex(combo.findData("firefox"))
    assert tab.new_window_cb.isEnabled()


def test_turning_the_turbo_option_on_looks_for_the_cookie_now(
    prefs: PreferencesDialog, app: FakeApp
) -> None:
    # The cookie is otherwise only looked for at startup and at login, so
    # ticking the box did nothing until the app was restarted.
    tab = prefs.playback_tab
    tab.update_twitch_turbo_state(True)
    tab.twitch_turbo_cb.setChecked(False)
    app.calls.clear()

    tab.twitch_turbo_cb.setChecked(True)
    assert app.calls.count("refresh_twitch_browser_token") == 1

    # Any other change on the tab does not look again.
    tab.show_console_cb.setChecked(not tab.show_console_cb.isChecked())
    assert app.calls.count("refresh_twitch_browser_token") == 1


def test_the_turbo_option_says_what_it_needs(prefs: PreferencesDialog, app: FakeApp) -> None:
    tab = prefs.playback_tab

    assert tab.twitch_turbo_cb.text() == "Use my Twitch login to skip ads"
    assert not tab.twitch_turbo_cb.isEnabled()
    assert "Log in to Twitch in the Accounts tab" in tab.twitch_turbo_note.text()
    assert "Turbo or a subscription" in tab.twitch_turbo_note.text()

    tab.update_twitch_turbo_state(True)
    assert tab.twitch_turbo_cb.isEnabled()
    assert "Log in to Twitch" not in tab.twitch_turbo_note.text()
    assert "Turbo or a subscription" in tab.twitch_turbo_note.text()


def test_playback_says_when_changes_apply_and_what_a_launch_method_is(
    prefs: PreferencesDialog,
) -> None:
    text = _label_texts(prefs.playback_tab)

    assert "Changes apply the next time you play a stream." in text
    assert "How the stream is handed to the player." in text


# --- Chat (findings 11, 18) ------------------------------------------------------------


def test_chat_logging_children_follow_the_logging_switch(prefs: PreferencesDialog) -> None:
    tab = prefs.chat_tab

    tab.log_enabled_cb.setChecked(False)
    for child in (
        tab.log_disk_spin,
        tab.log_format_combo,
        tab.log_history_cb,
        tab.log_history_spin,
    ):
        assert not child.isEnabled(), child

    tab.log_enabled_cb.setChecked(True)
    tab.log_history_cb.setChecked(True)
    for child in (
        tab.log_disk_spin,
        tab.log_format_combo,
        tab.log_history_cb,
        tab.log_history_spin,
    ):
        assert child.isEnabled(), child


def test_messages_to_load_follows_load_history(prefs: PreferencesDialog) -> None:
    tab = prefs.chat_tab
    tab.log_enabled_cb.setChecked(True)

    tab.log_history_cb.setChecked(False)
    assert not tab.log_history_spin.isEnabled()
    tab.log_history_cb.setChecked(True)
    assert tab.log_history_spin.isEnabled()


def test_plain_text_format_explains_what_happens_to_history(prefs: PreferencesDialog) -> None:
    tab = prefs.chat_tab
    tab.log_enabled_cb.setChecked(True)

    tab.log_format_combo.setCurrentIndex(tab.log_format_combo.findData("jsonl"))
    assert tab.log_format_note.isHidden()

    tab.log_format_combo.setCurrentIndex(tab.log_format_combo.findData("text"))
    assert not tab.log_format_note.isHidden()
    assert "read from Structured logs only" in tab.log_format_note.text()
    # Earlier structured logs still load, so the option is not switched off.
    assert tab.log_history_cb.isEnabled()


def test_timestamp_format_follows_show_timestamps(prefs: PreferencesDialog) -> None:
    tab = prefs.chat_tab

    tab.chat_timestamps_cb.setChecked(False)
    assert not tab.chat_ts_format_combo.isEnabled()
    tab.chat_timestamps_cb.setChecked(True)
    assert tab.chat_ts_format_combo.isEnabled()


def test_chat_labels_are_plain_words(prefs: PreferencesDialog) -> None:
    tab = prefs.chat_tab
    labels = _label_texts(tab)

    assert tab.chat_auto_cb.text() == "Open chat when I play a stream"
    assert "Messages kept per chat:" in labels and "Scrollback buffer:" not in labels
    assert "Messages to load:" in labels and "History lines:" not in labels
    # The chat window's gear menu calls it "Show Name Colors".
    assert tab.chat_name_colors_cb.text() == "Show name colors"
    assert tab.chat_font_spin.suffix() == " pt"
    assert tab.log_format_combo.itemText(tab.log_format_combo.findData("jsonl")) == (
        "Structured (needed for chat history)"
    )
    assert "emote" in tab.chat_metrics_cb.toolTip().lower()
    assert tab.bl_platform_filter.itemText(tab.bl_platform_filter.findData("youtube")) == "YouTube"
    assert tab._format_platform_label("youtube:UC123") == "YouTube"
    assert tab._format_platform_label("mystery:1") == "Mystery"


def test_ok_stays_disabled_until_both_fields_are_filled(qapp: QApplication) -> None:
    """Add Nickname / Add Note used to close and save nothing when a field was empty."""
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )
    username, note = QLineEdit(), QLineEdit()
    ok = buttons.button(QDialogButtonBox.StandardButton.Ok)

    ChatTab._require_fields(buttons, username, note)
    assert not ok.isEnabled()
    assert ok.toolTip() == "Fill in both fields first"

    username.setText("someone")
    assert not ok.isEnabled()
    note.setText("   ")
    assert not ok.isEnabled()  # blanks are not a note
    note.setText("friendly")
    assert ok.isEnabled()
    assert ok.toolTip() == ""


def test_changing_a_chat_setting_relays_out_open_chats(
    prefs: PreferencesDialog, app: FakeApp
) -> None:
    app._chat_window = FakeChatWindow()

    prefs.chat_tab.chat_font_spin.setValue(prefs.chat_tab.chat_font_spin.value() + 2)

    assert "relayout_all" in app._chat_window.calls
    assert app._chat_window.calls.index("relayout_all") > app._chat_window.calls.index(
        "update_tab_style"
    )


def test_changing_a_chat_setting_without_a_chat_window_is_fine(
    prefs: PreferencesDialog, app: FakeApp
) -> None:
    app._chat_window = None

    prefs.chat_tab.chat_spacing_spin.setValue(prefs.chat_tab.chat_spacing_spin.value() + 1)

    assert "save_settings" in app.calls


def test_the_notification_transport_choice_is_hidden_where_there_is_none(
    app: FakeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows both remaining choices mean native toasts; notify-send does not exist."""
    from livestream_list.core import platform

    linux = PreferencesDialog(None, app).general_tab  # type: ignore[arg-type]
    assert linux._notif_layout.isRowVisible(linux.notif_backend_combo)
    assert linux.notif_backend_combo.findData("notify-send") >= 0

    monkeypatch.setattr(platform, "IS_WINDOWS", True)
    windows = PreferencesDialog(None, app).general_tab  # type: ignore[arg-type]
    assert not windows._notif_layout.isRowVisible(windows.notif_backend_combo)
    assert windows.notif_backend_combo.findData("notify-send") == -1
