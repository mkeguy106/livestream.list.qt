"""Signing in and out on the Accounts tab.

The handlers are called on stand-in objects, so no Preferences dialog, web
profile, keyring or network is involved: what is checked is which credentials
a logout clears, that a live session is dropped, and what counts as a
finished Chaturbate sign-in.
"""

from __future__ import annotations

import logging
import threading
import urllib.error
import urllib.parse
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QUrl

from livestream_list.api.twitch import DEFAULT_CLIENT_ID
from livestream_list.gui.chat import chaturbate_web_chat, youtube_web_chat
from livestream_list.gui.dialogs.preferences import accounts_tab
from livestream_list.gui.dialogs.preferences.accounts_tab import (
    AccountsTab,
    _ChaturbateLoginWindow,
    _revoke_twitch_token,
    chaturbate_login_complete,
)

TOKEN = "abcdefghij0123456789abcdefghij"


class _Recorder:
    """Callable that remembers its calls, in order, in a shared log."""

    def __init__(self, log: list[Any], name: str) -> None:
        self._log = log
        self._name = name

    def __call__(self, *args: Any) -> None:
        self._log.append((self._name, *args))


class _FakeLabel:
    def __init__(self) -> None:
        self.text = ""
        self.visible: bool | None = None

    def setText(self, text: str) -> None:  # noqa: N802
        self.text = text

    def setStyleSheet(self, _style: str) -> None:  # noqa: N802
        pass

    def setVisible(self, visible: bool) -> None:  # noqa: N802
        self.visible = visible


def _tab(log: list[Any], **settings: Any) -> Any:
    """A stand-in for AccountsTab carrying only what the handlers touch."""
    app = SimpleNamespace(
        settings=SimpleNamespace(**settings),
        save_settings=_Recorder(log, "save"),
        chat_manager=SimpleNamespace(reconnect_twitch=_Recorder(log, "reconnect_twitch")),
    )
    return SimpleNamespace(
        app=app,
        _update_twitch_status=_Recorder(log, "update_twitch_status"),
        _update_account_buttons=_Recorder(log, "update_account_buttons"),
        _update_yt_status=_Recorder(log, "update_yt_status"),
    )


# --- Twitch logout (finding 7) ----------------------------------------------


class _Revocations(list[tuple[str, str, bool]]):
    """Recorded revocations, with a way to wait for the worker thread."""

    def __init__(self) -> None:
        super().__init__()
        self._done = threading.Event()

    def record(self, entry: tuple[str, str, bool]) -> None:
        self.append(entry)
        self._done.set()

    def wait(self, timeout: float) -> bool:
        return self._done.wait(timeout)


@pytest.fixture
def revoked(monkeypatch: pytest.MonkeyPatch) -> _Revocations:
    """Replace the network call; record (client_id, token, ran off the calling thread).

    Every test that logs out of Twitch uses this, so none of them can send a
    request to Twitch.
    """
    calls = _Revocations()
    caller = threading.current_thread()

    def fake_revoke(client_id: str, token: str) -> None:
        calls.record((client_id, token, threading.current_thread() is not caller))

    monkeypatch.setattr(accounts_tab, "_revoke_twitch_token", fake_revoke)
    return calls


def _twitch_settings(**overrides: str) -> SimpleNamespace:
    values = {
        "client_id": "",
        "access_token": TOKEN,
        "refresh_token": "refresh-me",
        "login_name": "somebody",
        "browser_auth_token": "b" * 30,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_twitch_logout_clears_every_credential(revoked: Any) -> None:
    log: list[Any] = []
    tab = _tab(log, twitch=_twitch_settings())

    AccountsTab._on_twitch_logout(tab)

    twitch = tab.app.settings.twitch
    assert twitch.access_token == ""
    assert twitch.refresh_token == ""  # used to survive: the line clearing it was a typo
    assert twitch.browser_auth_token == ""
    assert twitch.login_name == ""
    assert ("save",) in log


def test_twitch_logout_drops_the_live_session(revoked: Any) -> None:
    """Open chats and the whisper listener must not stay signed in until restart."""
    log: list[Any] = []
    tab = _tab(log, twitch=_twitch_settings())

    AccountsTab._on_twitch_logout(tab)

    # Reconnecting is what drops the session, and it reads the settings: the
    # token has to be gone by then.
    assert log.index(("reconnect_twitch",)) > log.index(("save",))


def test_twitch_logout_without_a_chat_manager(revoked: Any) -> None:
    log: list[Any] = []
    tab = _tab(log, twitch=_twitch_settings())
    tab.app.chat_manager = None

    AccountsTab._on_twitch_logout(tab)

    assert tab.app.settings.twitch.access_token == ""


@pytest.mark.parametrize(
    ("configured", "expected"), [("", DEFAULT_CLIENT_ID), ("my-app", "my-app")]
)
def test_twitch_logout_revokes_the_token_off_the_gui_thread(
    revoked: Any, configured: str, expected: str
) -> None:
    log: list[Any] = []
    tab = _tab(log, twitch=_twitch_settings(client_id=configured))

    AccountsTab._on_twitch_logout(tab)

    assert revoked.wait(5), "the token was never revoked"
    assert revoked == [(expected, TOKEN, True)]


def test_twitch_logout_with_no_token_revokes_nothing(revoked: Any) -> None:
    log: list[Any] = []
    tab = _tab(log, twitch=_twitch_settings(access_token=""))

    AccountsTab._on_twitch_logout(tab)

    assert not revoked.wait(0.2)
    assert revoked == []


class _Response:
    status = 200

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_revocation_request(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def fake_urlopen(request: Any, timeout: float) -> _Response:
        seen.append((request.full_url, request.get_method(), request.data, timeout))
        return _Response()

    monkeypatch.setattr(accounts_tab.urllib.request, "urlopen", fake_urlopen)

    _revoke_twitch_token("my-client", TOKEN)

    [(url, method, body, timeout)] = seen
    assert url == "https://id.twitch.tv/oauth2/revoke"
    assert method == "POST"
    assert urllib.parse.parse_qs(body.decode()) == {"client_id": ["my-client"], "token": [TOKEN]}
    assert TOKEN not in url  # a token in a URL ends up in logs and proxies
    assert 0 < timeout <= 30


def test_revocation_failure_is_swallowed_and_never_logs_the_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fake_urlopen(request: Any, timeout: float) -> _Response:
        raise urllib.error.URLError("network is unreachable")

    monkeypatch.setattr(accounts_tab.urllib.request, "urlopen", fake_urlopen)

    with caplog.at_level(logging.DEBUG):
        _revoke_twitch_token("my-client", TOKEN)  # must not raise: logout already happened

    assert "revoke" in caplog.text.lower()
    assert TOKEN not in caplog.text


# --- YouTube logout (finding 12) --------------------------------------------


def test_youtube_logout_clears_legacy_credentials_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Older versions imported browser cookies into settings; Logout must remove them."""
    log: list[Any] = []
    monkeypatch.setattr(youtube_web_chat, "clear_youtube_cookies", _Recorder(log, "clear_profile"))
    tab = _tab(log, youtube=SimpleNamespace(cookies="SID=old; SAPISID=old", login_name="somebody"))
    tab.yt_login_name_label = _FakeLabel()
    tab.yt_login_name_label.text = "@somebody"

    AccountsTab._on_yt_clear_cookies(tab)

    assert tab.app.settings.youtube.cookies == ""
    assert tab.app.settings.youtube.login_name == ""
    assert ("clear_profile",) in log
    # Saving is what removes the keyring entry (or the plaintext fallback).
    assert ("save",) in log
    assert "somebody" not in tab.yt_login_name_label.text
    assert log[-1] == ("update_yt_status",)


# --- Chaturbate sign-in (finding 9) -----------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://chaturbate.com/",
        "https://chaturbate.com/followed-cams/",
        "https://www.chaturbate.com/",
    ],
)
def test_chaturbate_login_is_complete_once_there_is_a_session(url: str) -> None:
    assert chaturbate_login_complete(QUrl(url), has_session=True)


@pytest.mark.parametrize(
    "url",
    [
        # Clicking the logo or "Sign up" on the login page changes the URL
        # without signing anyone in.
        "https://chaturbate.com/",
        "https://chaturbate.com/accounts/register/",
        "https://chaturbate.com/followed-cams/",
    ],
)
def test_leaving_the_login_page_without_a_session_is_not_a_login(url: str) -> None:
    assert not chaturbate_login_complete(QUrl(url), has_session=False)


@pytest.mark.parametrize(
    "url",
    [
        # Still inside the sign-in flow (password, two-step) or off the site.
        "https://chaturbate.com/auth/login/",
        "https://chaturbate.com/auth/twofactor/",
        "https://chaturbate.com.evil.example/",
        "https://notchaturbate.com/",
        "about:blank",
    ],
)
def test_a_session_does_not_end_the_login_while_still_signing_in(url: str) -> None:
    assert not chaturbate_login_complete(QUrl(url), has_session=True)


def _login_window(url: str, *, active: bool = True) -> Any:
    finished: list[bool] = []
    return SimpleNamespace(
        _active=active,
        _web_view=SimpleNamespace(url=lambda: QUrl(url)),
        _finish=finished.append,
        finished=finished,
    )


def test_login_window_waits_for_the_session_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    has_session = False
    monkeypatch.setattr(chaturbate_web_chat, "has_chaturbate_login", lambda: has_session)
    window = _login_window("https://chaturbate.com/")

    # The URL left the login page (logo clicked), but nobody signed in.
    _ChaturbateLoginWindow._check_login_complete(window)
    assert window.finished == []

    # The cookie arrives: now it is a login.
    has_session = True
    _ChaturbateLoginWindow._check_login_complete(window)
    assert window.finished == [True]


def test_login_window_does_not_finish_on_the_login_page_or_when_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chaturbate_web_chat, "has_chaturbate_login", lambda: True)

    on_login_page = _login_window("https://chaturbate.com/auth/login/")
    _ChaturbateLoginWindow._check_login_complete(on_login_page)
    assert on_login_page.finished == []

    idle = _login_window("https://chaturbate.com/", active=False)
    _ChaturbateLoginWindow._check_login_complete(idle)
    assert idle.finished == []


def _cb_tab(log: list[Any], login_name: str) -> Any:
    tab = _tab(log, chaturbate=SimpleNamespace(login_name=login_name))
    tab.cb_status = _FakeLabel()
    tab.cb_login_btn = _FakeLabel()
    tab.cb_import_btn = _FakeLabel()
    tab.cb_logout_btn = _FakeLabel()
    return tab


def test_the_placeholder_is_not_shown_as_a_username(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings written by older versions hold the literal "(logged in)"."""
    monkeypatch.setattr(chaturbate_web_chat, "has_chaturbate_login", lambda: True)

    legacy = _cb_tab([], "(logged in)")
    AccountsTab._update_cb_status(legacy)
    assert legacy.cb_status.text == "Status: Logged in"

    named = _cb_tab([], "somebody")
    AccountsTab._update_cb_status(named)
    assert named.cb_status.text == "Status: Logged in as somebody"


def test_signing_in_removes_a_stored_placeholder_and_stores_none() -> None:
    log: list[Any] = []
    legacy = _cb_tab(log, "(logged in)")
    AccountsTab._forget_cb_placeholder_name(legacy)
    assert legacy.app.settings.chaturbate.login_name == ""
    assert ("save",) in log

    log = []
    fresh = _cb_tab(log, "")
    AccountsTab._forget_cb_placeholder_name(fresh)
    assert fresh.app.settings.chaturbate.login_name == ""
    assert log == []
