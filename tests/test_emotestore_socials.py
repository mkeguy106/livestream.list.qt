"""Social links: only web URLs leave fetch_socials, and platforms are not guessed by substring."""

from __future__ import annotations

import pytest

import livestream_list.chat.socials as socials_module
from livestream_list.chat.socials import (
    _detect_social_from_title,
    _detect_social_from_url,
    fetch_socials,
)
from livestream_list.core.models import StreamPlatform

# --- platform from the URL ------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://twitter.com/someone", "twitter"),
        ("https://x.com/someone", "twitter"),
        ("https://www.x.com/someone", "twitter"),
        ("https://mobile.twitter.com/someone", "twitter"),
        ("HTTPS://WWW.Instagram.COM/someone", "instagram"),
        ("https://www.tiktok.com/@someone", "tiktok"),
        ("https://discord.gg/abc123", "discord"),
        ("https://discord.com/invite/abc123", "discord"),
        ("https://facebook.com/someone", "facebook"),
        ("https://www.patreon.com/someone", "patreon"),
        ("https://twitch.tv/someone", "twitch"),
        ("https://kick.com/someone", "kick"),
        ("https://www.youtube.com/@someone", "youtube"),
        ("https://x.com:443/someone", "twitter"),
        ("twitter.com/someone", "twitter"),
    ],
)
def test_platform_is_recognised_from_its_host(url: str, expected: str) -> None:
    assert _detect_social_from_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        # "x.com" is a substring of all of these, which made them Twitter.
        "https://www.dropbox.com/s/abc/setup.pdf",
        "https://www.xbox.com/en-US/play/user/someone",
        "https://www.netflix.com/title/123",
        "https://linux.com/",
        # The platform's name somewhere other than the host.
        "https://example.com/?next=https://twitter.com/someone",
        "https://example.com/kick.com",
        "https://twitter.com.evil.example/someone",
        "https://nottwitter.com/someone",
        "https://someone@example.com/twitch.tv",
        "",
        "not a url",
        "https://[broken",
    ],
)
def test_other_sites_are_not_mistaken_for_a_platform(url: str) -> None:
    assert _detect_social_from_url(url) is None


# --- platform from the link's title ----------------------------------------------


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("X", "twitter"),
        ("Follow me on X!", "twitter"),
        ("X/Twitter", "twitter"),
        ("My Twitter", "twitter"),
        ("Kick", "kick"),
        ("kick channel", "kick"),
        ("Second Channel", "youtube2"),
        ("Clips", "youtube_clips"),
        ("My Website", "website"),
        ("INSTAGRAM", "instagram"),
    ],
)
def test_title_keyword_is_matched_as_a_word(title: str, expected: str) -> None:
    assert _detect_social_from_title(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        # Each contains an "x", which made it Twitter.
        "Extra Life donations",
        "My setup (Linux)",
        "Dropbox",
        # "kick" inside another word.
        "Kickstarter",
        "Sidekicks podcast",
        "Eclipse",
        "",
    ],
)
def test_keyword_inside_another_word_is_not_a_match(title: str) -> None:
    assert _detect_social_from_title(title) is None


# --- what fetch_socials hands to the banner --------------------------------------


async def test_only_web_urls_are_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_fetch(channel_id: str) -> dict[str, object]:
        return {
            "twitter": "https://twitter.com/someone",
            "website": "http://example.com/",
            "discord": "javascript:alert(1)",
            "instagram": "file:///etc/passwd",
            "tiktok": "steam://run/123",
            "facebook": "https://facebook.com/some one",
            "patreon": "//patreon.com/someone",
            "youtube": "",
            "kick": None,
            "twitch": 42,
        }

    monkeypatch.setattr(socials_module, "_fetch_twitch_socials", fake_fetch)

    assert await fetch_socials("someone", StreamPlatform.TWITCH) == {
        "twitter": "https://twitter.com/someone",
        "website": "http://example.com/",
    }


@pytest.mark.parametrize(
    "platform",
    [StreamPlatform.TWITCH, StreamPlatform.YOUTUBE, StreamPlatform.KICK, StreamPlatform.CHATURBATE],
)
async def test_every_platform_is_filtered(
    platform: StreamPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_fetch(channel_id: str) -> dict[str, str]:
        return {"twitter": "https://x.com/someone", "discord": "javascript:alert(1)"}

    for name in ("twitch", "youtube", "kick", "chaturbate"):
        monkeypatch.setattr(socials_module, f"_fetch_{name}_socials", fake_fetch)

    assert await fetch_socials("someone", platform) == {"twitter": "https://x.com/someone"}
