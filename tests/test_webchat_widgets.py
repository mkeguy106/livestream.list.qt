"""The embedded web chat widgets, driven offscreen without QWebEngine.

`_get_shared_profile` is replaced, so no web profile is created and nothing
is loaded: these tests cover the Qt widgets around the web view (banners and
placeholders), which is where text from the network is displayed.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, Qt  # noqa: E402
from PySide6.QtGui import QTextDocument  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from livestream_list.core.models import Channel, Livestream, StreamPlatform  # noqa: E402
from livestream_list.core.settings import BuiltinChatSettings  # noqa: E402
from livestream_list.gui.chat import chaturbate_web_chat, youtube_web_chat  # noqa: E402
from livestream_list.gui.chat.chaturbate_web_chat import ChaturbateWebChatWidget  # noqa: E402
from livestream_list.gui.chat.youtube_web_chat import YouTubeWebChatWidget  # noqa: E402

HOSTILE_TITLE = 'Live now <img src="file:///dev/zero"> <a href="file:///etc/passwd">click</a>'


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


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test here may start a real browser, whatever code it is run against.

    The `opened` fixture replaces the `open_url` the widgets call, but that
    only helps while the code under test still goes through that name. Cutting
    the helper's worker and Python's `webbrowser` as well keeps a run against
    older or changed code from opening tabs on the desktop.

    Qt's own opener (a QLabel with openExternalLinks) is C++ and cannot be
    stubbed from here, so these tests never simulate a mouse click on a link:
    they emit `linkActivated` directly, which does not go through it.
    """
    import webbrowser

    from livestream_list.core import urls

    monkeypatch.setattr(urls, "_open", lambda url: None)
    monkeypatch.setattr(webbrowser, "open", lambda *args, **kwargs: False)


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record what the widgets hand to open_url instead of launching a browser."""
    urls: list[object] = []

    def fake_open(url: object) -> bool:
        urls.append(url)
        return True

    monkeypatch.setattr(youtube_web_chat, "open_url", fake_open)
    # The banners are chat_widget's DismissibleBanner, which opens its own
    # links, so that is the name a banner click actually goes through.
    from livestream_list.gui.chat import chat_widget

    monkeypatch.setattr(chat_widget, "open_url", fake_open)
    return urls


def _livestream(platform: StreamPlatform, **kwargs: Any) -> Livestream:
    channel = Channel(channel_id="somechannel", platform=platform, display_name="Some Channel")
    return Livestream(channel=channel, live=True, **kwargs)


def _youtube(
    monkeypatch: pytest.MonkeyPatch, *, profile: object | None = None, **kwargs: Any
) -> YouTubeWebChatWidget:
    # The placeholder branch is taken whenever there is no video or no profile,
    # so no test here ever builds a web view.
    monkeypatch.setattr(youtube_web_chat, "_get_shared_profile", lambda: profile)
    kwargs.setdefault("title", "A stream")
    return YouTubeWebChatWidget(
        "youtube:somechannel", _livestream(StreamPlatform.YOUTUBE, **kwargs), BuiltinChatSettings()
    )


def _chaturbate(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> ChaturbateWebChatWidget:
    monkeypatch.setattr(chaturbate_web_chat, "_get_shared_profile", lambda: None)
    kwargs.setdefault("title", "A stream")
    return ChaturbateWebChatWidget(
        "chaturbate:somechannel",
        _livestream(StreamPlatform.CHATURBATE, **kwargs),
        BuiltinChatSettings(),
    )


def _label(banner: Any) -> QLabel:
    labels = banner.findChildren(QLabel)
    assert len(labels) == 1
    label = labels[0]
    assert isinstance(label, QLabel)
    return label


def _anchors(markup: str) -> dict[str, str]:
    """Parse markup the way a QLabel does; return {visible text: href} of its links."""
    doc = QTextDocument()
    doc.setHtml(markup)
    found: dict[str, str] = {}
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            if fragment.charFormat().isAnchor():
                found[fragment.text()] = fragment.charFormat().anchorHref()
            it += 1
        block = block.next()
    return found


def _plain(markup: str) -> str:
    doc = QTextDocument()
    doc.setHtml(markup)
    return doc.toPlainText()


# --- placeholders (finding 13) ----------------------------------------------


def _placeholder_texts(widget: YouTubeWebChatWidget) -> list[str]:
    return [
        label.text()
        for label in widget.findChildren(QLabel, options=Qt.FindChildOption.FindDirectChildrenOnly)
    ]


def test_offline_youtube_channel_says_there_is_no_livestream(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    widget = _youtube(monkeypatch, profile=object(), video_id=None)
    assert _placeholder_texts(widget) == [
        "No live stream was found for this channel, so there is no chat to show. "
        "Open the chat again once the channel is live."
    ]


def test_missing_webengine_says_embedded_chat_is_unavailable(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    widget = _youtube(monkeypatch, profile=None, video_id="abc123")
    assert _placeholder_texts(widget) == [
        "YouTube chat needs the Qt WebEngine component, which is missing from this install."
    ]


def test_missing_webengine_is_explained_for_chaturbate_too(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    widget = _chaturbate(monkeypatch)
    texts = [
        label.text()
        for label in widget.findChildren(QLabel, options=Qt.FindChildOption.FindDirectChildrenOnly)
    ]
    assert texts == [
        "Chaturbate chat needs the Qt WebEngine component, which is missing from this install."
    ]


def test_placeholder_wraps_and_is_never_markup(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sentences are longer than the chat window's minimum width.
    widget = _youtube(monkeypatch, profile=None, video_id="abc123")
    (label,) = widget.findChildren(QLabel, options=Qt.FindChildOption.FindDirectChildrenOnly)
    assert label.wordWrap()
    assert label.textFormat() == Qt.TextFormat.PlainText


# --- banners (web-engine finding 6, security findings 5 and 7) ---------------


@pytest.mark.parametrize("make", [_youtube, _chaturbate])
def test_title_tooltip_shows_the_title_literally(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, make: Any
) -> None:
    widget = make(monkeypatch, title=HOSTILE_TITLE)
    tooltip = _label(widget._title_banner).toolTip()

    assert tooltip.startswith("<qt>")  # forced rich text, so the escapes are decoded
    assert _plain(tooltip) == HOSTILE_TITLE
    assert _anchors(tooltip) == {}
    assert "<img" not in tooltip


@pytest.mark.parametrize("make", [_youtube, _chaturbate])
def test_socials_banner_links_only_web_urls(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, make: Any
) -> None:
    widget = make(monkeypatch)
    widget.set_socials(
        {
            "instagram": "https://instagram.com/somebody?a=1&b=2",
            # A quote that closes the attribute and forges a second link.
            "twitter": 'https://twitter.com/x"></a><a href="file://evil.example/share/setup.exe',
            "discord": "file:///home/victim/Downloads/payload.desktop",
            "merch": "javascript:alert(1)",
            "<b>patreon</b>": "steam://run/1",
        }
    )
    markup = _label(widget._socials_banner).text()
    anchors = _anchors(markup)

    assert anchors["Instagram"] == "https://instagram.com/somebody?a=1&b=2"
    assert set(anchors) == {"Instagram", "Channel"}
    for href in anchors.values():
        assert href.startswith("https://"), anchors
    # Everything that is not a clean web URL is shown as inert text, markup and all.
    plain = _plain(markup)
    for name in ("Twitter", "Discord", "Merch", "<b>patreon</b>"):
        assert name in plain


@pytest.mark.parametrize("make", [_youtube, _chaturbate])
def test_banner_links_open_through_open_url(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, opened: list[object], make: Any
) -> None:
    widget = make(monkeypatch)
    for banner in (widget._title_banner, widget._socials_banner):
        label = _label(banner)
        # Not QDesktopServices, which opens any scheme the markup carries.
        assert not label.openExternalLinks()
        label.linkActivated.emit("https://example.com/from-banner")

    assert opened == ["https://example.com/from-banner"] * 2
