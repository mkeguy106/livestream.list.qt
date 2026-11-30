"""Chaturbate chat: what the user sees while the chat panel is being isolated.

The room page is loaded whole and a script then hides everything but the chat.
That can fail in several ways (the page did not load, the site showed a login
form or a Cloudflare check instead of the room, the script threw), and every
one of them has to end with the page uncovered, a notice saying what happened
and a way to reload: never with "Loading chat..." left up for good.

Driven offscreen with a fake page and view in place of QWebEngine.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QUrl  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from livestream_list.core.models import Channel, Livestream, StreamPlatform  # noqa: E402
from livestream_list.core.settings import BuiltinChatSettings  # noqa: E402
from livestream_list.gui.chat import chaturbate_web_chat  # noqa: E402
from livestream_list.gui.chat.chaturbate_web_chat import ChaturbateWebChatWidget  # noqa: E402

ROOM_URL = "https://chaturbate.com/somechannel"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        # An earlier test made a QGuiApplication; widgets need the real thing.
        app.shutdown()
        app = None
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


class _FakePage:
    """Stands in for the QWebEnginePage: records scripts, lets the test answer them."""

    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.callbacks: list[Any] = []
        self.rejected = False

    def runJavaScript(self, script: str, *args: Any) -> None:  # noqa: N802
        self.scripts.append(script)
        if args and callable(args[-1]):
            self.callbacks.append(args[-1])

    def take_rejected_navigation(self) -> bool:
        rejected, self.rejected = self.rejected, False
        return rejected

    def answer(self, result: object) -> None:
        self.callbacks.pop(0)(result)


class _FakeView:
    def __init__(self, url: str) -> None:
        self._url = QUrl(url)
        self.loaded: list[str] = []

    def url(self) -> Any:
        return self._url

    def setUrl(self, url: Any) -> None:  # noqa: N802
        self.loaded.append(url.toString())

    def focusProxy(self) -> None:  # noqa: N802
        return None


@pytest.fixture
def chat(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> ChaturbateWebChatWidget:
    """A Chaturbate widget whose web view and page are fakes, mid-load."""
    # No profile, so the widget builds no web view of its own.
    monkeypatch.setattr(chaturbate_web_chat, "_get_shared_profile", lambda: None)
    channel = Channel(
        channel_id="somechannel", platform=StreamPlatform.CHATURBATE, display_name="Some Channel"
    )
    widget = ChaturbateWebChatWidget(
        "chaturbate:somechannel",
        Livestream(channel=channel, live=True, title="A stream"),
        BuiltinChatSettings(),
    )
    widget._web_view = _FakeView(ROOM_URL)  # type: ignore[assignment]
    widget._chat_page = _FakePage()  # type: ignore[assignment]
    widget._isolation_timeout.start()
    return widget


def _page(widget: ChaturbateWebChatWidget) -> _FakePage:
    page = widget._chat_page
    assert isinstance(page, _FakePage)
    return page


def _load_and_reach_isolation(widget: ChaturbateWebChatWidget) -> None:
    """Page loaded, age gate answered, first isolation script sent."""
    widget._on_load_finished(True)
    _page(widget).answer("no_gate")
    assert widget._isolation_timer.isActive()
    widget._isolation_timer.stop()
    widget._try_isolate_chat()


def _cover_removed(widget: ChaturbateWebChatWidget) -> bool:
    return chaturbate_web_chat._REMOVE_COVER_JS in _page(widget).scripts


def _notice(widget: ChaturbateWebChatWidget) -> str | None:
    """The failure notice shown to the user, or None when it is hidden."""
    if widget._notice.isHidden():
        return None
    return widget._notice_label.text()


def test_successful_isolation_shows_chat_and_no_notice(chat: ChaturbateWebChatWidget) -> None:
    _load_and_reach_isolation(chat)
    _page(chat).answer(json.dumps({"status": "isolated", "selector": "#ChatTabContainer"}))

    assert _notice(chat) is None
    assert not chat._isolation_timeout.isActive()
    assert not chat._isolation_timer.isActive()


@pytest.mark.parametrize(
    "result",
    [
        json.dumps({"status": "error", "message": "TypeError: x is null"}),
        "this is not json",
        42,
        json.dumps(["not", "an", "object"]),
        json.dumps({"status": "something-new"}),
    ],
)
def test_a_failed_isolation_script_uncovers_the_page_and_offers_a_reload(
    chat: ChaturbateWebChatWidget, result: object
) -> None:
    _load_and_reach_isolation(chat)
    _page(chat).answer(result)

    assert _cover_removed(chat)
    assert _notice(chat) == chaturbate_web_chat._MSG_SETUP_FAILED
    assert not chat._reload_button.isHidden()
    assert not chat._isolation_timer.isActive()


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (json.dumps({"status": "not_found", "candidates": []}), "_MSG_CHAT_NOT_FOUND"),
        (None, "_MSG_SETUP_FAILED"),
    ],
)
def test_retries_run_out_into_a_notice_not_a_replaced_page(
    chat: ChaturbateWebChatWidget, result: object, message: str
) -> None:
    _load_and_reach_isolation(chat)
    for attempt in range(chaturbate_web_chat._MAX_ISOLATION_ATTEMPTS):
        assert _notice(chat) is None, f"gave up early, on attempt {attempt + 1}"
        _page(chat).answer(result)
        if chat._isolation_timer.isActive():
            chat._isolation_timer.stop()
            chat._try_isolate_chat()

    assert _notice(chat) == getattr(chaturbate_web_chat, message)
    assert _cover_removed(chat)
    # The page (a login form, a Cloudflare check) is left as it is for the user.
    assert chat._web_view.loaded == []  # type: ignore[union-attr]
    assert not any("setHtml" in script for script in _page(chat).scripts)
    assert _page(chat).callbacks == []


def test_a_failed_load_is_reported(chat: ChaturbateWebChatWidget) -> None:
    chat._on_load_finished(False)

    assert _notice(chat) == chaturbate_web_chat._MSG_LOAD_FAILED
    assert _cover_removed(chat)
    assert _page(chat).callbacks == []


def test_a_refused_link_is_not_a_failed_load(chat: ChaturbateWebChatWidget) -> None:
    """Qt reports a navigation the page refused as loadFinished(False)."""
    _load_and_reach_isolation(chat)
    _page(chat).answer(json.dumps({"status": "isolated"}))
    scripts_before = list(_page(chat).scripts)

    _page(chat).rejected = True
    chat._on_load_finished(False)

    assert _notice(chat) is None
    assert _page(chat).scripts == scripts_before


def test_timeout_uncovers_the_page_but_lets_isolation_finish(chat: ChaturbateWebChatWidget) -> None:
    _load_and_reach_isolation(chat)

    chat._on_isolation_timeout()
    assert _notice(chat) == chaturbate_web_chat._MSG_TIMEOUT
    assert _cover_removed(chat)

    # The script answer arrives late and succeeds: the notice goes away.
    _page(chat).answer(json.dumps({"status": "isolated"}))
    assert _notice(chat) is None


def test_results_from_an_earlier_load_are_ignored(chat: ChaturbateWebChatWidget) -> None:
    """A reload starts a new chain; the old one must not run or report."""
    chat._on_load_finished(True)
    stale_age_gate = _page(chat).callbacks.pop(0)

    _load_and_reach_isolation(chat)  # second load of the page
    stale_isolation = _page(chat).callbacks.pop(0)
    _load_and_reach_isolation(chat)  # third
    sent = len(_page(chat).scripts)

    stale_age_gate("clicked")
    stale_isolation(json.dumps({"status": "error", "message": "from the old document"}))

    assert not chat._isolation_timer.isActive()
    assert len(_page(chat).scripts) == sent
    assert _notice(chat) is None


def test_pending_retry_is_cancelled_by_a_new_load(chat: ChaturbateWebChatWidget) -> None:
    _load_and_reach_isolation(chat)
    _page(chat).answer(json.dumps({"status": "not_found"}))
    assert chat._isolation_timer.isActive()

    chat._on_load_finished(True)

    assert not chat._isolation_timer.isActive()
    assert chat._isolation_attempts == 0


def test_loads_of_other_pages_start_nothing(chat: ChaturbateWebChatWidget) -> None:
    for url in ("about:blank", "https://chaturbate.com.evil.example/somechannel"):
        chat._web_view = _FakeView(url)  # type: ignore[assignment]
        chat._on_load_finished(True)
        assert _page(chat).scripts == []


def test_reload_starts_over(chat: ChaturbateWebChatWidget) -> None:
    _load_and_reach_isolation(chat)
    _page(chat).answer(json.dumps({"status": "error", "message": "boom"}))
    assert _notice(chat) is not None

    chat._reload_button.click()

    assert _notice(chat) is None
    assert chat._web_view.loaded == [ROOM_URL]  # type: ignore[union-attr]
    assert chat._isolation_timeout.isActive()


def test_cleanup_stops_everything(chat: ChaturbateWebChatWidget) -> None:
    _load_and_reach_isolation(chat)
    pending = _page(chat).callbacks.pop(0)

    chat.cleanup()
    pending(json.dumps({"status": "error", "message": "late"}))

    assert not chat._isolation_timeout.isActive()
    assert not chat._isolation_timer.isActive()
    assert _notice(chat) is None


def test_cover_script_waits_for_the_root_element() -> None:
    # The script runs at DocumentCreation, when document.documentElement is
    # still null: appending to it there threw and the cover never appeared.
    # That it now shows, and goes away on every way out, was checked against
    # QtWebEngine with a local stand-in page; this keeps the wait from being
    # dropped again.
    script = chaturbate_web_chat._COVER_JS
    assert "document.documentElement.appendChild" not in script
    assert "if(!root)return false;" in script
    assert "MutationObserver" in script
