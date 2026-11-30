"""Logging in and importing follows: what the dialogs say for each outcome.

The dialogs are built offscreen against a stand-in application and their
result handlers are called directly, so no browser is opened, no thread is
started and nothing reaches Twitch, YouTube, Kick or Chaturbate.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import asyncio
import webbrowser
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication, QLabel

from livestream_list.chat.auth import kick_auth
from livestream_list.chat.auth.kick_auth import KickAuthFlow
from livestream_list.core import urls
from livestream_list.core.models import Channel, StreamPlatform
from livestream_list.core.settings import KickSettings, Settings
from livestream_list.gui.dialogs import chaturbate_import
from livestream_list.gui.dialogs.chaturbate_import import ChaturbateImportDialog, ImportFailedError
from livestream_list.gui.dialogs.import_follows import (
    ImportFollowsDialog,
    import_summary,
    login_failure_message,
)
from livestream_list.gui.dialogs.preferences.accounts_tab import kick_login_failure_message
from livestream_list.gui.dialogs.youtube_import import YouTubeImportDialog
from livestream_list.gui.theme import ThemeManager

# --- Messages (pure) -----------------------------------------------------------


@pytest.mark.parametrize(
    ("added", "total", "expected"),
    [
        (12, 42, "Added 12 new channels. 30 were already in your list."),
        (1, 1, "Added 1 new channel."),
        (3, 4, "Added 3 new channels. 1 was already in your list."),
        (5, 5, "Added 5 new channels."),
        (0, 30, "Nothing new to add: all 30 channels found are already in your list."),
        (0, 1, "Nothing new to add: the 1 channel found is already in your list."),
    ],
)
def test_import_summary_counts_new_and_existing(added: int, total: int, expected: str) -> None:
    assert import_summary(added, total) == expected


def test_login_failure_tells_a_timeout_from_a_denial() -> None:
    timed_out = login_failure_message("Kick", timed_out=True)
    denied = login_failure_message("Kick", timed_out=False)

    assert timed_out == "Kick login was not completed (timed out after 2 minutes). Try again."
    assert "denied" in denied and "timed out" not in denied


def test_login_failure_puts_the_plain_sentence_before_the_error_text() -> None:
    message = login_failure_message("Twitch", timed_out=False, error="[Errno 98] in use")

    assert message.startswith("Twitch login could not be completed.")
    assert message.endswith("([Errno 98] in use)")


def test_kick_failure_messages() -> None:
    assert "timed out after 2 minutes" in kick_login_failure_message("timed_out")
    denied = kick_login_failure_message("denied", "access_denied")
    assert "denied or rejected in the browser" in denied and "(access_denied)" in denied
    assert "did not accept" in kick_login_failure_message("rejected")


# --- Kick: why authenticate() returned False -----------------------------------


class _FakeOAuthServer:
    """Answers the wait at once, with whatever the test set up."""

    code: str | None = None
    callback_error: str | None = None

    def __init__(self, port: int = 0) -> None:
        self.redirect_uri = "http://localhost:65432/redirect"
        self.error = type(self).callback_error

    def generate_state(self) -> str:
        return "state"

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    async def wait_for_code(self, timeout: float = 300) -> str | None:
        return type(self).code


@pytest.fixture
def kick_flow(monkeypatch: pytest.MonkeyPatch) -> KickAuthFlow:
    monkeypatch.setattr(kick_auth, "OAuthServer", _FakeOAuthServer)
    monkeypatch.setattr(kick_auth.webbrowser, "open", lambda *_a, **_k: False)
    monkeypatch.setattr(webbrowser, "open", lambda *_a, **_k: False)
    _FakeOAuthServer.code = None
    _FakeOAuthServer.callback_error = None
    return KickAuthFlow(KickSettings())


def test_kick_login_that_gets_no_answer_is_a_timeout(kick_flow: KickAuthFlow) -> None:
    assert asyncio.run(kick_flow.authenticate(timeout=0.01)) is False

    assert kick_flow.failure == "timed_out"
    assert kick_flow.failure_detail == ""


def test_kick_login_denied_in_the_browser_is_not_a_timeout(kick_flow: KickAuthFlow) -> None:
    _FakeOAuthServer.callback_error = "The user denied the request"

    assert asyncio.run(kick_flow.authenticate(timeout=0.01)) is False

    assert kick_flow.failure == "denied"
    assert kick_flow.failure_detail == "The user denied the request"


def test_kick_code_that_is_not_exchanged_is_rejected(
    kick_flow: KickAuthFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeOAuthServer.code = "abc"

    async def no_exchange(*_args: Any) -> bool:
        return False

    monkeypatch.setattr(kick_flow, "_exchange_code", no_exchange)

    assert asyncio.run(kick_flow.authenticate(timeout=0.01)) is False
    assert kick_flow.failure == "rejected"


def test_kick_success_clears_an_earlier_failure(
    kick_flow: KickAuthFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    kick_flow.failure = "timed_out"
    _FakeOAuthServer.code = "abc"

    async def exchange(*_args: Any) -> bool:
        return True

    async def no_name() -> None:
        return None

    monkeypatch.setattr(kick_flow, "_exchange_code", exchange)
    monkeypatch.setattr(kick_flow, "_fetch_login_name", no_name)

    assert asyncio.run(kick_flow.authenticate(timeout=0.01)) is True
    assert kick_flow.failure == ""


# --- Dialogs -------------------------------------------------------------------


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


class FakeMonitor:
    def __init__(self, existing: set[str] | None = None) -> None:
        self.keys = set(existing or ())

    def add_channel_direct(self, channel: Channel) -> bool:
        if channel.unique_key in self.keys:
            return False
        self.keys.add(channel.unique_key)
        return True


@pytest.fixture
def app(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(webbrowser, "open", lambda *_a, **_k: False)
    monkeypatch.setattr(urls, "_open", lambda *_a, **_k: False)
    settings = Settings()
    ThemeManager.set_settings(settings)
    saved: list[str] = []
    fake = SimpleNamespace(
        settings=settings,
        monitor=FakeMonitor(),
        save_channels=lambda: saved.append("channels"),
        saved=saved,
    )
    yield fake
    for widget in QApplication.topLevelWidgets():
        widget.hide()
        widget.deleteLater()
    _delete_closed_widgets()
    ThemeManager._settings = None
    ThemeManager.invalidate_cache()


def _texts(dialog: Any) -> str:
    return " ".join(label.text() for label in dialog.findChildren(QLabel))


def _twitch(name: str) -> Channel:
    return Channel(name, StreamPlatform.TWITCH, display_name=name.title())


# Twitch login dialog (finding 7)


def test_logging_in_opens_a_login_dialog_not_an_import_dialog(app: Any) -> None:
    dialog = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)

    assert dialog.windowTitle() == "Log in to Twitch"
    assert "send chat messages, receive whispers" in _texts(dialog)
    assert dialog.login_btn.text() == "Log in with Twitch"
    assert dialog.stack.currentIndex() == 0


def test_after_login_the_import_is_offered_not_started(app: Any) -> None:
    dialog = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)
    app.settings.twitch.access_token = "t" * 30
    app.settings.twitch.login_name = "SomeViewer"

    dialog._on_login_complete(False, "")

    assert dialog.stack.currentWidget().isAncestorOf(dialog.ready_label)
    assert dialog.ready_label.text() == "Logged in as SomeViewer."
    assert dialog.ready_label.textFormat() == Qt.TextFormat.PlainText
    assert dialog.import_btn.text() == "Import Followed Channels"
    assert dialog.close_btn.isEnabled()
    assert dialog._added_count == 0  # nothing was imported by logging in


@pytest.mark.parametrize(
    ("timed_out", "error", "expected"),
    [
        (True, "", "timed out after 2 minutes"),
        (False, "", "denied in the browser"),
        (False, "[Errno 98] Address already in use", "([Errno 98] Address already in use)"),
    ],
)
def test_a_failed_login_says_why_on_the_login_page(
    app: Any, timed_out: bool, error: str, expected: str
) -> None:
    dialog = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)
    dialog.stack.setCurrentIndex(1)  # waiting for the browser

    dialog._on_login_complete(timed_out, error)

    assert dialog.stack.currentIndex() == 0
    assert expected in dialog.login_error_label.text()
    assert dialog.login_error_label.text().startswith("Twitch login")


def test_the_import_buttons_still_open_an_import_dialog(app: Any) -> None:
    app.settings.twitch.access_token = "t" * 30

    dialog = ImportFollowsDialog(None, app, StreamPlatform.TWITCH, start_import=True)

    assert dialog.windowTitle() == "Import Twitch Follows"


# Twitch import results (finding 16)


def test_twitch_import_counts_new_and_existing_channels(app: Any) -> None:
    app.monitor = FakeMonitor({"twitch:old1", "twitch:old2"})
    dialog = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)
    shown: list[str] = []
    original = dialog.import_detail.setText

    def record(text: str) -> None:
        shown.append(text)
        original(text)

    dialog.import_detail.setText = record  # type: ignore[method-assign]

    dialog._on_import_result([_twitch("old1"), _twitch("new1"), _twitch("old2"), _twitch("new2")])

    assert dialog.import_label.text() == "Added 2 new channels. 2 were already in your list."
    assert dialog._added_count == 2
    assert app.saved == ["channels"]
    # Only channels that really were added are announced as added.
    assert [text for text in shown if text] == ["Added: New1", "Added: New2"]
    assert dialog.close_btn.isEnabled()


def test_twitch_import_of_nothing_new_does_not_say_added_zero(app: Any) -> None:
    app.monitor = FakeMonitor({"twitch:a", "twitch:b"})
    dialog = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)

    dialog._on_import_result([_twitch("a"), _twitch("b")])

    assert dialog.import_label.text() == (
        "Nothing new to add: all 2 channels found are already in your list."
    )


def test_twitch_import_tells_no_follows_from_a_failure(app: Any) -> None:
    empty = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)
    empty._on_import_result([])
    assert empty.import_label.text().startswith("Twitch returned no followed channels.")

    refused = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)
    refused._on_import_result(PermissionError("Twitch authorization required"))
    assert refused.import_label.text().startswith("Twitch did not accept your login")
    assert "Preferences > Accounts" in refused.import_label.text()

    failed = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)
    failed._on_import_result(OSError("Network is unreachable"))
    assert (
        failed.import_label.text() == "Could not reach Twitch: Network is unreachable. Try again."
    )

    for dialog in (empty, refused, failed):
        assert "error occurred" not in dialog.import_label.text()
        assert dialog.close_btn.isEnabled()
        assert dialog._added_count == 0


# YouTube import results (finding 16)


def test_youtube_import_failure_starts_with_a_plain_sentence(app: Any) -> None:
    dialog = YouTubeImportDialog(None, app)

    dialog._on_import_complete(ValueError("YouTube API returned 401: <b>Unauthorized</b>"))

    text = dialog.done_label.text()
    assert text.startswith("Could not get your subscriptions from YouTube.")
    assert "Preferences > Accounts" in text
    assert "Details: YouTube API returned 401" in text
    # The reply from the network is shown as written, never rendered.
    assert dialog.done_label.textFormat() == Qt.TextFormat.PlainText
    assert dialog.close_btn.isEnabled()


def test_youtube_import_tells_no_subscriptions_from_all_filtered_out(app: Any) -> None:
    none_at_all = YouTubeImportDialog(None, app)
    none_at_all._on_import_complete([])
    assert none_at_all.done_label.text().startswith("YouTube returned no subscriptions")

    filtered = YouTubeImportDialog(None, app)
    filtered._fetched_count = 40
    filtered._on_import_complete([])
    assert filtered.done_label.text().startswith("None of your 40 subscriptions has livestreams")


def test_youtube_import_counts_new_existing_and_filtered(app: Any) -> None:
    app.monitor = FakeMonitor({"youtube:UCold"})
    dialog = YouTubeImportDialog(None, app)
    dialog._fetched_count = 10

    dialog._on_import_complete(
        [Channel("UCold", StreamPlatform.YOUTUBE), Channel("UCnew", StreamPlatform.YOUTUBE)]
    )

    assert dialog.done_label.text() == (
        "Added 1 new channel. 1 was already in your list.\n"
        "8 subscriptions without livestreams were left out."
    )
    assert dialog._added_count == 1


def test_youtube_import_without_a_login_says_where_to_log_in(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livestream_list.gui.chat import youtube_web_chat

    monkeypatch.setattr(youtube_web_chat, "get_youtube_cookie_string", lambda: "")
    dialog = YouTubeImportDialog(None, app)

    dialog._start_import()

    assert dialog.done_label.text().startswith("You are not logged in to YouTube.")
    assert "Preferences > Accounts" in dialog.done_label.text()
    assert dialog.close_btn.isEnabled()


# Chaturbate import results (finding 16)


@pytest.mark.parametrize("raw", [None, "", "not json"])
def test_chaturbate_bad_replies_map_to_one_sentence(app: Any, raw: object) -> None:
    dialog = ChaturbateImportDialog(None, app)

    dialog._on_api_data(raw)

    assert dialog.done_label.text() == (
        "Chaturbate did not return your follows. "
        "Check that you are still logged in (Preferences > Accounts)."
    )
    assert "API response" not in dialog.done_label.text()
    assert "JSON" not in dialog.done_label.text()
    assert dialog.close_btn.isEnabled()


def test_chaturbate_failures_are_written_for_the_user(app: Any) -> None:
    dialog = ChaturbateImportDialog(None, app)

    dialog._on_import_complete(ImportFailedError(chaturbate_import._NO_WEBENGINE))
    assert "Qt WebEngine component" in dialog.done_label.text()
    assert "QWebEngine not available" not in dialog.done_label.text()

    dialog._on_import_complete(RuntimeError("something internal"))
    assert dialog.done_label.text().startswith("Chaturbate did not return your follows.")
    assert "something internal" not in dialog.done_label.text()


def test_chaturbate_import_counts_new_and_existing(app: Any) -> None:
    app.monitor = FakeMonitor({"chaturbate:old"})
    dialog = ChaturbateImportDialog(None, app)

    dialog._on_api_data('{"online": ["old", "new1"], "offline": ["new2"], "total": 3}')

    assert dialog.done_label.text() == "Added 2 new channels. 1 was already in your list."
    assert dialog._added_count == 2


def test_chaturbate_empty_result_does_not_claim_there_are_no_follows(app: Any) -> None:
    dialog = ChaturbateImportDialog(None, app)

    dialog._on_api_data('{"online": [], "offline": [], "total": 0}')

    assert dialog.done_label.text().startswith("Chaturbate returned no followed rooms.")
    assert "still logged in" in dialog.done_label.text()


# Long results must be readable (the dialogs are small and the text wraps)


def _fits(dialog: Any) -> bool:
    QApplication.processEvents()
    return dialog.height() >= dialog.layout().totalHeightForWidth(dialog.width())


def test_a_long_result_makes_the_dialog_grow_instead_of_clipping(app: Any) -> None:
    twitch = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)
    twitch.show()
    twitch._on_import_result(PermissionError("Twitch authorization required"))
    assert _fits(twitch)

    youtube = YouTubeImportDialog(None, app)
    youtube.show()
    youtube._on_import_complete(ValueError("YouTube API returned 500: " + "x" * 400))
    assert _fits(youtube)

    chaturbate = ChaturbateImportDialog(None, app)
    chaturbate.show()
    chaturbate._on_api_data(None)
    assert _fits(chaturbate)


def test_the_progress_bar_is_only_shown_for_an_import_that_happened(app: Any) -> None:
    nothing = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)
    nothing.show()
    nothing._on_import_result([])
    assert nothing.import_progress.isHidden()

    imported = ImportFollowsDialog(None, app, StreamPlatform.TWITCH)
    imported.show()
    imported._on_import_result([_twitch("somebody")])
    assert not imported.import_progress.isHidden()
    assert imported.import_progress.value() == imported.import_progress.maximum() == 1
