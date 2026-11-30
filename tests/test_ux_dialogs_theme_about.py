"""The theme editor's unsaved-changes handling, and the About and Export dialogs.

Built offscreen against a stand-in application with throwaway config
directories. The "unsaved changes" question is answered by the test, and the
update check's network call is replaced, so nothing blocks and nothing leaves
the machine.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import threading
import time
import webbrowser
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication, QDialog, QLabel

from livestream_list.core import urls
from livestream_list.core.settings import Settings, ThemeMode
from livestream_list.core.theme_data import (
    ALPHA_COLOR_FIELDS,
    BUILTIN_THEMES,
    ThemeData,
    load_theme_file,
    save_theme_file,
    theme_colors_to_dict,
    theme_data_to_theme_colors,
)
from livestream_list.gui.chat import chaturbate_web_chat, youtube_web_chat
from livestream_list.gui.dialogs import about as about_module
from livestream_list.gui.dialogs.about import AboutDialog
from livestream_list.gui.dialogs.export import ExportDialog
from livestream_list.gui.dialogs.preferences.dialog import PreferencesDialog
from livestream_list.gui.dialogs.theme_editor import ThemeEditorWidget, is_valid_color
from livestream_list.gui.dialogs.themed import tone_color
from livestream_list.gui.theme import ThemeManager, get_app_stylesheet, get_theme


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


class FakeApp:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.monitor = None
        self.chat_manager = None
        self._chat_window = None
        self.main_window = None
        self.tray_icon = None
        self.notifier = None
        self.notification_bridge = None

    def save_settings(self) -> None:
        pass

    def update_refresh_interval(self, _value: int) -> None:
        pass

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


def _custom_theme(slug: str = "mine", name: str = "Mine") -> ThemeData:
    """Save a custom copy of the dark theme and return it."""
    base = BUILTIN_THEMES["dark"]
    td = ThemeData(
        name=name,
        slug=slug,
        base="dark",
        colors=theme_colors_to_dict(theme_data_to_theme_colors(base)),
    )
    save_theme_file(td)
    return td


def _open_theme(editor: ThemeEditorWidget, td: ThemeData) -> None:
    editor._populate_theme_combo(select_slug=td.slug)
    editor._load_theme_into_editor(td)
    editor._apply_theme_live(td)


def _edit(editor: ThemeEditorWidget, field: str, value: str) -> None:
    """Type a value into a colour field and leave it, as a user would."""
    editor._color_edits[field].setText(value)
    editor._on_color_changed()


@pytest.fixture
def editor(app: FakeApp) -> ThemeEditorWidget:
    widget = ThemeEditorWidget(app)  # type: ignore[arg-type]
    widget.show()
    QApplication.processEvents()
    return widget


def _answer(editor: ThemeEditorWidget, choice: str) -> list[str]:
    """Answer the "unsaved changes" question with ``choice``; returns the times it was asked."""
    asked: list[str] = []

    def ask() -> str:
        asked.append(choice)
        return choice

    editor._ask_about_unsaved_changes = ask  # type: ignore[method-assign]
    return asked


# --- Theme editor (finding 17) ----------------------------------------------------


def test_a_builtin_theme_says_why_it_cannot_be_edited(editor: ThemeEditorWidget) -> None:
    assert not editor._builtin_note.isHidden()
    assert editor._builtin_note.text() == (
        "Built-in themes can't be edited. Click Customize to make an editable copy."
    )
    assert not editor._color_edits["accent"].isEnabled()
    assert not editor.has_unsaved_changes()
    assert editor._unsaved_label.isHidden()


def test_a_custom_theme_hides_the_builtin_explanation(editor: ThemeEditorWidget) -> None:
    _open_theme(editor, _custom_theme())

    assert editor._builtin_note.isHidden()
    assert editor._color_edits["accent"].isEnabled()


def test_row_buttons_are_called_default_and_alpha_fields_ask_for_alpha(
    editor: ThemeEditorWidget,
) -> None:
    assert {button.text() for button in editor._color_resets.values()} == {"Default"}
    for field, edit in editor._color_edits.items():
        expected = "#AARRGGBB" if field in ALPHA_COLOR_FIELDS else "#RRGGBB"
        assert edit.placeholderText() == expected, field


def test_an_edit_is_marked_unsaved_until_it_is_saved(editor: ThemeEditorWidget) -> None:
    td = _custom_theme()
    _open_theme(editor, td)
    assert editor._unsaved_label.isHidden()
    assert not editor._save_btn.isEnabled() and not editor._discard_btn.isEnabled()

    _edit(editor, "accent", "#ff8800")

    assert editor.has_unsaved_changes()
    assert not editor._unsaved_label.isHidden()
    assert editor._unsaved_label.text() == "Unsaved changes"
    assert editor._save_btn.isEnabled() and editor._discard_btn.isEnabled()
    assert get_theme().accent == "#ff8800"  # applied live, which is why it looked saved

    editor._on_save()

    assert not editor.has_unsaved_changes()
    assert editor._unsaved_label.isHidden()
    assert not editor._save_btn.isEnabled()
    from livestream_list.core.theme_data import get_themes_dir

    assert load_theme_file(get_themes_dir() / "mine.json").colors["accent"] == "#ff8800"


def test_typing_a_colour_and_clicking_save_saves_it(editor: ThemeEditorWidget) -> None:
    # Save was disabled until the field was left, and a click on a disabled
    # button does not move the focus, so the click did nothing at all.
    from PySide6.QtTest import QTest

    from livestream_list.core.theme_data import get_themes_dir

    td = _custom_theme()
    _open_theme(editor, td)
    editor.activateWindow()
    assert QTest.qWaitForWindowActive(editor, 2000)
    field = editor._color_edits["accent"]
    field.setFocus()
    field.selectAll()

    QTest.keyClicks(field, "#123456")
    assert editor._save_btn.isEnabled() and editor._discard_btn.isEnabled()
    QTest.mouseClick(editor._save_btn, Qt.MouseButton.LeftButton)

    assert load_theme_file(get_themes_dir() / "mine.json").colors["accent"] == "#123456"
    assert not editor._save_btn.isEnabled()


def test_renaming_counts_as_an_unsaved_change(editor: ThemeEditorWidget) -> None:
    _open_theme(editor, _custom_theme())

    editor._name_edit.setText("Mine, renamed")

    assert editor.has_unsaved_changes()
    assert not editor._unsaved_label.isHidden()


def test_discard_goes_back_to_the_saved_colours(editor: ThemeEditorWidget) -> None:
    td = _custom_theme()
    saved_accent = td.colors["accent"]
    _open_theme(editor, td)
    _edit(editor, "accent", "#ff8800")

    editor._on_discard()

    assert not editor.has_unsaved_changes()
    assert editor._color_edits["accent"].text() == saved_accent
    assert get_theme().accent == saved_accent
    assert editor._unsaved_label.isHidden()


def test_nothing_is_asked_when_nothing_changed(editor: ThemeEditorWidget) -> None:
    _open_theme(editor, _custom_theme())
    asked = _answer(editor, "cancel")

    assert editor.resolve_unsaved_changes() is True
    assert asked == []


def test_switching_themes_with_unsaved_edits_can_be_cancelled(
    editor: ThemeEditorWidget,
) -> None:
    td = _custom_theme()
    _open_theme(editor, td)
    _edit(editor, "accent", "#ff8800")
    asked = _answer(editor, "cancel")

    editor._theme_combo.setCurrentIndex(editor._theme_combo.findData("light"))

    assert asked == ["cancel"]
    # Still on the theme being edited, with the edit intact.
    assert editor._theme_combo.currentData() == "mine"
    assert editor._editing_data is not None and editor._editing_data.slug == "mine"
    assert editor._color_edits["accent"].text() == "#ff8800"
    assert editor.has_unsaved_changes()


def test_switching_themes_can_save_the_edits_first(editor: ThemeEditorWidget) -> None:
    from livestream_list.core.theme_data import get_themes_dir

    _open_theme(editor, _custom_theme())
    _edit(editor, "accent", "#ff8800")
    editor._name_edit.setText("Renamed")
    _answer(editor, "save")

    editor._theme_combo.setCurrentIndex(editor._theme_combo.findData("light"))

    saved = load_theme_file(get_themes_dir() / "mine.json")
    assert saved.colors["accent"] == "#ff8800" and saved.name == "Renamed"
    assert editor._editing_data is not None and editor._editing_data.slug == "light"
    # The saved theme's entry was renamed, not the one that was switched to.
    assert editor._theme_combo.itemText(editor._theme_combo.findData("mine")) == "Renamed"
    assert editor._theme_combo.currentText().startswith("Light")


def test_switching_themes_can_discard_the_edits(editor: ThemeEditorWidget) -> None:
    from livestream_list.core.theme_data import get_themes_dir

    td = _custom_theme()
    _open_theme(editor, td)
    _edit(editor, "accent", "#ff8800")
    _answer(editor, "discard")

    editor._theme_combo.setCurrentIndex(editor._theme_combo.findData("light"))

    assert load_theme_file(get_themes_dir() / "mine.json").colors["accent"] == td.colors["accent"]
    assert editor._editing_data is not None and editor._editing_data.slug == "light"
    assert not editor.has_unsaved_changes()


def test_importing_a_theme_asks_first(
    editor: ThemeEditorWidget, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livestream_list.gui.dialogs import theme_editor

    _open_theme(editor, _custom_theme())
    _edit(editor, "accent", "#ff8800")
    _answer(editor, "cancel")

    def no_picker(*_args: Any, **_kwargs: Any) -> tuple[str, str]:
        raise AssertionError("the file picker opened although the user cancelled")

    monkeypatch.setattr(theme_editor.QFileDialog, "getOpenFileName", no_picker)

    editor._on_import()

    assert editor.has_unsaved_changes()


def test_closing_preferences_asks_about_unsaved_theme_edits(app: FakeApp) -> None:
    dialog = PreferencesDialog(None, app)  # type: ignore[arg-type]
    dialog.show()
    editor = dialog._theme_editor
    _open_theme(editor, _custom_theme())
    _edit(editor, "accent", "#ff8800")

    asked = _answer(editor, "cancel")
    dialog.accept()  # the Close button
    assert asked == ["cancel"]
    assert dialog.isVisible()

    dialog.reject()  # Escape
    assert dialog.isVisible()

    dialog.close()  # the window's close button
    assert dialog.isVisible()

    _answer(editor, "discard")
    dialog.accept()
    assert not dialog.isVisible()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert get_theme().accent != "#ff8800"


def test_preferences_closes_without_a_question_when_nothing_is_unsaved(app: FakeApp) -> None:
    dialog = PreferencesDialog(None, app)  # type: ignore[arg-type]
    dialog.show()
    asked = _answer(dialog._theme_editor, "cancel")

    dialog.accept()

    assert asked == []
    assert not dialog.isVisible()


@pytest.mark.parametrize(
    ("text", "valid"),
    [
        ("#1a2b3c", True),
        ("#abc", True),
        ("#80ffffff", True),
        ("red", True),
        ("", False),
        ("#12", False),
        ("#12345", False),
        ("blurple", False),  # passes the loader's "a word" rule, but is no colour
        ("#444; } QPushButton { color: red", False),
        ("rgb(1, 2, 3)", False),
    ],
)
def test_colour_validity_is_the_loaders_rule_plus_qt_understanding_it(
    text: str, valid: bool
) -> None:
    assert is_valid_color(text) is valid


def test_an_invalid_value_is_outlined_and_not_applied(editor: ThemeEditorWidget) -> None:
    td = _custom_theme()
    _open_theme(editor, td)
    edit = editor._color_edits["window_bg"]
    assert edit.styleSheet() == "" and edit.toolTip() == ""

    _edit(editor, "window_bg", "#12")

    assert tone_color("error") in edit.styleSheet()
    assert edit.toolTip().startswith("Not a color. Use #RRGGBB.")
    # The colour in use is unchanged, so there is nothing unsaved either.
    assert get_theme().window_bg == td.colors["window_bg"]
    assert not editor.has_unsaved_changes()

    _edit(editor, "window_bg", "#101010")

    assert edit.styleSheet() == "" and edit.toolTip() == ""
    assert get_theme().window_bg == "#101010"


def test_an_invalid_alpha_value_asks_for_the_alpha_format(editor: ThemeEditorWidget) -> None:
    _open_theme(editor, _custom_theme())
    field = sorted(ALPHA_COLOR_FIELDS)[0]

    editor._color_edits[field].setText("nope!")

    assert "Use #AARRGGBB" in editor._color_edits[field].toolTip()


def test_saving_with_an_invalid_field_keeps_the_last_good_colour(
    editor: ThemeEditorWidget,
) -> None:
    from livestream_list.core.theme_data import get_themes_dir

    td = _custom_theme()
    _open_theme(editor, td)
    _edit(editor, "accent", "#ff8800")
    editor._color_edits["window_bg"].setText("#12")

    editor._on_save()

    saved = load_theme_file(get_themes_dir() / "mine.json")
    assert saved.colors["accent"] == "#ff8800"
    assert saved.colors["window_bg"] == td.colors["window_bg"]


# --- About (finding 24) -------------------------------------------------------------


@pytest.fixture
def about(app: FakeApp) -> AboutDialog:
    dialog = AboutDialog(None, app)  # type: ignore[arg-type]
    dialog.show()
    QApplication.processEvents()
    return dialog


def _wait_until(condition: Any, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    return False


def test_about_lists_every_platform_and_colours_its_link_from_the_theme(
    about: AboutDialog,
) -> None:
    text = " ".join(label.text() for label in about.findChildren(QLabel))

    assert "Twitch, YouTube, Kick, and Chaturbate" in text
    assert f'style="color: {tone_color("link")};"' in text
    assert 'href="https://github.com/mkeguy106/livestream.list.qt"' in text


def test_the_update_check_runs_off_the_gui_thread(
    about: AboutDialog, monkeypatch: pytest.MonkeyPatch
) -> None:
    gui_thread = threading.current_thread()
    seen: list[bool] = []
    release = threading.Event()

    def fake_fetch(_repo: str) -> dict[str, Any]:
        seen.append(threading.current_thread() is gui_thread)
        release.wait(5)
        return {"tag_name": "v0.0.1"}

    monkeypatch.setattr(about_module, "fetch_latest_release", fake_fetch)
    # The real version comes from git tags, and a checkout without them (CI)
    # reports one older than any release.
    monkeypatch.setattr(about_module, "__version__", "1.0.0")

    about._check_for_updates()

    # Back at once, with the request still in flight: the window is not frozen.
    assert about.check_updates_btn.text() == "Checking..."
    assert not about.check_updates_btn.isEnabled()
    assert about.update_status.text() == "Checking for updates..."

    release.set()
    assert _wait_until(lambda: about.check_updates_btn.isEnabled())
    assert seen == [False]
    assert about.check_updates_btn.text() == "Check for Updates"
    assert about.update_status.text() == "You're running the latest version."


def test_a_failed_update_check_is_a_plain_sentence_then_the_reason(about: AboutDialog) -> None:
    about._on_update_checked(OSError("<urlopen error [Errno -3] Temporary failure>"))

    text = about.update_status.text()
    assert text.startswith("Could not reach GitHub to check for updates. Check your connection")
    assert text.endswith("(<urlopen error [Errno -3] Temporary failure>)")
    assert about.update_status.textFormat() == Qt.TextFormat.PlainText
    assert tone_color("error") in about.update_status.styleSheet()
    assert about.check_updates_btn.isEnabled()


def test_an_available_update_links_to_the_release(about: AboutDialog) -> None:
    about._on_update_checked(
        {"tag_name": "v999.0.0", "html_url": "https://github.com/x/y/releases/tag/v999.0.0"}
    )

    text = about.update_status.text()
    assert "Update available!" in text and "Latest: v999.0.0" in text
    assert 'href="https://github.com/x/y/releases/tag/v999.0.0"' in text
    assert tone_color("success") in about.update_status.styleSheet()


def test_release_data_from_the_network_cannot_inject_markup_or_odd_links(
    about: AboutDialog,
) -> None:
    about._on_update_checked(
        {"tag_name": 'v999.0.0<img src="x">', "html_url": "file:///etc/passwd"}
    )

    text = about.update_status.text()
    assert "<img" not in text and "&lt;img" in text
    assert "file:///etc/passwd" not in text
    assert 'href="https://github.com/mkeguy106/livestream.list.qt/releases"' in text


# --- Export -------------------------------------------------------------------------


def test_export_says_what_is_left_out_of_the_settings(app: FakeApp) -> None:
    app.monitor = SimpleNamespace(channels=[])  # type: ignore[assignment]

    dialog = ExportDialog(None, app)  # type: ignore[arg-type]

    assert dialog.include_settings_cb.text() == (
        "Include settings (login tokens and cookies are never exported)"
    )


def test_the_unsaved_changes_question_names_its_actions(
    editor: ThemeEditorWidget, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real question box: Save / Discard / Cancel, and closing it means Cancel."""
    from PySide6.QtWidgets import QMessageBox

    _open_theme(editor, _custom_theme(name="Mine"))
    _edit(editor, "accent", "#ff8800")
    seen: list[Any] = []

    def fake_exec(box: QMessageBox) -> int:
        seen.append((box.text(), [button.text() for button in box.buttons()]))
        return 0  # dismissed without choosing a button

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)

    assert editor.resolve_unsaved_changes() is False

    [(text, buttons)] = seen
    assert text == 'The theme "Mine" has changes that are not saved.'
    assert sorted(buttons) == ["Cancel", "Discard", "Save"]
    assert editor.has_unsaved_changes()  # nothing was saved or thrown away
