"""Tests for model fixes: YouTube channel ids versus handles, and "last seen" text."""

from datetime import datetime, timedelta, timezone

import pytest

from livestream_list.core.models import (
    Channel,
    Livestream,
    StreamPlatform,
    is_youtube_channel_id,
)

REAL_CHANNEL_ID = "UCX6OQ3DkcsbYNE6H8uQQuVA"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (REAL_CHANNEL_ID, True),
        ("UC_x5XG1OV2P6uZZ5FSM9Ttw", True),
        ("UC-lHJZR3Gqxm24_Vd_AJ5Yw", True),
        # Handles that merely start with "UC".
        ("UCLA", False),
        ("UCBerkeley", False),
        ("UCX6OQ3DkcsbYNE6H8uQQuV", False),  # one character short
        ("UCX6OQ3DkcsbYNE6H8uQQuVAA", False),  # one too many
        ("@" + REAL_CHANNEL_ID, False),
        ("ucx6oq3dkcsbyne6h8uqquva", False),
        ("", False),
    ],
)
def test_is_youtube_channel_id(value, expected):
    assert is_youtube_channel_id(value) is expected


def test_handle_starting_with_uc_gets_a_handle_stream_url():
    ls = Livestream(channel=Channel(channel_id="UCLA", platform=StreamPlatform.YOUTUBE))

    assert ls.stream_url == "https://youtube.com/@UCLA/live"
    assert ls.channel_url == "https://youtube.com/@ucla/live"


def test_channel_id_gets_a_channel_url():
    ls = Livestream(channel=Channel(channel_id=REAL_CHANNEL_ID, platform=StreamPlatform.YOUTUBE))

    assert ls.stream_url == f"https://youtube.com/channel/{REAL_CHANNEL_ID}/live"
    assert ls.channel_url == f"https://youtube.com/channel/{REAL_CHANNEL_ID}/live"


@pytest.mark.parametrize("days", [360, 362, 364])
def test_last_seen_just_under_a_year_is_not_zero_years(days):
    ls = Livestream(
        channel=Channel(channel_id="x", platform=StreamPlatform.TWITCH),
        last_live_time=datetime.now(timezone.utc) - timedelta(days=days),
    )

    assert ls.last_seen_str == "12mo ago"


def test_last_seen_a_year_ago():
    ls = Livestream(
        channel=Channel(channel_id="x", platform=StreamPlatform.TWITCH),
        last_live_time=datetime.now(timezone.utc) - timedelta(days=365),
    )

    assert ls.last_seen_str == "1y ago"
