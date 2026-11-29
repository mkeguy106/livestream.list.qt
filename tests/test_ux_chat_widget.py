"""What a chat tab tells the user, and what it lets them do about it.

Not logged in, disconnected, gave up reconnecting, blocked someone: each of
these used to be a line of text with no way forward. These tests pin down
that the message is accurate and that the way forward is on screen.
"""

# ruff: noqa: F811
# (pytest fixtures imported from the shared support module are requested by name)

from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMenu, QSizePolicy
from test_chatwidget_support import (  # noqa: F401
    chat_env,
    make_livestream,
    make_message,
    make_settings,
    make_widget,
    no_real_browser,
    qapp,
)

from livestream_list.chat.models import ChatUser
from livestream_list.core.models import StreamPlatform
from livestream_list.gui.chat import chat_widget as chat_widget_mod
from livestream_list.gui.chat.chat_widget import LOGIN_LINK, ChatWidget
from livestream_list.gui.chat.user_popup import UserContextMenu
from livestream_list.gui.theme import get_theme

PAYLOAD = '<img src="file:///dev/zero"><a href="https://evil.example">x</a>'


def _plain(markup: str) -> str:
    """The text a rich-text label shows, without its markup."""
    from PySide6.QtGui import QTextDocument

    doc = QTextDocument()
    doc.setHtml(markup)
    return doc.toPlainText()


def _shown(widget: Any) -> bool:
    """Shown as far as the widget itself goes (its window need not be on screen)."""
    return not widget.isHidden()


def _dm_widget() -> ChatWidget:
    widget = ChatWidget(
        "twitch:__dm__bob",
        None,
        make_settings(),
        authenticated=False,
        is_dm=True,
        dm_partner_name="Bob",
        dm_partner_id="2",
    )
    widget.resize(450, 600)
    return widget


# --- not logged in ------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "name"),
    [
        (StreamPlatform.TWITCH, "Twitch"),
        (StreamPlatform.KICK, "Kick"),
        (StreamPlatform.YOUTUBE, "YouTube"),  # not "Youtube"
    ],
)
def test_not_logged_in_banner_names_the_platform_and_offers_login(
    chat_env: Any, platform: StreamPlatform, name: str
) -> None:
    widget = make_widget(livestream=make_livestream(platform), authenticated=False)

    banner = widget._auth_banner
    assert _shown(banner)
    assert _plain(banner.text()) == f"Not logged in — {name} chat is read-only. Log in..."
    assert f'href="{LOGIN_LINK}"' in banner.text()
    assert widget._input.placeholderText() == f"Log in to {name} to chat"
    assert not widget._input.isEnabled()


def test_login_link_asks_for_the_accounts_page(chat_env: Any, no_real_browser: list[str]) -> None:
    widget = make_widget(authenticated=False)
    asked: list[bool] = []
    widget.login_requested.connect(lambda: asked.append(True))

    widget._auth_banner.linkActivated.emit(LOGIN_LINK)

    assert asked == [True]
    assert no_real_browser == []  # an in-app link, never handed to a browser


def test_banner_ignores_any_other_link(chat_env: Any, no_real_browser: list[str]) -> None:
    widget = make_widget(authenticated=False)
    asked: list[bool] = []
    widget.login_requested.connect(lambda: asked.append(True))

    widget._auth_banner.linkActivated.emit("https://example.com/")

    assert asked == []
    assert no_real_browser == []


def test_login_link_is_readable_on_the_banner(chat_env: Any) -> None:
    # An unstyled link is drawn in the palette's blue: 2.1:1 on the dark banner.
    widget = make_widget(authenticated=False)
    widget.apply_theme()

    assert f"color: {get_theme().chat_banner_text}" in widget._auth_banner.text()


def test_logging_in_removes_the_banner(chat_env: Any) -> None:
    widget = make_widget(authenticated=False)

    widget.set_authenticated(True)

    assert not _shown(widget._auth_banner)
    assert widget._input.isEnabled()
    assert widget._input.placeholderText() == "Send a message..."


def test_whisper_tab_says_whispers_need_a_login(chat_env: Any) -> None:
    widget = _dm_widget()

    assert _plain(widget._auth_banner.text()) == (
        "Not logged in to Twitch — whispers cannot be sent or received. Log in..."
    )
    assert widget._input.placeholderText() == "Log in to Twitch to whisper"


def test_server_error_after_the_login_banner_is_still_shown_literally(chat_env: Any) -> None:
    widget = make_widget(authenticated=False)  # the banner now holds rich text

    widget.show_error(PAYLOAD)

    assert widget._auth_banner.textFormat() == Qt.TextFormat.PlainText
    assert widget._auth_banner.text() == PAYLOAD


def test_login_banner_comes_back_after_an_error(chat_env: Any) -> None:
    widget = make_widget(authenticated=False)
    widget.show_error("Twitch said no")

    widget.set_authenticated(False)

    assert widget._auth_banner.textFormat() == Qt.TextFormat.RichText
    assert _plain(widget._auth_banner.text()).endswith("Log in...")


def test_banner_links_take_the_banner_text_color(chat_env: Any) -> None:
    # Qt draws an unstyled link in the desktop's link blue: 2.1:1 on the dark banner.
    widget = make_widget()
    widget.apply_theme()
    color = get_theme().chat_banner_text

    widget.set_socials({"discord": "https://discord.gg/abc"})

    text = widget._socials_banner._label.text()
    assert f'<a href="https://discord.gg/abc" style="color: {color};">' in text


def test_banner_links_follow_a_theme_change(chat_env: Any) -> None:
    widget = make_widget()
    widget.set_socials({"discord": "https://discord.gg/abc"})

    widget._socials_banner.applyBannerStyle("#000000", "#abcdef")

    text = widget._socials_banner._label.text()
    assert text.count("color: #abcdef;") == text.count("<a href=") > 0


def test_a_link_with_its_own_style_keeps_it(chat_env: Any) -> None:
    widget = make_widget()
    widget._title_banner.applyBannerStyle("#000000", "#abcdef")

    widget._title_banner.setText('<a href="https://example.com/" style="color: #6db3f2;">x</a>')

    assert widget._title_banner._label.text().count("color:") == 1


def test_theme_change_restyles_the_login_banner(chat_env: Any, monkeypatch: Any) -> None:
    widget = make_widget(authenticated=False)
    theme = get_theme()
    recolored = type(theme)(**{**vars(theme), "chat_banner_text": "#123456"})
    monkeypatch.setattr(chat_widget_mod, "get_theme", lambda: recolored)

    widget.apply_theme()

    assert "color: #123456" in widget._auth_banner.text()
    assert "#123456" in widget._auth_banner.styleSheet()


# --- connection lost ------------------------------------------------------------


def _connected_widget_with_messages() -> ChatWidget:
    widget = make_widget()
    widget.show()
    widget.set_connected()
    widget.add_messages([make_message(f"line {i}", msg_id=f"m{i}") for i in range(5)])
    return widget


def test_reconnecting_shows_the_wait_and_a_way_to_skip_it(chat_env: Any) -> None:
    widget = _connected_widget_with_messages()
    asked: list[str] = []
    widget.reconnect_requested.connect(asked.append)

    widget.set_reconnecting(12.0)

    assert _shown(widget._connection_status)
    assert widget._connecting_label.text() == "Chat disconnected. Reconnecting in 12s…"
    assert _shown(widget._reconnect_button)
    assert widget._reconnect_button.text() == "Reconnect now"

    widget._reconnect_button.click()

    assert asked == [widget.channel_key]
    assert widget._connecting_label.text() == "Reconnecting…"
    assert not _shown(widget._reconnect_button)  # nothing left to skip
    assert not widget._reconnect_timer.isActive()
    widget.close()


def test_a_wait_of_about_a_second_is_not_shown_as_zero(chat_env: Any) -> None:
    widget = _connected_widget_with_messages()

    widget.set_reconnecting(0.93)  # the first backoff is 1s, give or take 10%

    assert widget._connecting_label.text() == "Chat disconnected. Reconnecting in 1s…"
    # No button for a wait that is over before anyone could click it
    assert not _shown(widget._reconnect_button)
    widget.close()


def test_countdown_ends_in_reconnecting_without_the_button(chat_env: Any) -> None:
    widget = _connected_widget_with_messages()
    widget.set_reconnecting(5.0)
    widget._reconnect_remaining = 1

    widget._reconnect_countdown_tick()

    assert widget._connecting_label.text() == "Reconnecting…"
    assert not _shown(widget._reconnect_button)
    widget.close()


def test_giving_up_says_what_to_do_and_offers_a_retry(chat_env: Any) -> None:
    widget = _connected_widget_with_messages()
    asked: list[str] = []
    widget.reconnect_requested.connect(asked.append)
    widget.set_reconnecting(30.0)

    widget.set_reconnect_failed()

    text = widget._connecting_label.text()
    assert "will not reconnect on its own" in text
    assert "Preferences > Accounts" in text
    assert _shown(widget._reconnect_button)
    assert widget._reconnect_button.text() == "Reconnect"
    assert not widget._reconnect_timer.isActive()

    widget._reconnect_button.click()

    assert asked == [widget.channel_key]
    assert widget._connecting_label.text() == "Connecting to chat..."
    assert not _shown(widget._reconnect_button)
    widget.close()


def test_connecting_again_clears_the_status(chat_env: Any) -> None:
    widget = _connected_widget_with_messages()
    widget.set_reconnect_failed()

    widget.set_connected()

    assert not _shown(widget._connection_status)
    widget.close()


def test_first_message_clears_the_status(chat_env: Any) -> None:
    widget = _connected_widget_with_messages()
    widget.set_reconnecting(12.0)

    widget.add_messages([make_message("back again", msg_id="new")])

    assert not _shown(widget._connection_status)
    widget.close()


def test_status_is_a_strip_under_the_messages_not_half_the_tab(chat_env: Any) -> None:
    widget = _connected_widget_with_messages()

    widget.set_reconnecting(12.0)
    chat_env.processEvents()

    # It used to take the same stretch as the message list, halving it.
    assert widget._connection_status.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Maximum
    assert widget._list_view.height() > 3 * widget._connection_status.height()
    widget.close()


def test_status_fills_the_tab_while_there_is_nothing_else_to_show(chat_env: Any) -> None:
    widget = make_widget()  # never connected: the message list is not shown yet
    widget.show()

    widget.set_reconnecting(12.0)
    chat_env.processEvents()

    assert widget._list_view.isHidden()
    assert widget._connection_status.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Expanding
    assert widget._connection_status.height() > widget.height() // 2
    widget.close()


def test_sending_while_disconnected_says_what_happened_and_what_to_do(chat_env: Any) -> None:
    widget = _connected_widget_with_messages()
    widget.set_disconnected()
    widget._input.setText("hello?")

    widget._on_send()

    assert widget._auth_banner.text() == (
        "Not connected — your message was not sent. "
        "It is still in the box; send it again once chat reconnects."
    )
    assert widget._input.text() == "hello?"
    widget.close()


# --- blocking -------------------------------------------------------------------


def _user(name: str = "Bobby", platform: StreamPlatform = StreamPlatform.TWITCH) -> ChatUser:
    return ChatUser(id="42", name=name.lower(), display_name=name, platform=platform)


def test_blocking_a_user_confirms_it_and_says_where_to_undo(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    widget = make_widget()
    saved: list[bool] = []
    monkeypatch.setattr(widget, "_save_settings", lambda: saved.append(True))
    menu = widget._make_user_menu(_user(), QMenu(widget))

    menu._block_user("twitch:42")

    assert _shown(widget._notice_label)
    assert widget._notice_label.text() == (
        "Blocked Bobby. New messages from them are hidden. "
        "To undo: Preferences > Chat > Blocked Users."
    )
    assert widget.settings.blocked_users == ["twitch:42"]
    assert saved == [True]  # kept if the app does not get to quit cleanly
    assert widget._notice_timer.isActive()  # the line goes away by itself


def test_unblocking_a_user_confirms_it(chat_env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    widget = make_widget(settings=make_settings(blocked_users=["twitch:42"]))
    monkeypatch.setattr(widget, "_save_settings", lambda: None)
    menu = widget._make_user_menu(_user(), QMenu(widget))

    menu._unblock_user("twitch:42")

    assert widget._notice_label.text() == "Unblocked Bobby."
    assert widget.settings.blocked_users == []


def test_block_confirmation_shows_a_hostile_name_literally(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    widget = make_widget()
    monkeypatch.setattr(widget, "_save_settings", lambda: None)
    menu = widget._make_user_menu(_user(PAYLOAD), QMenu(widget))

    menu._block_user("twitch:42")

    assert widget._notice_label.textFormat() == Qt.TextFormat.PlainText
    assert PAYLOAD in widget._notice_label.text()


def test_notice_hides_when_its_time_is_up(chat_env: Any) -> None:
    widget = make_widget()
    widget._show_notice("Blocked Bobby.")

    widget._notice_timer.timeout.emit()

    assert not _shown(widget._notice_label)


def test_user_menu_header_names_the_platform_properly(chat_env: Any) -> None:
    menu = UserContextMenu(_user("Somebody", StreamPlatform.YOUTUBE), make_settings())

    assert menu.actions()[0].text() == "Somebody (YouTube)"


# --- gear menu ------------------------------------------------------------------


def test_gear_menu_calls_the_dialog_preferences(chat_env: Any) -> None:
    widget = make_widget()
    opened: list[bool] = []
    widget.settings_clicked.connect(lambda: opened.append(True))

    menu = widget._build_settings_menu()
    labels = [action.text() for action in menu.actions() if not action.isSeparator()]

    assert "Show Name Colors" in labels
    assert labels[-1] == "Chat Preferences..."
    assert not [label for label in labels if "Settings" in label]

    menu.actions()[-1].trigger()

    assert opened == [True]
