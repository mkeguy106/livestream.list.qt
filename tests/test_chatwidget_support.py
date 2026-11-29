"""Shared fixtures and builders for the chat widget tests.

This module holds no tests of its own. The other ``test_chatwidget_*`` modules
import from it, because ``conftest.py`` is shared with the rest of the suite.

The widgets are driven offscreen. Every test gets a throwaway HOME and XDG
tree, so nothing here can read or write the developer's real settings, custom
dictionary or chat logs.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import pytest

from livestream_list.chat.models import ChatBadge, ChatMessage, ChatUser
from livestream_list.core.models import Channel, Livestream, StreamPlatform
from livestream_list.core.settings import BuiltinChatSettings

_app: Any = None


@pytest.fixture(scope="session")
def qapp() -> Any:
    """The one QApplication for the test session, on the offscreen platform."""
    global _app
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    if not isinstance(app, QApplication):
        pytest.skip("another test created a non-widget Qt application first")
    _app = app
    return app


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stop any test from opening a tab in the developer's real browser.

    Applies to every module that imports it. Link clicks and "open in
    browser" paths end in ``webbrowser.open``; a test that reaches one, on
    this code or on an older checkout, must not act on the desktop. Returns
    the URLs that would have been opened.
    """
    import webbrowser

    opened: list[str] = []

    def fake_open(url: str, *args: Any, **kwargs: Any) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(webbrowser, "open", fake_open)
    monkeypatch.setattr("livestream_list.core.urls._open", opened.append)
    return opened


@pytest.fixture
def chat_env(qapp: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A QApplication plus an isolated HOME/XDG tree."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))
    return qapp


def make_settings(**overrides: Any) -> BuiltinChatSettings:
    settings = BuiltinChatSettings()
    # Spellcheck needs a dictionary backend; tests that want it turn it on.
    settings.spellcheck_enabled = False
    settings.autocorrect_enabled = False
    for name, value in overrides.items():
        setattr(settings, name, value)
    return settings


def make_livestream(
    platform: StreamPlatform = StreamPlatform.TWITCH, title: str = "", live: bool = True
) -> Livestream:
    channel = Channel(channel_id="somechan", platform=platform, display_name="SomeChan")
    stream = Livestream(channel=channel)
    stream.live = live
    stream.title = title
    return stream


def make_widget(
    settings: BuiltinChatSettings | None = None,
    livestream: Livestream | None = None,
    authenticated: bool = True,
) -> Any:
    from livestream_list.gui.chat.chat_widget import ChatWidget

    stream = livestream or make_livestream()
    widget = ChatWidget(
        f"{stream.channel.platform.value}:{stream.channel.channel_id}",
        stream,
        settings or make_settings(),
        authenticated=authenticated,
    )
    widget.resize(450, 600)
    return widget


def make_message(
    text: str,
    msg_id: str = "",
    user_id: str = "u1",
    name: str = "alice",
    badges: list[str] | None = None,
    platform: StreamPlatform = StreamPlatform.TWITCH,
    **fields: Any,
) -> ChatMessage:
    user = ChatUser(
        id=user_id,
        name=name.lower(),
        display_name=name,
        platform=platform,
        badges=[ChatBadge(id=f"{b}/1", name=b, image_url="") for b in badges or []],
    )
    return ChatMessage(
        id=msg_id or f"m-{text}",
        user=user,
        text=text,
        timestamp=datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        platform=platform,
        **fields,
    )


def pump(app: Any, until: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Run the event loop until ``until()`` is true or ``timeout`` passes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if until():
            return True
        time.sleep(0.01)
    app.processEvents()
    return until()


def drain_deferred_deletes(app: Any) -> None:
    """Deliver pending ``deleteLater()`` calls, as returning to the event loop would."""
    from PySide6.QtCore import QCoreApplication, QEvent

    for _ in range(3):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
