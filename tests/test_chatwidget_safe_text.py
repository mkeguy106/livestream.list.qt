"""Text written by strangers must reach labels and tooltips as text, not markup.

Qt labels and tooltips render anything that looks like HTML. An ``<img>`` with
a local ``src`` makes Qt read that file, which was a remote crash from a chat
message; an ``<a href>`` forges a link.
"""

# ruff: noqa: F811
# (pytest fixtures are imported by name and then requested by that same name)

from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtTest import QTest
from test_chatwidget_support import (  # noqa: F401
    chat_env,
    make_livestream,
    make_message,
    make_widget,
    no_real_browser,
    pump,
    qapp,
)

from livestream_list.chat.models import ChatBadge, ChatEmote
from livestream_list.core.models import StreamPlatform
from livestream_list.gui.chat import chat_widget as chat_widget_module
from livestream_list.gui.chat.chat_widget import (
    ConversationDialog,
    UserHistoryDialog,
    badge_tooltip,
    emote_tooltip,
    link_tooltip,
)
from livestream_list.gui.safe_text import plain_tooltip

PAYLOAD = '<img src="file:///dev/zero">'


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    urls: list[str] = []

    def fake_open(url: object) -> bool:
        urls.append(str(url))
        return True

    monkeypatch.setattr(chat_widget_module, "open_url", fake_open)
    return urls


# --- labels ----------------------------------------------------------------------


def test_hype_chat_banner_escapes_the_message(chat_env: Any) -> None:
    widget = make_widget()
    msg = make_message(
        PAYLOAD,
        name="<b>Rich</b>",
        is_hype_chat=True,
        hype_chat_amount="5.00",
        hype_chat_currency="<i>USD</i>",
    )
    widget.add_messages([msg])
    text = widget._hype_label.text()
    assert "&lt;img" in text
    assert "<img" not in text and "<i>" not in text and "<b>Rich" not in text


def test_title_tooltip_is_plain(chat_env: Any) -> None:
    widget = make_widget(livestream=make_livestream(title=PAYLOAD))
    assert widget._title_banner._label.toolTip() == plain_tooltip(PAYLOAD)
    assert "<img" not in widget._title_banner._label.text()


def test_category_link_in_the_title_is_escaped(chat_env: Any) -> None:
    stream = make_livestream(title="Playing")
    stream.game = "Some Game"
    stream.game_slug = 'x"><img src="file:///dev/zero'
    widget = make_widget(livestream=stream)
    assert "<img" not in widget._title_banner._label.text()


@pytest.mark.parametrize(
    "label",
    ["_raid_label", "_reply_label", "_auth_banner", "_restriction_label"],
)
def test_labels_showing_remote_text_are_plain_text(chat_env: Any, label: str) -> None:
    widget = make_widget(livestream=make_livestream(StreamPlatform.YOUTUBE))
    hostile = make_message("hi", name=PAYLOAD, raid_viewer_count=5)
    widget.show_raid_banner(hostile)
    widget._start_reply(hostile)
    widget.show_error(f"Cannot send: {PAYLOAD}. Use browser")
    assert getattr(widget, label).textFormat() == Qt.TextFormat.PlainText
    widget.show_error(PAYLOAD)
    assert widget._auth_banner.textFormat() == Qt.TextFormat.PlainText
    assert widget._auth_banner.text() == PAYLOAD


def test_dialog_headers_are_plain_text(chat_env: Any) -> None:
    widget = make_widget()
    hostile = make_message("hi", name=PAYLOAD)
    history = UserHistoryDialog(hostile.user, [hostile], widget.settings, None, parent=widget)
    assert history._header.textFormat() == Qt.TextFormat.PlainText
    history.add_messages([make_message("again", msg_id="m2", name=PAYLOAD)])
    assert history._header.textFormat() == Qt.TextFormat.PlainText

    convo = ConversationDialog(PAYLOAD, "bob", [], widget.settings, None, parent=widget)
    assert convo._header.textFormat() == Qt.TextFormat.PlainText


# --- socials banner ---------------------------------------------------------------


def test_socials_banner_only_links_web_urls(chat_env: Any) -> None:
    widget = make_widget()
    widget.set_socials(
        {
            "discord": "https://discord.gg/abc",
            "twitter": "file:///home/victim/payload.desktop",
            "merch": "javascript:alert(1)",
        }
    )
    text = widget._socials_banner._label.text()
    assert 'href="https://discord.gg/abc"' in text
    assert "file:" not in text and "javascript:" not in text
    assert "Twitter" not in text and "Merch" not in text


def test_socials_banner_escapes_urls_and_names(chat_env: Any) -> None:
    widget = make_widget()
    widget.set_socials(
        {
            "twitter": 'https://x.com/a"><img src="file:///dev/zero"><a href="file:///etc/passwd',
            PAYLOAD: "https://example.com/",
        }
    )
    text = widget._socials_banner._label.text()
    assert "<img" not in text
    assert "file:///etc/passwd" not in text


def test_socials_links_open_through_the_url_helper(chat_env: Any, opened: list[str]) -> None:
    widget = make_widget()
    widget.set_socials({"discord": "https://discord.gg/abc"})
    label = widget._socials_banner._label
    # Qt must not open links itself: that path accepts any scheme.
    assert not label.openExternalLinks()
    label.linkActivated.emit("https://discord.gg/abc")
    label.linkActivated.emit("file:///etc/passwd")
    assert opened == ["https://discord.gg/abc", "file:///etc/passwd"]  # helper refuses the 2nd


def test_sub_anniversary_link_is_escaped_and_not_opened_by_qt(
    chat_env: Any, opened: list[str]
) -> None:
    widget = make_widget()
    widget.set_sub_anniversary(
        {"months": '3<img src="x">', "channel_login": 'a"><img src="x', "renews_at": "soon"}
    )
    label = widget._sub_anniversary_label
    assert "<img" not in label.text()
    assert not label.openExternalLinks()

    widget.set_sub_anniversary({"months": 3, "channel_login": "somechan", "renews_at": "later"})
    assert 'href="https://twitch.tv/somechan"' in label.text()
    label.linkActivated.emit("https://twitch.tv/somechan")
    assert opened == ["https://twitch.tv/somechan"]


# --- tooltips ---------------------------------------------------------------------


def test_emote_tooltip_shows_a_hostile_name_literally() -> None:
    # Kick emote names come straight out of message text.
    emote = ChatEmote(id="1", name=PAYLOAD, url_template="", provider="kick")
    assert emote_tooltip(emote) == plain_tooltip(f"{PAYLOAD}\n(Kick)")


def test_badge_tooltip_is_plain() -> None:
    badge = ChatBadge(id="b/1", name="b", image_url="", title=PAYLOAD)
    assert badge_tooltip(badge) == plain_tooltip(PAYLOAD)
    assert badge_tooltip(ChatBadge(id="b/1", name="vip", image_url="")) == plain_tooltip("vip")


def test_link_tooltip_shows_a_hostile_page_title_literally() -> None:
    assert link_tooltip("evil.example", PAYLOAD) == plain_tooltip(f"{PAYLOAD}\nevil.example")
    assert link_tooltip("example.com", None) == plain_tooltip("example.com\nLoading...")
    assert link_tooltip("example.com", "") == plain_tooltip("example.com")
    assert "<img" not in link_tooltip(PAYLOAD, PAYLOAD)


# --- clicks ------------------------------------------------------------------------


def _click_first_row(widget: Any) -> None:
    index = widget._model.index(0, 0)
    rect = widget._list_view.visualRect(index)
    QTest.mouseClick(widget._list_view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())


def _shown_widget_with(chat_env: Any, message: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    widget = make_widget()
    widget.set_connected()
    widget.show()
    widget.add_messages([message])
    chat_env.processEvents()
    delegate = widget._delegate
    monkeypatch.setattr(delegate, "_get_username_rect", lambda option, msg: QRect())
    monkeypatch.setattr(
        delegate, "_get_url_at_position", lambda pos, option, msg: "https://evil.example/login"
    )
    monkeypatch.setattr(delegate, "_get_mention_at_position", lambda pos, option, msg: "bob")
    return widget


def test_clicking_a_link_opens_it_off_the_gui_thread(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch, opened: list[str]
) -> None:
    widget = _shown_widget_with(
        chat_env, make_message("see https://evil.example/login"), monkeypatch
    )
    _click_first_row(widget)
    assert opened == ["https://evil.example/login"]


def test_link_click_goes_through_the_shared_url_helper(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch, no_real_browser: list[str]
) -> None:
    # Nothing patched in the widget here: the click runs the real open_url(),
    # which hands the URL to the browser on its own thread. The browser launch
    # itself is the only thing replaced (see no_real_browser).
    widget = _shown_widget_with(
        chat_env, make_message("see https://evil.example/login"), monkeypatch
    )
    _click_first_row(widget)
    assert pump(chat_env, lambda: bool(no_real_browser))
    assert no_real_browser == ["https://evil.example/login"]


def test_links_in_a_moderated_message_do_not_open(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch, opened: list[str]
) -> None:
    message = make_message("free skins https://evil.example/login now")
    message.is_moderated = True
    widget = _shown_widget_with(chat_env, message, monkeypatch)
    conversations: list[tuple[str, str]] = []
    monkeypatch.setattr(widget, "_show_conversation", lambda a, b: conversations.append((a, b)))

    _click_first_row(widget)

    assert opened == []
    assert conversations == []


def test_links_in_a_moderated_message_do_not_open_in_dialogs(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch, opened: list[str]
) -> None:
    widget = make_widget()
    message = make_message("free skins https://evil.example/login now")
    dialog = UserHistoryDialog(message.user, [message], widget.settings, None, parent=widget)
    dialog.show()
    chat_env.processEvents()
    monkeypatch.setattr(
        dialog._delegate,
        "_get_url_at_position",
        lambda pos, option, msg: "https://evil.example/login",
    )
    _click_first_row(dialog)
    assert opened == ["https://evil.example/login"]

    message.is_moderated = True
    _click_first_row(dialog)
    assert opened == ["https://evil.example/login"]
