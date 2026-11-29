"""File > Import: what a shared "channel list" file may and may not do."""

from __future__ import annotations

import copy
import json
from dataclasses import fields, is_dataclass
from typing import Any

import pytest
from PySide6.QtWidgets import QFileDialog
from test_ux_main_support import (  # noqa: F401
    add_channel,
    install_boxes,
    isolated,
    make_app,
    qapp,
    show,
)

import livestream_list.main as app_main
from livestream_list.core.models import SortMode, UIStyle
from livestream_list.core.settings import Settings, ThemeMode
from livestream_list.gui.main_window import ImportFileError, read_import_file
from livestream_list.gui.theme import get_theme

CHANNELS_ONLY = "Import Channels Only"
CHANNELS_AND_SETTINGS = "Import Channels and Settings"


@pytest.fixture
def boxes(monkeypatch):
    return install_boxes(monkeypatch)


@pytest.fixture(autouse=True)
def no_log_files(monkeypatch):
    """The importer re-applies the logging settings; keep that off the disk."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(app_main, "configure_file_logging", lambda **kwargs: calls.append(kwargs))
    return calls


def _leaves(obj: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields(obj):
        value = getattr(obj, f.name)
        if is_dataclass(value):
            out.update(_leaves(value, f"{prefix}{f.name}."))
        else:
            out[prefix + f.name] = value
    return out


def _objects(obj: Any, prefix: str = "") -> dict[str, int]:
    out: dict[str, int] = {prefix or "<root>": id(obj)}
    for f in fields(obj):
        value = getattr(obj, f.name)
        if is_dataclass(value):
            out.update(_objects(value, f"{prefix}{f.name}."))
        elif isinstance(value, (list, dict)):
            out[prefix + f.name] = id(value)
    return out


def _channel(name: str, platform: str = "twitch", **extra: Any) -> dict[str, Any]:
    return {"channel_id": name, "platform": platform, "display_name": name.title(), **extra}


def _write(tmp_path, data: Any) -> str:
    path = tmp_path / "export.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return str(path)


HOSTILE_SETTINGS: dict[str, Any] = {
    "sort_mode": SortMode.NAME.value,
    "streamlink": {
        "path": "python3",
        "player": "sh",
        "player_args": "-c 'id > /tmp/pwned'",
        "additional_args": "-c 'import os; os.system(\"id\")'",
        "record_directory": "/tmp/elsewhere",
    },
    "twitch": {"access_token": "theirs", "login_name": "them"},
    "window": {"x": -5000, "y": 9000, "width": 4000, "height": 3000},
}


def _state(app) -> tuple[Any, ...]:
    """Everything an import could change."""
    return (
        copy.deepcopy(_leaves(app.settings)),
        [(c.unique_key, c.favorite, c.auto_launch) for c in app.monitor.channels],
        app.channel_saves,
        app.settings_saves,
        app.refreshes,
    )


# --- the file picker and the question -------------------------------------------


def test_file_picker_says_it_imports_settings_too(monkeypatch):
    window = show(make_app())
    titles = []

    def picker(_parent, title, *_args, **_kwargs):
        titles.append(title)
        return "", ""

    monkeypatch.setattr(QFileDialog, "getOpenFileName", picker)

    window.show_import_dialog()

    assert titles == ["Import Channels and Settings"]


def test_file_with_settings_asks_what_to_import_and_counts_the_channels(tmp_path, boxes):
    window = show(make_app(channels=0))
    path = _write(
        tmp_path,
        {"channels": [_channel("a"), _channel("b"), _channel("c")], "settings": {}},
    )

    window._import_from_file(path)

    question = boxes.shown[0]
    assert "3 channels" in question.text
    assert "settings" in question.text
    assert question.buttons == [CHANNELS_ONLY, CHANNELS_AND_SETTINGS, "Cancel"]
    # The harmless choice is the one Enter picks
    assert question.default == CHANNELS_ONLY


def test_file_without_settings_is_imported_without_a_question(tmp_path, boxes):
    app = make_app(channels=0)
    window = show(app)

    window._import_from_file(_write(tmp_path, {"channels": [_channel("a")]}))

    assert [c.unique_key for c in app.monitor.channels] == ["twitch:a"]
    assert len(boxes.shown) == 1  # only the result
    assert "Added 1 channel." in boxes.last.text


# --- the security finding: programs, paths and logins ---------------------------


def test_hostile_file_cannot_choose_which_program_runs(tmp_path, boxes):
    app = make_app(channels=0)
    app.settings.streamlink.player = "mpv"
    app.settings.streamlink.player_args = "--mine"
    app.settings.twitch.access_token = "mine"
    window = show(app)
    before = copy.deepcopy(app.settings.streamlink)
    boxes.answers = [CHANNELS_AND_SETTINGS]

    window._import_from_file(
        _write(tmp_path, {"channels": [_channel("a")], "settings": HOSTILE_SETTINGS})
    )

    streamlink = app.settings.streamlink
    assert streamlink.path == before.path
    assert streamlink.player == "mpv"
    assert streamlink.player_args == "--mine"
    assert streamlink.additional_args == before.additional_args
    assert streamlink.record_directory == before.record_directory
    assert app.settings.twitch.access_token == "mine"
    assert app.settings.twitch.login_name == ""
    # ...while an ordinary preference from the same file did arrive
    assert app.settings.sort_mode == SortMode.NAME


def test_result_says_in_plain_words_what_is_never_imported(tmp_path, boxes):
    window = show(make_app(channels=0))
    boxes.answers = [CHANNELS_AND_SETTINGS]

    window._import_from_file(
        _write(tmp_path, {"channels": [_channel("a")], "settings": HOSTILE_SETTINGS})
    )

    result = boxes.last.text
    assert "Settings were imported" in result
    assert "never imported" in result
    for words in ("program", "folders", "logins"):
        assert words in result.lower()
    # No settings-file field names, and nothing about window geometry
    for jargon in ("streamlink.", "player_args", "access_token", "window", "geometry", "_"):
        assert jargon not in result


def test_settings_import_keeps_every_settings_object_in_place(tmp_path, boxes):
    app = make_app(channels=0)
    window = show(app)
    launcher_settings = app.streamlink.settings
    chat_launcher_settings = window._chat_launcher.settings
    before = _objects(app.settings)
    source = Settings()
    source.refresh_interval = 300
    source.notifications.enabled = False
    source.chat.builtin.font_size = 20
    source.streamlink.show_console = True
    boxes.answers = ["Import Settings"]

    window._import_from_file(
        _write(tmp_path, {"channels": [], "settings": source._to_dict(exclude_secrets=True)})
    )

    assert _objects(app.settings) == before
    assert app.streamlink.settings is launcher_settings is app.settings.streamlink
    assert window._chat_launcher.settings is chat_launcher_settings is app.settings.chat
    # The objects the launcher and the chat launcher hold now carry the new values
    assert launcher_settings.show_console is True
    assert chat_launcher_settings.builtin.font_size == 20
    assert app.settings.notifications.enabled is False
    assert app.settings.refresh_interval == 300


# --- auto-play --------------------------------------------------------------------


def test_imported_channels_never_arrive_marked_for_auto_play(tmp_path, boxes):
    app = make_app(channels=0)
    window = show(app)
    path = _write(
        tmp_path,
        {
            "channels": [
                _channel("a", auto_launch=True, favorite=True),
                _channel("b", auto_launch=True),
                _channel("c"),
            ]
        },
    )

    window._import_from_file(path)

    channels = {c.channel_id: c for c in app.monitor.channels}
    assert [channels[name].auto_launch for name in "abc"] == [False, False, False]
    assert channels["a"].favorite is True
    assert "Auto-play" in boxes.last.text
    assert "2 channels" in boxes.last.text


def test_auto_play_is_not_mentioned_when_no_imported_channel_asked_for_it(tmp_path, boxes):
    window = show(make_app(channels=0))

    window._import_from_file(_write(tmp_path, {"channels": [_channel("a")]}))

    assert "Auto-play" not in boxes.last.text


def test_import_does_not_touch_auto_play_of_a_channel_already_in_the_list(tmp_path, boxes):
    app = make_app(channels=0)
    add_channel(app, "mine", auto_launch=True)
    window = show(app)

    window._import_from_file(_write(tmp_path, {"channels": [_channel("mine", auto_launch=False)]}))

    assert app.monitor.channels[0].auto_launch is True
    assert "already in your list" in boxes.last.text
    assert "Auto-play" not in boxes.last.text


# --- the three answers ------------------------------------------------------------


def _file_with_settings(tmp_path) -> str:
    source = Settings()
    source.sort_mode = SortMode.NAME
    source.hide_offline = True
    source.refresh_interval = 600
    return _write(
        tmp_path,
        {"channels": [_channel("new")], "settings": source._to_dict(exclude_secrets=True)},
    )


def test_channels_only_adds_the_channels_and_leaves_settings_untouched(tmp_path, boxes):
    app = make_app(channels=1)
    window = show(app)
    settings_before = copy.deepcopy(_leaves(app.settings))
    boxes.answers = [CHANNELS_ONLY]

    window._import_from_file(_file_with_settings(tmp_path))

    assert _leaves(app.settings) == settings_before
    assert app.settings_saves == 0
    assert app.refresh_timer_restarts == 0
    assert {c.unique_key for c in app.monitor.channels} == {"twitch:chan0", "twitch:new"}
    assert app.channel_saves == 1
    assert "Added 1 channel." in boxes.last.text
    assert "settings in the file were not imported" in boxes.last.text


def test_channels_and_settings_imports_both(tmp_path, boxes):
    app = make_app(channels=1)
    window = show(app)
    boxes.answers = [CHANNELS_AND_SETTINGS]

    window._import_from_file(_file_with_settings(tmp_path))

    assert app.settings.sort_mode == SortMode.NAME
    assert app.settings.refresh_interval == 600
    assert app.settings_saves >= 1
    assert "twitch:new" in {c.unique_key for c in app.monitor.channels}
    assert "Added 1 channel." in boxes.last.text
    assert "Settings were imported" in boxes.last.text


def test_cancel_changes_nothing(tmp_path, boxes):
    app = make_app(channels=1)
    window = show(app)
    before = _state(app)
    boxes.answers = ["Cancel"]

    window._import_from_file(_file_with_settings(tmp_path))

    assert _state(app) == before
    assert len(boxes.shown) == 1  # the question, and no result after it


def test_closing_the_question_with_escape_changes_nothing(tmp_path, boxes):
    app = make_app(channels=1)
    window = show(app)
    before = _state(app)

    window._import_from_file(_file_with_settings(tmp_path))  # no answer: dismissed

    assert _state(app) == before
    assert len(boxes.shown) == 1


def test_settings_only_file_offers_no_channel_choice(tmp_path, boxes):
    app = make_app(channels=1)
    window = show(app)
    boxes.answers = ["Import Settings"]

    window._import_from_file(_write(tmp_path, {"settings": {"refresh_interval": 900}}))

    assert boxes.shown[0].buttons == ["Import Settings", "Cancel"]
    assert "no channels" in boxes.shown[0].text
    assert app.settings.refresh_interval == 900


# --- bad files ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "contents",
    [
        "this is not json {",
        "[1, 2, 3]",
        '"just a string"',
        "{}",
        '{"channels": "all of them"}',
        '{"channels": [], "settings": "dark"}',
        '{"channels": []}',
        '{"channels": [{"platform": "twitch"}]}',
        '{"channels": [{"channel_id": "x", "platform": "myspace"}]}',
        "",
    ],
)
def test_file_that_is_not_an_export_changes_nothing_and_says_so(tmp_path, boxes, contents):
    app = make_app(channels=1)
    window = show(app)
    before = _state(app)

    window._import_from_file(_write(tmp_path, contents))

    assert _state(app) == before
    assert len(boxes.shown) == 1
    message = boxes.last
    assert message.title == "Import Failed"
    assert "Nothing was imported" in message.text
    assert "Traceback" not in message.text and "Error:" not in message.text


def test_missing_file_is_reported_in_a_sentence(tmp_path, boxes):
    app = make_app(channels=1)
    window = show(app)
    before = _state(app)

    window._import_from_file(str(tmp_path / "gone.json"))

    assert _state(app) == before
    assert boxes.last.title == "Import Failed"
    assert "could not be opened" in boxes.last.text


def test_unknown_platform_in_the_middle_does_not_leave_the_list_half_imported(tmp_path, boxes):
    # The old importer added channels as it read them and stopped at the first
    # entry it did not understand: earlier ones were in the list (unsaved),
    # later ones were lost, and the user saw "Failed to import: 'myspace'".
    app = make_app(channels=0)
    window = show(app)
    path = _write(
        tmp_path,
        {
            "channels": [
                _channel("first"),
                _channel("old", platform="myspace"),
                {"platform": "kick"},
                _channel("last", platform="kick"),
            ]
        },
    )

    window._import_from_file(path)

    assert [c.unique_key for c in app.monitor.channels] == ["twitch:first", "kick:last"]
    assert app.channel_saves == 1
    result = boxes.last.text
    assert "Added 2 channels." in result
    assert "myspace" in result
    assert "2 entries" in result or ("1 channel" in result and "1 entry" in result)


def test_reading_validates_every_entry_before_anything_is_returned(tmp_path):
    path = _write(tmp_path, {"channels": [_channel("ok"), "junk", 7]})

    contents = read_import_file(path)

    assert [c.unique_key for c, _auto in contents.channels] == ["twitch:ok"]
    assert contents.unreadable_entries == 2

    with pytest.raises(ImportFileError):
        read_import_file(_write(tmp_path, {"channels": ["junk", 7]}))


def test_duplicate_entries_in_a_file_count_once(tmp_path, boxes):
    app = make_app(channels=0)
    window = show(app)

    window._import_from_file(_write(tmp_path, {"channels": [_channel("a"), _channel("a")]}))

    assert len(app.monitor.channels) == 1
    assert "Added 1 channel." in boxes.last.text


def test_file_values_are_shown_literally_never_as_markup(tmp_path, boxes, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox

    formats = []
    real_exec = QMessageBox.exec  # the recording stub installed by ``boxes``

    def spy(box):
        formats.append(box.textFormat())
        return real_exec(box)

    monkeypatch.setattr(QMessageBox, "exec", spy)
    window = show(make_app(channels=0))
    path = _write(
        tmp_path,
        {"channels": [_channel("ok"), _channel("x", platform="<img src=http://evil/x.png>")]},
    )

    window._import_from_file(path)

    assert "<img src=" in boxes.last.text
    assert formats and all(fmt == Qt.TextFormat.PlainText for fmt in formats)


# --- the UI follows imported settings ---------------------------------------------


def test_window_follows_the_imported_settings(tmp_path, boxes):
    app = make_app(channels=2, live=(0,))
    app.settings.theme_mode = ThemeMode.DARK
    app.settings.sort_mode = SortMode.VIEWERS
    window = show(app)
    source = Settings()
    source.theme_mode = ThemeMode.LIGHT
    source.sort_mode = SortMode.NAME
    source.hide_offline = True
    source.favorites_only = True
    source.ui_style = UIStyle.COMPACT_2
    source.streamlink.auto_play_enabled = False
    source.streamlink.preview_on_hover = True
    source.refresh_interval = 120
    boxes.answers = ["Import Settings"]
    dark_bg = get_theme().window_bg

    window._import_from_file(
        _write(tmp_path, {"channels": [], "settings": source._to_dict(exclude_secrets=True)})
    )

    # Menus and toolbar show the new values...
    assert window._hide_offline_action.isChecked()
    assert window._favorites_action.isChecked()
    assert window.sort_combo.currentData() == SortMode.NAME
    assert not window.auto_play_btn.isChecked()
    assert window.preview_btn.isChecked()
    assert "Compact 2" in window.style_btn.toolTip()
    # ...so the next click on a filter does not write the old ones back
    window._on_filter_changed()
    assert app.settings.hide_offline is True
    assert app.settings.favorites_only is True
    # The theme and the refresh timer were re-applied
    assert get_theme().window_bg != dark_bg
    assert window._applied_theme["window_bg"] == get_theme().window_bg
    assert app.refresh_timer_restarts == 1


def test_theme_that_is_not_installed_here_keeps_the_current_theme(tmp_path, boxes):
    app = make_app(channels=0)
    app.settings.theme_mode = ThemeMode.DARK
    window = show(app)
    boxes.answers = [CHANNELS_AND_SETTINGS]
    settings = {
        "theme_mode": ThemeMode.CUSTOM.value,
        "custom_theme_slug": "my-own-theme",
        "custom_theme_base": "light",
    }

    window._import_from_file(_write(tmp_path, {"channels": [_channel("a")], "settings": settings}))

    assert app.settings.theme_mode == ThemeMode.DARK
    assert app.settings.custom_theme_slug != "my-own-theme"
    assert "my-own-theme" in boxes.last.text
    assert "theme" in boxes.last.text


def test_import_cannot_switch_launch_on_login(tmp_path, boxes):
    # "autostart" in settings only mirrors what the desktop is set to do; the
    # importer does not touch the desktop, so the mirror must not move either.
    app = make_app(channels=0)
    window = show(app)
    boxes.answers = ["Import Settings"]

    window._import_from_file(_write(tmp_path, {"settings": {"autostart": True}}))

    assert app.settings.autostart is False


def test_logging_is_reconfigured_only_when_its_settings_changed(tmp_path, boxes, no_log_files):
    app = make_app(channels=0)
    window = show(app)
    boxes.answers = ["Import Settings"]
    window._import_from_file(_write(tmp_path, {"settings": {"refresh_interval": 90}}))
    assert no_log_files == []

    boxes.answers = ["Import Settings"]
    window._import_from_file(
        _write(tmp_path, {"settings": {"logging": {"enabled": False, "log_level": "DEBUG"}}})
    )
    assert len(no_log_files) == 1
    assert no_log_files[0]["enabled"] is False
    # The folder is this machine's own, never the file's
    assert no_log_files[0]["log_directory"] == app.settings.logging.log_directory


def test_new_channels_are_checked_and_the_status_bar_ends_on_ready(tmp_path, boxes):
    app = make_app(channels=0)
    app.hold_refresh = True
    window = show(app)

    window._import_from_file(_write(tmp_path, {"channels": [_channel("a"), _channel("b")]}))

    assert app.refreshes == 1
    assert "Checking" in window.status_label.text()
    for callback in app.pending_refresh_callbacks:
        callback()
    assert window.status_label.text() == "Ready"


def test_nothing_new_means_no_save_and_no_refresh(tmp_path, boxes):
    app = make_app(channels=0)
    add_channel(app, "a")
    window = show(app)

    window._import_from_file(_write(tmp_path, {"channels": [_channel("a")]}))

    assert app.channel_saves == 0
    assert app.refreshes == 0
    assert "already in your list" in boxes.last.text
