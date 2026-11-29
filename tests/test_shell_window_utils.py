"""Tests for the always-on-top KWin script and the tray menu."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import re
import subprocess
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from livestream_list.gui import window_utils
from livestream_list.gui.kwin_placement import WAYLAND_APP_ID
from livestream_list.gui.tray import TrayIcon
from livestream_list.gui.window_utils import build_window_property_script

APP = "Livestream List (Qt)"

# A channel display name that closes the string it used to be pasted into and
# runs a D-Bus call from inside the compositor.
HOSTILE = 'x"); callDBus("org.kde.Shutdown","/Shutdown","org.kde.Shutdown","logout"); ("'


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        app.shutdown()
        app = None
    return app or QApplication([])


def _split(script: str) -> tuple[dict, str]:
    """Return the script's CONFIG payload and the code that follows it."""
    first_line, _, body = script.partition("\n")
    match = re.fullmatch(r"var CONFIG = (.*);", first_line)
    assert match, first_line
    return json.loads(match.group(1)), body


def test_titles_travel_as_json_data_not_as_script_text():
    title = f"Chat - {HOSTILE}"

    script = build_window_property_script([title], "keepAbove", True, display_name=APP)
    config, body = _split(script)

    assert f"{title} — {APP}" in config["captions"]
    assert title in config["captions"]
    # Nothing the title contained appears in the code itself
    assert "callDBus" not in body
    assert "Shutdown" not in body


def test_script_code_is_the_same_whatever_the_titles_are():
    _, plain = _split(build_window_property_script(["Chat"], "keepAbove", True, display_name=APP))
    _, hostile = _split(
        build_window_property_script(
            [HOSTILE, "\\", "'", "\n"], "keepAbove", True, display_name=APP
        )
    )

    assert plain == hostile


def test_script_is_ascii_even_for_non_ascii_titles():
    script = build_window_property_script(["Chat - 日本語  "], "keepAbove", True, display_name=APP)

    assert script.isascii()
    assert "\n" not in script.partition("\n")[0]


def test_only_windows_with_our_app_id_are_touched():
    # The old script matched on caption alone, so toggling the chat window's
    # always-on-top also set it on a browser tab titled "ChatGPT".
    config, body = _split(
        build_window_property_script(["Chat"], "keepAbove", True, display_name=APP)
    )

    assert config["appId"] == WAYLAND_APP_ID
    assert "isOurs(w) && isNamed(" in body
    assert "CONFIG.appId" in body


def test_bare_title_is_matched_exactly_never_as_a_prefix():
    # "Chat" as a prefix is what matched "ChatGPT"; within our own app it
    # would also match every "Chat - <channel>" pop-out.
    config, _ = _split(build_window_property_script(["Chat"], "keepAbove", True, display_name=APP))

    assert config["captions"] == [f"Chat — {APP}", "Chat"]
    assert config["captionPrefixes"] == [f"Chat — {APP}"]


def test_main_window_title_equal_to_the_app_name_gets_no_prefix_rule():
    config, _ = _split(build_window_property_script([APP], "keepAbove", False, display_name=APP))

    assert config["captions"] == [APP]
    assert config["captionPrefixes"] == []
    assert config["value"] is False


def test_property_and_value_are_passed_through():
    config, _ = _split(
        build_window_property_script(["Chat"], "skipCloseAnimation", True, display_name=APP)
    )

    assert config["property"] == "skipCloseAnimation"
    assert config["value"] is True


class _Window:
    def __init__(self, title: str, visible: bool = True) -> None:
        self._title = title
        self._visible = visible

    def windowTitle(self) -> str:  # noqa: N802
        return self._title

    def isVisible(self) -> bool:  # noqa: N802
        return self._visible


def test_keep_above_hands_kwin_a_script_that_cannot_be_injected(qapp, monkeypatch):
    loaded: list[str] = []

    def fake_qdbus6(args, **kwargs):
        if "org.kde.kwin.Scripting.loadScript" in args:
            path = args[args.index("org.kde.kwin.Scripting.loadScript") + 1]
            loaded.append(Path(path).read_text())
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(window_utils, "_qdbus6", fake_qdbus6)
    monkeypatch.setattr(window_utils, "IS_FLATPAK", False)

    window_utils.kwin_set_keep_above(
        [_Window(f"Chat - {HOSTILE}"), _Window("Hidden", visible=False)], True
    )

    assert len(loaded) == 1
    config, body = _split(loaded[0])
    assert any(caption.startswith(f"Chat - {HOSTILE}") for caption in config["captions"])
    assert not any("Hidden" in caption for caption in config["captions"])
    assert config["property"] == "keepAbove"
    assert "callDBus" not in body


# --- the script, run in the engine KWin runs it in -----------------------------------


def _run_in_js(qapp, script: str, windows: list[dict]) -> list[dict]:
    """Evaluate ``script`` in a QJSEngine against a fake KWin ``workspace``."""
    qml = pytest.importorskip("PySide6.QtQml")
    engine = qml.QJSEngine()
    setup = engine.evaluate(
        f"var WINDOWS = {json.dumps(windows)};"
        "var workspace = { windowList: function () { return WINDOWS; } };"
    )
    assert not setup.isError(), setup.toString()
    result = engine.evaluate(script)
    assert not result.isError(), result.toString()
    return json.loads(engine.evaluate("JSON.stringify(WINDOWS)").toString())


def _kwin_window(
    caption: str, resource_class: str = WAYLAND_APP_ID, desktop_file: str = ""
) -> dict:
    return {
        "caption": caption,
        "resourceClass": resource_class,
        "desktopFileName": desktop_file or resource_class,
        "keepAbove": False,
    }


def test_running_the_script_sets_keep_above_on_our_windows_only(qapp):
    windows = [
        _kwin_window(f"Chat — {APP}"),
        _kwin_window(f"Chat — {APP} <2>"),  # KWin's suffix for a duplicate caption
        _kwin_window("ChatGPT — Mozilla Firefox", resource_class="firefox"),
        _kwin_window(f"Chat — {APP}", resource_class="org.kde.konsole"),
        _kwin_window(f"Chat - somebody — {APP}"),
        _kwin_window(APP),
    ]
    script = build_window_property_script(["Chat"], "keepAbove", True, display_name=APP)

    after = _run_in_js(qapp, script, windows)

    assert [w["keepAbove"] for w in after] == [True, True, False, False, False, False]


def test_running_the_script_recognises_our_windows_on_x11(qapp):
    # On X11 KWin's resourceClass is WM_CLASS; the app id shows up as
    # desktopFileName instead.
    windows = [
        _kwin_window(APP, resource_class="livestream-list-qt", desktop_file=WAYLAND_APP_ID),
        _kwin_window(APP, resource_class="livestream-list-qt", desktop_file="something.else"),
    ]
    script = build_window_property_script([APP], "keepAbove", True, display_name=APP)

    after = _run_in_js(qapp, script, windows)

    assert [w["keepAbove"] for w in after] == [True, False]


def test_running_the_script_with_a_hostile_title_only_sets_the_property(qapp):
    title = f"Chat - {HOSTILE}"
    windows = [_kwin_window(f"{title} — {APP}"), _kwin_window("Other", resource_class="x")]
    script = build_window_property_script([title], "keepAbove", True, display_name=APP)

    # callDBus is not defined here: had the title become code, evaluating
    # the script would fail with a ReferenceError (or a syntax error).
    after = _run_in_js(qapp, script, windows)

    assert [w["keepAbove"] for w in after] == [True, False]


def test_running_the_script_can_clear_the_property_again(qapp):
    windows = [_kwin_window(APP)]
    windows[0]["keepAbove"] = True
    script = build_window_property_script([APP], "keepAbove", False, display_name=APP)

    after = _run_in_js(qapp, script, windows)

    assert after[0]["keepAbove"] is False


# --- tray ---------------------------------------------------------------------------


def test_tray_notifications_tick_follows_the_setting_when_the_menu_opens(qapp):
    # The setting also changes in Preferences and on import, neither of which
    # told the tray, so the tick went stale.
    state = {"enabled": True}
    tray = TrayIcon(
        None,
        on_open=lambda: None,
        on_quit=lambda: None,
        get_notifications_enabled=lambda: state["enabled"],
        set_notifications_enabled=lambda value: state.update(enabled=value),
    )
    assert tray._notifications_action.isChecked()

    state["enabled"] = False
    tray.contextMenu().aboutToShow.emit()

    assert not tray._notifications_action.isChecked()
