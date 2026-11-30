"""A YouTube handle that starts with "UC" is a handle, not a channel id.

The channel list stores a YouTube channel either as its id ("UC" plus 22
characters) or as its handle, with or without the "@". Code that asked only
whether the value starts with "UC" sent a handle such as @UCLA to
/channel/UCLA, which does not exist.
"""

from __future__ import annotations

from typing import Any

import pytest

from livestream_list.chat import socials
from livestream_list.core.chat import ChatLauncher
from livestream_list.core.models import StreamPlatform
from livestream_list.core.settings import ChatSettings
from livestream_list.gui.chat import user_card

CHANNEL_ID = "UCabcdefghijklmnopqrstuv"  # "UC" + 22 characters


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (CHANNEL_ID, f"https://www.youtube.com/channel/{CHANNEL_ID}/about"),
        ("UCLA", "https://www.youtube.com/@UCLA/about"),
        ("@UCLA", "https://www.youtube.com/@UCLA/about"),
        ("UCBerkeley", "https://www.youtube.com/@UCBerkeley/about"),
        ("somebody", "https://www.youtube.com/@somebody/about"),
    ],
)
def test_about_page_url(stored: str, expected: str) -> None:
    assert socials.youtube_about_url(stored) == expected


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (CHANNEL_ID, f"https://youtube.com/channel/{CHANNEL_ID}/live"),
        ("UCLA", "https://youtube.com/@UCLA/live"),
        ("@UCLA", "https://youtube.com/@UCLA/live"),
    ],
)
def test_open_in_browser_url(stored: str, expected: str) -> None:
    launcher = ChatLauncher(ChatSettings())

    assert launcher.get_channel_url(stored, StreamPlatform.YOUTUBE) == expected


class _NotFound:
    status = 404

    async def __aenter__(self) -> _NotFound:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _RecordingSession:
    """Stands in for aiohttp.ClientSession: records the URL, answers 404."""

    requested: list[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def get(self, url: str, **kwargs: Any) -> _NotFound:
        _RecordingSession.requested.append(url)
        return _NotFound()


@pytest.fixture
def requested(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    _RecordingSession.requested = []
    monkeypatch.setattr(socials.aiohttp, "ClientSession", _RecordingSession)
    return _RecordingSession.requested


async def test_socials_banner_asks_for_the_handle_page(requested: list[str]) -> None:
    assert await socials._fetch_youtube_socials("UCLA") == {}

    assert requested == ["https://www.youtube.com/@UCLA/about"]


async def test_user_card_asks_for_the_handle_page(requested: list[str]) -> None:
    assert await user_card.UserCardFetchWorker.fetch_youtube_user_info("UCLA") is None

    assert requested == ["https://www.youtube.com/@UCLA/about"]
