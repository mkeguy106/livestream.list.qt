"""The cookies the app lifts out of the embedded web profiles.

These cookies are replayed on the app's own API requests, so the tracker has
to hand over exactly what a browser would send to that host: nothing from a
look-alike domain, nothing from the Google account, nothing after a logout,
and never a gap while Chromium rotates a cookie.

No QWebEngine here: the tracker is plain Python fed by two signal handlers,
and the profile's cookie database is a small SQLite file built in tmp_path.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from livestream_list.gui.chat import chaturbate_web_chat, youtube_web_chat
from livestream_list.gui.chat.youtube_web_chat import (
    CookieTracker,
    cookie_applies,
    host_matches,
)

_CHROMIUM_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000


def _chromium_time(unix_seconds: float) -> int:
    return int(unix_seconds * 1_000_000) + _CHROMIUM_EPOCH_OFFSET_US


def _write_cookie_db(path: Path, rows: list[tuple[str, str, str, int]]) -> None:
    """Create a Chromium-style cookie database with (host_key, name, value, expires_utc)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, expires_utc INTEGER)")
    conn.executemany("INSERT INTO cookies VALUES (?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


class _Clock:
    """Stand-in for time.monotonic so the removal grace period can be stepped through."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def youtube(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> CookieTracker:
    """A fresh YouTube tracker over an empty data directory, with no web profile."""
    tracker = CookieTracker(
        youtube_web_chat._is_youtube_request_cookie,
        "SID",
        lambda: tmp_path / "webengine" / "Cookies",
        clock=clock,
    )
    monkeypatch.setattr(youtube_web_chat, "_tracker", tracker)
    monkeypatch.setattr(youtube_web_chat, "_get_shared_profile", lambda: None)
    return tracker


@pytest.fixture
def chaturbate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> CookieTracker:
    """A fresh Chaturbate tracker over an empty data directory, with no web profile."""
    tracker = CookieTracker(
        chaturbate_web_chat._is_chaturbate_cookie,
        "sessionid",
        lambda: tmp_path / "webengine_chaturbate" / "Cookies",
        clock=clock,
    )
    monkeypatch.setattr(chaturbate_web_chat, "_tracker", tracker)
    monkeypatch.setattr(chaturbate_web_chat, "_get_shared_profile", lambda: None)
    return tracker


def _parse(cookie_string: str) -> dict[str, str]:
    if not cookie_string:
        return {}
    return dict(part.split("=", 1) for part in cookie_string.split("; "))


# --- host matching -----------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    ["youtube.com", "www.youtube.com", "WWW.YouTube.com", ".youtube.com", "a.b.youtube.com"],
)
def test_host_matches_the_domain_and_its_subdomains(host: str) -> None:
    assert host_matches(host, ("youtube.com", "google.com"))


@pytest.mark.parametrize(
    "host",
    [
        "",
        "notyoutube.com",
        "youtube.com.evil.example",
        "evil.example/youtube.com",
        "youtube.co",
        "com",
    ],
)
def test_host_matches_is_never_a_substring_test(host: str) -> None:
    assert not host_matches(host, ("youtube.com", "google.com"))


@pytest.mark.parametrize(
    ("cookie_domain", "request_host", "expected"),
    [
        (".youtube.com", "www.youtube.com", True),
        ("www.youtube.com", "www.youtube.com", True),
        (".www.youtube.com", "www.youtube.com", True),
        # A host-only cookie belongs to that one host.
        ("youtube.com", "www.youtube.com", False),
        ("music.youtube.com", "www.youtube.com", False),
        (".google.com", "www.youtube.com", False),
        ("accounts.google.com", "www.youtube.com", False),
        (".notyoutube.com", "www.youtube.com", False),
        (".youtube.com.evil.example", "www.youtube.com", False),
        (".chaturbate.com", "chaturbate.com", True),
        ("chaturbate.com", "chaturbate.com", True),
        ("www.chaturbate.com", "chaturbate.com", False),
        (".evilchaturbate.com", "chaturbate.com", False),
        ("", "chaturbate.com", False),
        (".", "chaturbate.com", False),
    ],
)
def test_cookie_applies_like_a_browser(
    cookie_domain: str, request_host: str, expected: bool
) -> None:
    assert cookie_applies(cookie_domain, request_host) is expected


# --- YouTube ----------------------------------------------------------------


def test_youtube_string_holds_only_cookies_for_www_youtube_com(youtube: CookieTracker) -> None:
    youtube.on_added(".youtube.com", "SID", "yt-sid")
    youtube.on_added(".youtube.com", "SAPISID", "yt-sapisid")
    youtube.on_added("www.youtube.com", "PREF", "f6=1")
    # The Google account's own cookies live in the same profile.
    youtube.on_added(".google.com", "SID", "google-sid")
    youtube.on_added("accounts.google.com", "LSID", "google-lsid")
    youtube.on_added("accounts.google.com", "__Host-GAPS", "google-gaps")
    youtube.on_added("music.youtube.com", "MUSIC", "host-only")

    assert _parse(youtube_web_chat.get_youtube_cookie_string()) == {
        "SID": "yt-sid",
        "SAPISID": "yt-sapisid",
        "PREF": "f6=1",
    }


def test_lookalike_domain_cannot_replace_or_remove_a_youtube_cookie(youtube: CookieTracker) -> None:
    youtube.on_added(".youtube.com", "SID", "real")
    youtube.on_added(".notyoutube.com", "SID", "forged")
    youtube.on_added(".youtube.com.evil.example", "SID", "forged")
    youtube.on_removed(".notyoutube.com", "SID")

    assert _parse(youtube_web_chat.get_youtube_cookie_string()) == {"SID": "real"}
    assert youtube_web_chat.has_youtube_login()


def test_google_session_alone_is_not_a_youtube_login(youtube: CookieTracker) -> None:
    youtube.on_added(".google.com", "SID", "google-sid")

    assert not youtube_web_chat.has_youtube_login()
    assert youtube_web_chat.get_youtube_cookie_string() == ""


def test_youtube_reads_persisted_cookies_from_the_profile_database(
    youtube: CookieTracker, tmp_path: Path
) -> None:
    future = _chromium_time(time.time() + 3600)
    past = _chromium_time(time.time() - 3600)
    _write_cookie_db(
        tmp_path / "webengine" / "Cookies",
        [
            (".youtube.com", "SID", "persisted", future),
            (".youtube.com", "YSC", "session-cookie", 0),
            (".youtube.com", "OLD", "expired", past),
            (".google.com", "SID", "google", future),
            (".notyoutube.com", "SID", "forged", future),
        ],
    )

    assert _parse(youtube_web_chat.get_youtube_cookie_string()) == {
        "SID": "persisted",
        "YSC": "session-cookie",
    }
    assert youtube_web_chat.has_youtube_login()


def test_live_cookie_overrides_the_persisted_one(youtube: CookieTracker, tmp_path: Path) -> None:
    _write_cookie_db(tmp_path / "webengine" / "Cookies", [(".youtube.com", "SID", "old", 0)])
    youtube.on_added(".youtube.com", "SID", "new")

    assert _parse(youtube_web_chat.get_youtube_cookie_string()) == {"SID": "new"}


def test_logout_empties_the_string_while_the_database_still_has_the_session(
    youtube: CookieTracker, tmp_path: Path
) -> None:
    # Chromium flushes deletions lazily: the row is still on disk after logout.
    _write_cookie_db(tmp_path / "webengine" / "Cookies", [(".youtube.com", "SID", "stale", 0)])
    youtube.on_added(".youtube.com", "SAPISID", "live")
    assert youtube_web_chat.has_youtube_login()

    youtube_web_chat.clear_youtube_cookies()

    assert youtube_web_chat.get_youtube_cookie_string() == ""
    assert not youtube_web_chat.has_youtube_login()


def test_signing_in_again_after_logout_is_seen(youtube: CookieTracker) -> None:
    youtube.on_added(".youtube.com", "SID", "first")
    youtube_web_chat.clear_youtube_cookies()

    # A cookie that is not the session cookie does not end the logged-out state.
    youtube.on_added(".youtube.com", "VISITOR_INFO1_LIVE", "anon")
    assert youtube_web_chat.get_youtube_cookie_string() == ""

    youtube.on_added(".youtube.com", "SID", "second")
    assert youtube_web_chat.has_youtube_login()
    assert _parse(youtube_web_chat.get_youtube_cookie_string())["SID"] == "second"


def test_a_missing_or_unreadable_database_is_not_an_error(
    youtube: CookieTracker, tmp_path: Path
) -> None:
    assert youtube_web_chat.get_youtube_cookie_string() == ""

    db = tmp_path / "webengine" / "Cookies"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"this is not a sqlite database")
    youtube.on_added(".youtube.com", "SID", "live")

    assert _parse(youtube_web_chat.get_youtube_cookie_string()) == {"SID": "live"}


# --- Chaturbate ----------------------------------------------------------------


def test_chaturbate_session_is_detected_only_on_chaturbate_com(chaturbate: CookieTracker) -> None:
    chaturbate.on_added(".evilchaturbate.com", "sessionid", "forged")
    chaturbate.on_added(".chaturbate.com.evil.example", "sessionid", "forged")
    assert not chaturbate_web_chat.has_chaturbate_login()
    assert chaturbate_web_chat.get_chaturbate_cookie_string() == ""

    chaturbate.on_added(".chaturbate.com", "sessionid", "real")
    assert chaturbate_web_chat.has_chaturbate_login()
    assert _parse(chaturbate_web_chat.get_chaturbate_cookie_string()) == {"sessionid": "real"}


def test_chaturbate_session_on_a_subdomain_counts(chaturbate: CookieTracker) -> None:
    # Which host the site sets its session on is the site's business; any
    # chaturbate.com host is the real site.
    chaturbate.on_added("www.chaturbate.com", "sessionid", "real")
    assert chaturbate_web_chat.has_chaturbate_login()


def test_anonymous_chaturbate_cookies_are_not_a_login(chaturbate: CookieTracker) -> None:
    chaturbate.on_added(".chaturbate.com", "sbr", "anon")
    chaturbate.on_added(".chaturbate.com", "csrftoken", "anon")

    assert not chaturbate_web_chat.has_chaturbate_login()


def test_rotation_never_loses_the_session(chaturbate: CookieTracker, clock: _Clock) -> None:
    """Chromium rotates a cookie as cookieRemoved(old) then cookieAdded(new)."""
    chaturbate.on_added(".chaturbate.com", "sessionid", "v1")

    chaturbate.on_removed(".chaturbate.com", "sessionid")
    # A worker thread reading in the gap still gets the session.
    assert chaturbate_web_chat.has_chaturbate_login()
    assert _parse(chaturbate_web_chat.get_chaturbate_cookie_string()) == {"sessionid": "v1"}

    chaturbate.on_added(".chaturbate.com", "sessionid", "v2")
    clock.now += 3600
    assert chaturbate_web_chat.has_chaturbate_login()
    assert _parse(chaturbate_web_chat.get_chaturbate_cookie_string()) == {"sessionid": "v2"}


def test_rotation_of_a_cookie_known_only_from_the_database(
    chaturbate: CookieTracker, tmp_path: Path, clock: _Clock
) -> None:
    _write_cookie_db(
        tmp_path / "webengine_chaturbate" / "Cookies", [(".chaturbate.com", "sessionid", "v1", 0)]
    )

    chaturbate.on_removed(".chaturbate.com", "sessionid")
    assert chaturbate_web_chat.has_chaturbate_login()
    chaturbate.on_added(".chaturbate.com", "sessionid", "v2")
    clock.now += 3600

    assert _parse(chaturbate_web_chat.get_chaturbate_cookie_string()) == {"sessionid": "v2"}


def test_logout_inside_the_web_view_is_noticed(
    chaturbate: CookieTracker, tmp_path: Path, clock: _Clock
) -> None:
    """The site deleting the session cookie (logout, expiry) must end the login."""
    # The stale row stays in the database until Chromium flushes.
    _write_cookie_db(
        tmp_path / "webengine_chaturbate" / "Cookies",
        [(".chaturbate.com", "sessionid", "stale", 0), (".chaturbate.com", "sbr", "anon", 0)],
    )
    chaturbate.on_added(".chaturbate.com", "sessionid", "live")

    chaturbate.on_removed(".chaturbate.com", "sessionid")
    clock.now += CookieTracker.REMOVAL_GRACE_SECONDS + 0.1

    assert not chaturbate_web_chat.has_chaturbate_login()
    assert _parse(chaturbate_web_chat.get_chaturbate_cookie_string()) == {"sbr": "anon"}


def test_chaturbate_logout_empties_the_string(chaturbate: CookieTracker, tmp_path: Path) -> None:
    _write_cookie_db(
        tmp_path / "webengine_chaturbate" / "Cookies",
        [(".chaturbate.com", "sessionid", "stale", 0)],
    )
    chaturbate.on_added(".chaturbate.com", "csrftoken", "live")
    assert chaturbate_web_chat.has_chaturbate_login()

    chaturbate_web_chat.clear_chaturbate_cookies()

    assert chaturbate_web_chat.get_chaturbate_cookie_string() == ""
    assert not chaturbate_web_chat.has_chaturbate_login()

    chaturbate.on_added(".chaturbate.com", "sessionid", "again")
    assert chaturbate_web_chat.has_chaturbate_login()
