"""Closing a chat tab, banners, disk history and other widget-level behaviour."""

# ruff: noqa: F811
# (pytest fixtures are imported by name and then requested by that same name)

from __future__ import annotations

import asyncio
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QPoint
from test_chatwidget_support import (  # noqa: F401
    chat_env,
    drain_deferred_deletes,
    make_livestream,
    make_message,
    make_settings,
    make_widget,
    no_real_browser,
    pump,
    qapp,
)

from livestream_list.gui.chat.chat_widget import ClickableTitleLabel
from livestream_list.gui.chat.user_card import UserCardFetchWorker

# --- closing a tab while a user-card fetch is running ----------------------------


class _SlowTwitchLookup:
    """Replaces the user-card network calls with ones the test releases by hand."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release = threading.Event()
        self.finished = threading.Event()

        async def user_info(login: str, channel_login: str = "") -> dict[str, object]:
            while not self.release.is_set():
                await asyncio.sleep(0.01)
            self.finished.set()
            return {"created_at": "", "description": "a bio", "follower_count": 3}

        async def pronouns(login: str) -> str:
            return ""

        monkeypatch.setattr(UserCardFetchWorker, "fetch_twitch_user_info", staticmethod(user_info))
        monkeypatch.setattr(UserCardFetchWorker, "fetch_pronouns", staticmethod(pronouns))


@pytest.fixture
def slot_errors(monkeypatch: pytest.MonkeyPatch) -> list[BaseException]:
    """Exceptions raised inside Qt slots; PySide reports them here instead of raising."""
    errors: list[BaseException] = []
    monkeypatch.setattr(sys, "excepthook", lambda kind, value, tb: errors.append(value))
    return errors


def test_closing_a_tab_during_a_user_card_fetch_is_harmless(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch, slot_errors: list[BaseException]
) -> None:
    """Used to abort the process: the fetch thread was a child of the widget."""
    lookup = _SlowTwitchLookup(monkeypatch)
    widget = make_widget()
    widget.show()
    user = make_message("hi", name="Alice").user
    widget._show_user_card(user, QPoint(10, 10))

    started = time.monotonic()
    widget.cleanup()  # what ChatWindow does when the tab closes
    widget.deleteLater()
    drain_deferred_deletes(chat_env)
    assert time.monotonic() - started < 1  # closing does not wait for the fetch

    lookup.release.set()
    assert lookup.finished.wait(5)
    pump(chat_env, lambda: False, timeout=0.3)  # the late result goes nowhere
    assert slot_errors == []


def test_closing_a_tab_without_cleanup_is_harmless_too(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch, slot_errors: list[BaseException]
) -> None:
    # DM tabs and application shutdown destroy the widget without calling cleanup().
    lookup = _SlowTwitchLookup(monkeypatch)
    widget = make_widget()
    widget.show()
    widget._show_user_card(make_message("hi", name="Alice").user, QPoint(10, 10))
    widget.deleteLater()
    drain_deferred_deletes(chat_env)
    lookup.release.set()
    assert lookup.finished.wait(5)
    pump(chat_env, lambda: False, timeout=0.3)
    assert slot_errors == []


def test_user_card_result_for_a_deleted_card_is_dropped(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch, slot_errors: list[BaseException]
) -> None:
    lookup = _SlowTwitchLookup(monkeypatch)
    widget = make_widget()
    widget.show()
    widget._show_user_card(make_message("hi", name="Alice").user, QPoint(10, 10))
    card = widget._active_user_card
    card.deleteLater()
    drain_deferred_deletes(chat_env)

    lookup.release.set()
    assert lookup.finished.wait(5)
    assert pump(chat_env, lambda: widget._background.pending_count() == 0)
    assert slot_errors == []


def test_user_card_result_reaches_a_live_card(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch, slot_errors: list[BaseException]
) -> None:
    lookup = _SlowTwitchLookup(monkeypatch)
    widget = make_widget()
    widget.show()
    widget._show_user_card(make_message("hi", name="Alice").user, QPoint(10, 10))
    card = widget._active_user_card
    seen: list[str] = []
    monkeypatch.setattr(card, "update_bio", seen.append)
    lookup.release.set()
    assert pump(chat_env, lambda: bool(seen))
    assert seen == ["a bio"]
    assert slot_errors == []


def test_cleanup_stops_timers_and_can_run_twice(chat_env: Any) -> None:
    widget = make_widget()
    widget._title_refresh_timer.start()
    widget._slow_mode_timer.start()
    widget.set_reconnecting(5.0)
    widget.cleanup()
    widget.cleanup()
    assert not widget._title_refresh_timer.isActive()
    assert not widget._slow_mode_timer.isActive()
    assert not widget._reconnect_timer.isActive()


# --- banners ------------------------------------------------------------------------


def test_dismissed_banners_stay_dismissed_when_other_settings_change(chat_env: Any) -> None:
    # ChatWindow calls update_banner_settings() on every widget for every
    # toggle, which used to bring dismissed banners back in all tabs.
    widget = make_widget(livestream=make_livestream(title="A stream"))
    widget.show()
    widget.set_socials({"discord": "https://discord.gg/abc"})
    assert widget._title_banner.isVisible() and widget._socials_banner.isVisible()

    widget._title_banner._on_dismiss()
    widget._socials_banner._on_dismiss()
    widget.settings.show_timestamps = not widget.settings.show_timestamps
    widget.update_banner_settings()

    assert not widget._title_banner.isVisible()
    assert not widget._socials_banner.isVisible()


def test_turning_a_banner_setting_back_on_brings_it_back(chat_env: Any) -> None:
    widget = make_widget(livestream=make_livestream(title="A stream"))
    widget.show()
    widget.set_socials({"discord": "https://discord.gg/abc"})
    widget._title_banner._on_dismiss()
    widget._socials_banner._on_dismiss()

    widget._toggle_title_banner(False)
    widget._toggle_title_banner(True)
    assert widget._title_banner.isVisible()
    assert not widget._socials_banner.isVisible()  # only the one that was re-enabled

    widget._toggle_socials_banner(False)
    widget._toggle_socials_banner(True)
    assert widget._socials_banner.isVisible()


def test_banner_setting_re_enabled_from_another_tab_brings_it_back(chat_env: Any) -> None:
    # The settings object is shared; another tab's gear menu or Preferences
    # flips it and ChatWindow then calls update_banner_settings() here.
    widget = make_widget(livestream=make_livestream(title="A stream"))
    widget.show()
    widget._title_banner._on_dismiss()
    widget.settings.show_stream_title = False
    widget.update_banner_settings()
    widget.settings.show_stream_title = True
    widget.update_banner_settings()
    assert widget._title_banner.isVisible()


# --- disk history ---------------------------------------------------------------------


def _log_writer(messages: list[Any]) -> Any:
    return SimpleNamespace(
        settings=SimpleNamespace(enabled=True, load_history_on_open=True, history_lines=1000),
        load_recent_history=lambda channel_key, lines: list(messages),
    )


def test_blocked_users_do_not_come_back_through_disk_history(chat_env: Any) -> None:
    settings = make_settings(blocked_users=["twitch:troll"])
    widget = make_widget(settings)
    widget.load_disk_history(
        _log_writer(
            [
                make_message("nice stream", msg_id="a", user_id="u1", name="Alice"),
                make_message("spam", msg_id="b", user_id="troll", name="Troll"),
            ]
        )
    )
    assert [m.text for m in widget.get_all_messages()] == ["nice stream"]


def test_disk_history_seeds_mention_completion(chat_env: Any) -> None:
    widget = make_widget()
    widget.load_disk_history(_log_writer([make_message("hi", user_id="u1", name="Alice")]))
    assert "alice" in widget._mention_completer._usernames


def test_disk_history_longer_than_the_scrollback_loads(chat_env: Any) -> None:
    widget = make_widget(make_settings(max_messages=100))
    history = [make_message(f"line{i}", msg_id=f"h{i}") for i in range(250)]
    widget.load_disk_history(_log_writer(history))
    texts = [m.text for m in widget.get_all_messages()]
    assert len(texts) == 100 and texts[-1] == "line249"


# --- smaller things ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "toggle", ["_toggle_timestamps", "_toggle_badges", "_toggle_emotes", "_toggle_name_colors"]
)
def test_gear_menu_toggles_relayout_the_rows(
    chat_env: Any, monkeypatch: pytest.MonkeyPatch, toggle: str
) -> None:
    # Row heights are cached per message; without invalidating, text is
    # painted with the new setting into rows sized for the old one.
    widget = make_widget()
    calls: list[int] = []
    monkeypatch.setattr(widget._delegate, "invalidate_size_cache", lambda: calls.append(1))
    getattr(widget, toggle)(True)
    assert calls


def test_reply_is_not_offered_on_our_own_local_echo(chat_env: Any) -> None:
    # The echo's id is made up locally; Twitch never issued it, so a reply
    # that names it as parent is rejected.
    widget = make_widget()
    assert widget._can_reply_to(make_message("hi", user_id="u1"))
    assert not widget._can_reply_to(make_message("mine", user_id="self"))
    assert not widget._can_reply_to(make_message("sub!", user_id="u1", is_system=True))
    widget.set_authenticated(False)
    assert not widget._can_reply_to(make_message("hi", user_id="u1"))


def test_title_hit_test_uses_the_label_font(chat_env: Any) -> None:
    # The fallback hit test laid the text out in the default font, so clicks
    # landed on a neighbouring !command.
    label = ClickableTitleLabel()
    label.setStyleSheet("QLabel { font-size: 23px; }")
    label.setText('one <a href="cmd:!a">!a</a> two <a href="cmd:!b">!b</a>')
    label.resize(300, 60)
    label.show()
    chat_env.processEvents()
    assert label._hit_test_document().defaultFont() == label.font()
