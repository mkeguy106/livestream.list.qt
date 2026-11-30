"""The Add Channel dialog: what a pasted link is taken to be, and what an add reports.

Link detection is a pure function and is tested as one. The dialog itself is
driven offscreen against a stand-in application; the lookup worker is replaced
by one the test completes by hand, so nothing reaches the network.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import webbrowser
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QTabWidget

from livestream_list.core import urls
from livestream_list.core.models import Channel, StreamPlatform
from livestream_list.core.settings import Settings
from livestream_list.gui import app as app_module
from livestream_list.gui.dialogs.add_channel import (
    AddChannelDialog,
    ChannelLink,
    not_found_message,
    parse_channel_link,
)
from livestream_list.gui.theme import ThemeManager

# --- Link detection (pure) ---------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/live/abc123XYZ_-",
        "https://youtube.com/shorts/abc123",
        "https://youtu.be/dQw4w9WgXcQ",
        "youtu.be/dQw4w9WgXcQ?t=10",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
    ],
)
def test_a_youtube_video_link_is_not_a_channel(text: str) -> None:
    link = parse_channel_link(text)

    assert link is not None
    assert link.platform is StreamPlatform.YOUTUBE
    assert link.channel == ""  # used to be "@watch", "@live", "@shorts"
    assert link.problem.startswith("That is a video link.")
    assert "youtube.com/@name" in link.problem


@pytest.mark.parametrize(
    "text",
    ["https://www.youtube.com/playlist?list=PL123", "https://www.youtube.com/feed/subscriptions"],
)
def test_other_youtube_pages_are_not_channels(text: str) -> None:
    link = parse_channel_link(text)

    assert link is not None and link.channel == ""
    assert link.problem.startswith("That link is not a channel page.")


@pytest.mark.parametrize(
    ("text", "video"),
    [
        ("twitch.tv/directory/following", False),
        ("https://www.twitch.tv/settings/profile", False),
        ("https://www.twitch.tv/videos/123456789", True),
    ],
)
def test_twitch_site_pages_are_not_channels(text: str, video: bool) -> None:
    link = parse_channel_link(text)

    assert link is not None
    assert link.platform is StreamPlatform.TWITCH
    assert link.channel == ""  # used to be "directory", "settings", "videos"
    assert link.problem.startswith("That is a video link." if video else "That link is not")
    assert "twitch.tv/name" in link.problem


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://www.twitch.tv/shroud", ChannelLink(StreamPlatform.TWITCH, "shroud")),
        ("twitch.tv/shroud/videos", ChannelLink(StreamPlatform.TWITCH, "shroud")),
        (
            "https://www.youtube.com/@LinusTechTips",
            ChannelLink(StreamPlatform.YOUTUBE, "@LinusTechTips"),
        ),
        # A channel's own live tab is still that channel.
        ("https://www.youtube.com/@name/live", ChannelLink(StreamPlatform.YOUTUBE, "@name")),
        ("https://m.youtube.com/@some.name", ChannelLink(StreamPlatform.YOUTUBE, "@some.name")),
        ("youtube.com/c/SomeName", ChannelLink(StreamPlatform.YOUTUBE, "@SomeName")),
        (
            "https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw",
            ChannelLink(StreamPlatform.YOUTUBE, "UCXuqSBlHAE6Xw-yeJA0Tunw"),
        ),
        # Starts with "UC" but is a handle, not a channel id.
        ("https://www.youtube.com/UCLA", ChannelLink(StreamPlatform.YOUTUBE, "@UCLA")),
        ("https://kick.com/xqc", ChannelLink(StreamPlatform.KICK, "xqc")),
        ("https://chaturbate.com/someone/", ChannelLink(StreamPlatform.CHATURBATE, "someone")),
    ],
)
def test_channel_links_are_detected(text: str, expected: ChannelLink) -> None:
    assert parse_channel_link(text) == expected


@pytest.mark.parametrize("text", ["", "shroud", "@LinusTechTips", "  some_name  "])
def test_a_plain_name_is_not_a_link(text: str) -> None:
    assert parse_channel_link(text) is None


def test_not_found_names_the_platform_and_admits_it_may_be_the_network() -> None:
    message = not_found_message(StreamPlatform.YOUTUBE, "@nobody")

    assert "No YouTube channel named '@nobody' was found" in message
    assert "Youtube" not in message  # .title() spelling
    assert "unreachable" in message and "connection" in message


# --- The dialog ----------------------------------------------------------------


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


class FakeWorker:
    """Stands in for AsyncWorker: started by the dialog, finished by the test."""

    instances: list[FakeWorker] = []

    def __init__(self, coro_func: Any, monitor: Any = None, parent: Any = None) -> None:
        self.coro_func = coro_func
        self.started = False
        self.finished = SimpleNamespace(connect=self._on_finished)
        self.error = SimpleNamespace(connect=self._on_error)
        self._finished_cb: Any = None
        self._error_cb: Any = None
        FakeWorker.instances.append(self)

    def _on_finished(self, callback: Any) -> None:
        self._finished_cb = callback

    def _on_error(self, callback: Any) -> None:
        self._error_cb = callback

    def start(self) -> None:
        self.started = True

    def finish(self, result: object) -> None:
        self._finished_cb(result)

    def fail(self, message: str) -> None:
        self._error_cb(message)


class FakeMonitor:
    def __init__(self, channels: list[Channel] | None = None) -> None:
        self.channels = channels or []

    async def add_channel(self, channel_id: str, platform: StreamPlatform) -> None:
        raise AssertionError("the fake worker never runs the lookup")


class FakeMainWindow:
    def __init__(self) -> None:
        self.refreshes = 0

    def refresh_stream_list(self) -> None:
        self.refreshes += 1


@pytest.fixture
def dialog(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    # Nothing here may open a browser, whatever the code under test does.
    monkeypatch.setattr(webbrowser, "open", lambda *_a, **_k: False)
    monkeypatch.setattr(urls, "_open", lambda *_a, **_k: False)
    monkeypatch.setattr(app_module, "AsyncWorker", FakeWorker)
    FakeWorker.instances = []
    QApplication.clipboard().clear()

    settings = Settings()
    ThemeManager.set_settings(settings)
    app = SimpleNamespace(
        settings=settings,
        monitor=FakeMonitor(),
        main_window=FakeMainWindow(),
        chat_manager=None,
    )
    dlg = AddChannelDialog(None, app)  # type: ignore[arg-type]
    dlg.show()
    yield dlg
    dlg.hide()
    dlg.deleteLater()
    _delete_closed_widgets()
    ThemeManager._settings = None
    ThemeManager.invalidate_cache()


def test_tabs_and_placeholder_say_what_they_are(dialog: AddChannelDialog) -> None:
    tabs = dialog.findChild(QTabWidget)

    assert [tabs.tabText(i) for i in range(tabs.count())] == [
        "Add by name or link",
        "Import follows",
    ]
    assert dialog.channel_edit.placeholderText() == "Channel link or name (YouTube: @handle)"


def test_the_import_tab_says_where_each_import_lives(dialog: AddChannelDialog) -> None:
    from PySide6.QtWidgets import QLabel

    text = " ".join(label.text() for label in dialog.findChildren(QLabel))

    assert "Preferences > Accounts" in text  # YouTube and Chaturbate imports
    assert "Kick has no follow import" in text
    assert "can also be added manually" not in text  # the old, wrong note


def test_a_video_link_shows_why_and_cannot_be_added(dialog: AddChannelDialog) -> None:
    dialog.channel_edit.setText("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    assert dialog.hint_label.text().startswith("That is a video link.")
    assert "Detected" not in dialog.hint_label.text()
    assert not dialog.add_btn.isEnabled()

    dialog._on_add()  # Enter must not get around the disabled button
    assert FakeWorker.instances == []


def test_a_channel_link_is_detected_with_the_platform_spelled_properly(
    dialog: AddChannelDialog,
) -> None:
    dialog.channel_edit.setText("https://www.youtube.com/@LinusTechTips")

    assert dialog.hint_label.text() == "Detected: YouTube / @LinusTechTips"
    assert dialog.platform_combo.currentData() == StreamPlatform.YOUTUBE
    assert dialog.add_btn.isEnabled()


def test_clearing_a_video_link_lets_add_work_again(dialog: AddChannelDialog) -> None:
    dialog.channel_edit.setText("https://youtu.be/dQw4w9WgXcQ")
    dialog.channel_edit.setText("shroud")

    assert dialog.add_btn.isEnabled()
    assert dialog.hint_label.text() == ""


def test_adding_nothing_says_so_without_a_lookup(dialog: AddChannelDialog) -> None:
    dialog._on_add()

    assert dialog.result_label.text() == "Enter a channel link or name first."
    assert FakeWorker.instances == []


def test_the_button_says_checking_while_the_lookup_runs(dialog: AddChannelDialog) -> None:
    dialog.channel_edit.setText("shroud")
    dialog._on_add()

    [worker] = FakeWorker.instances
    assert worker.started
    assert dialog.add_btn.text() == "Checking..."
    assert not dialog.add_btn.isEnabled()
    assert not dialog.channel_edit.isEnabled()
    # The rest of the dialog stays usable; it used to grey out as a whole.
    assert dialog.isEnabled()

    dialog._on_add()  # a second Enter must not start a second lookup
    assert len(FakeWorker.instances) == 1


def test_enter_adds_every_time_not_only_the_first(dialog: AddChannelDialog) -> None:
    # The Add button stopped being the default once a lookup had disabled it,
    # so the second name typed and entered did nothing.
    # Active, so focus really moves between widgets as it does on a desktop:
    # that movement is what made the dialog drop its default button.
    dialog.activateWindow()
    assert QTest.qWaitForWindowActive(dialog, 2000)
    for index, name in enumerate(["one", "two", "three"]):
        assert dialog.focusWidget() is dialog.channel_edit
        QTest.keyClicks(dialog.channel_edit, name)
        QTest.keyClick(dialog.channel_edit, Qt.Key.Key_Return)

        assert len(FakeWorker.instances) == index + 1
        FakeWorker.instances[index].finish(Channel(name, StreamPlatform.TWITCH, display_name=name))
        assert dialog.add_btn.isDefault()

    assert dialog.isVisible()


@pytest.mark.parametrize("outcome", ["not found", "lookup failed"])
def test_typing_goes_back_into_the_field_after_a_failed_add(
    dialog: AddChannelDialog, outcome: str
) -> None:
    # Focus was left on Close, so the corrected name went nowhere and Space
    # closed the dialog.
    dialog.channel_edit.setFocus()
    QTest.keyClicks(dialog.channel_edit, "nobody")
    QTest.keyClick(dialog.channel_edit, Qt.Key.Key_Return)
    [worker] = FakeWorker.instances

    if outcome == "not found":
        worker.finish(None)
    else:
        worker.fail("timed out")

    # (focusWidget, not hasFocus: an offscreen window is never the active one)
    assert dialog.focusWidget() is dialog.channel_edit
    assert dialog.channel_edit.text() == "nobody"
    assert dialog.add_btn.isDefault()


def test_a_successful_add_keeps_the_dialog_open_and_says_what_was_added(
    dialog: AddChannelDialog,
) -> None:
    dialog.channel_edit.setText("shroud")
    dialog._on_add()
    FakeWorker.instances[0].finish(Channel("shroud", StreamPlatform.TWITCH, display_name="shroud"))

    assert dialog.isVisible()
    assert dialog.result_label.text().startswith("Added shroud.")
    assert dialog.channel_edit.text() == ""
    assert dialog.add_btn.text() == "Add Channel" and dialog.add_btn.isEnabled()
    assert dialog.channel_edit.isEnabled()
    assert dialog.app.main_window.refreshes == 1


def test_closing_after_an_add_reports_accepted_so_the_list_refreshes(
    dialog: AddChannelDialog,
) -> None:
    dialog.channel_edit.setText("shroud")
    dialog._on_add()
    FakeWorker.instances[0].finish(Channel("shroud", StreamPlatform.TWITCH))

    dialog._on_close()

    assert dialog.result() == QDialog.DialogCode.Accepted


def test_closing_without_adding_reports_rejected(dialog: AddChannelDialog) -> None:
    dialog._on_close()

    assert dialog.result() == QDialog.DialogCode.Rejected


def test_a_channel_already_in_the_list_is_reported_not_silently_accepted(
    dialog: AddChannelDialog,
) -> None:
    existing = Channel("shroud", StreamPlatform.TWITCH, display_name="shroud")
    dialog.app.monitor.channels = [existing]
    dialog.channel_edit.setText("Shroud")
    dialog._on_add()
    # The monitor hands back the entry it already has.
    FakeWorker.instances[0].finish(existing)

    assert dialog.result_label.text() == "shroud is already in your list."
    assert dialog.isVisible()
    assert dialog.app.main_window.refreshes == 0
    assert dialog.channel_edit.text() == "Shroud"  # left for the user to correct


def test_not_found_names_the_platform_that_was_searched(dialog: AddChannelDialog) -> None:
    dialog.channel_edit.setText("https://kick.com/nobodyatall")
    dialog._on_add()
    FakeWorker.instances[0].finish(None)

    text = dialog.result_label.text()
    assert "No Kick channel named 'nobodyatall' was found" in text
    assert "unreachable" in text
    assert dialog.isVisible()


def test_a_failed_lookup_puts_a_plain_sentence_before_the_error(
    dialog: AddChannelDialog,
) -> None:
    dialog.channel_edit.setText("shroud")
    dialog._on_add()
    FakeWorker.instances[0].fail("Cannot connect to host gql.twitch.tv:443")

    text = dialog.result_label.text()
    assert text.startswith("Could not add the channel because the Twitch lookup failed.")
    assert text.endswith("(Cannot connect to host gql.twitch.tv:443)")
    assert dialog.add_btn.isEnabled()


def test_a_name_from_the_network_is_never_shown_as_markup(dialog: AddChannelDialog) -> None:
    from PySide6.QtCore import Qt

    dialog.channel_edit.setText("someone")
    dialog._on_add()
    FakeWorker.instances[0].finish(
        Channel("someone", StreamPlatform.TWITCH, display_name='<img src="file:///dev/zero">')
    )

    assert dialog.result_label.textFormat() == Qt.TextFormat.PlainText
    assert "<img" in dialog.result_label.text()  # shown literally


def test_typing_clears_the_previous_result(dialog: AddChannelDialog) -> None:
    from PySide6.QtTest import QTest

    dialog._on_add()
    assert dialog.result_label.text()

    QTest.keyClicks(dialog.channel_edit, "x")

    assert dialog.result_label.text() == ""
