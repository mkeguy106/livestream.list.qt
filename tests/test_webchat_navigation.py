"""Where the embedded chat views may navigate, and what the Chaturbate view may fetch.

The decisions are plain functions so they run without QWebEngine; the page and
interceptor subclasses only call them.
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QUrl

from livestream_list.gui.chat.chaturbate_web_chat import (
    _CHATURBATE_HOSTS,
    is_stream_media_request,
)
from livestream_list.gui.chat.youtube_web_chat import (
    _YOUTUBE_CHAT_HOSTS,
    NAV_ALLOW,
    NAV_BLOCK,
    NAV_EXTERNAL,
    navigation_verdict,
)


def _verdict(url: str, *, main_frame: bool = True, hosts: tuple[str, ...] | None) -> str:
    parsed = QUrl(url)
    return navigation_verdict(parsed.scheme(), parsed.host(), main_frame, hosts)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/live_chat?is_popout=1&v=abc",
        "https://youtube.com/",
        "https://consent.youtube.com/m?continue=x",
        "https://accounts.google.com/ServiceLogin?service=youtube",
        "https://consent.google.com/ml",
        "about:blank",
        "data:text/html,<b>x</b>",
    ],
)
def test_youtube_chat_stays_on_the_hosts_it_needs(url: str) -> None:
    assert _verdict(url, hosts=_YOUTUBE_CHAT_HOSTS) == NAV_ALLOW


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/",
        "https://notyoutube.com/",
        "https://youtube.com.evil.example/live_chat",
        "https://evil.example/www.youtube.com",
        "https://evil.example/?next=accounts.google.com",
        "http://localhost:8080/admin",
    ],
)
def test_other_web_hosts_leave_the_chat_view_for_the_system_browser(url: str) -> None:
    assert _verdict(url, hosts=_YOUTUBE_CHAT_HOSTS) == NAV_EXTERNAL
    assert _verdict(url, hosts=_CHATURBATE_HOSTS) == NAV_EXTERNAL


@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "javascript:alert(1)", "steam://run/1", "view-source:https://x.test/"],
)
def test_non_web_schemes_are_dropped(url: str) -> None:
    assert _verdict(url, hosts=_YOUTUBE_CHAT_HOSTS) == NAV_BLOCK


def test_chaturbate_chat_stays_on_chaturbate() -> None:
    assert _verdict("https://chaturbate.com/someroom/", hosts=_CHATURBATE_HOSTS) == NAV_ALLOW
    assert _verdict("https://www.chaturbate.com/auth/login/", hosts=_CHATURBATE_HOSTS) == NAV_ALLOW
    assert _verdict("https://www.youtube.com/", hosts=_CHATURBATE_HOSTS) == NAV_EXTERNAL
    assert _verdict("https://chaturbate.com.evil.example/", hosts=_CHATURBATE_HOSTS) == NAV_EXTERNAL


def test_sub_frames_are_not_restricted() -> None:
    # Players, captchas and consent widgets are iframes on other hosts.
    url = "https://challenges.cloudflare.com/turnstile"
    assert _verdict(url, main_frame=False, hosts=_CHATURBATE_HOSTS) == NAV_ALLOW


def test_sign_in_windows_are_not_restricted() -> None:
    # A login flow may visit any host (identity providers, challenges).
    assert _verdict("https://login.example-idp.com/", hosts=None) == NAV_ALLOW


# --- Chaturbate: the hidden player must not download the stream ---------------


@pytest.mark.parametrize(
    "path",
    [
        "/live-hls/amlst:room-sd-abc/playlist.m3u8",
        "/live-hls/amlst:room/chunklist_w123_b5128000.M3U8",
        "/live-hls/amlst:room/media_w123_42.ts",
        "/live-hls/amlst:room/seg_42.m4s",
    ],
)
def test_stream_playlists_and_segments_are_blocked(path: str) -> None:
    assert is_stream_media_request(False, path)


def test_media_elements_are_blocked_whatever_the_url() -> None:
    assert is_stream_media_request(True, "/anything")


@pytest.mark.parametrize(
    "path",
    [
        "/someroom/",
        "/api/chatvideocontext/someroom/",
        "/static/js/chat.js",
        "/static/tsdist/bundle.js",
        "/push_service/auth/",
        "/photo_videos/photo/x.jpg",
        "",
    ],
)
def test_page_and_chat_requests_are_let_through(path: str) -> None:
    assert not is_stream_media_request(False, path)
