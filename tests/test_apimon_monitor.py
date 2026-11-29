"""Tests for StreamMonitor.refresh: what a poll result is allowed to change."""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from livestream_list.core import monitor as monitor_module
from livestream_list.core.models import Channel, Livestream, StreamPlatform
from livestream_list.core.monitor import (
    FAILED_POLL_OFFLINE_THRESHOLD,
    YOUTUBE_MISS_THRESHOLD,
    StreamMonitor,
)
from livestream_list.core.settings import Settings

STARTED = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)

Poll = Callable[[list[Channel]], Any]


class _FakeClient:
    """A platform client that answers each refresh from a script of polls."""

    def __init__(self, name: str, script: list[Poll] | None = None) -> None:
        self.name = name
        self.script = list(script or [])
        self.polls = 0

    async def is_authorized(self) -> bool:
        return True

    async def authorize(self) -> bool:
        return True

    async def ready_for_status(self) -> bool:
        return True

    async def get_livestreams(self, channels: list[Channel]) -> list[Livestream]:
        self.polls += 1
        result = self.script.pop(0)(channels)
        if asyncio.iscoroutine(result):
            result = await result
        return result  # type: ignore[no-any-return]


def live(start: datetime = STARTED, **kwargs: Any) -> Poll:
    return lambda chans: [
        Livestream(c, live=True, title="t", start_time=start, **kwargs) for c in chans
    ]


def offline(chans: list[Channel]) -> list[Livestream]:
    return [Livestream(c, live=False) for c in chans]


def failed(chans: list[Channel]) -> list[Livestream]:
    return [Livestream(c, live=False, error_message="HTTP 503") for c in chans]


def raises(chans: list[Channel]) -> list[Livestream]:
    raise asyncio.TimeoutError()


class _Harness:
    def __init__(self, monkeypatch: Any, tmp_path: Any) -> None:
        monkeypatch.setattr(monitor_module, "get_data_dir", lambda: tmp_path)
        self.monitor = StreamMonitor(Settings())
        self.events: list[tuple[str, str]] = []
        self.monitor.on_stream_online(lambda ls: self.events.append(("online", ls.stream_key)))
        self.monitor.on_stream_offline(lambda ls: self.events.append(("offline", ls.stream_key)))

    def add(self, channel_id: str, platform: StreamPlatform, **kwargs: Any) -> Channel:
        channel = Channel(channel_id, platform, **kwargs)
        self.monitor.add_channel_direct(channel)
        return channel

    def client(self, platform: StreamPlatform, script: list[Poll]) -> _FakeClient:
        fake = _FakeClient(platform.value, script)
        self.monitor._clients[platform] = fake  # type: ignore[assignment]
        return fake

    async def run(self, refreshes: int) -> None:
        """Refresh N times. The first is the startup load, which never notifies."""
        for _ in range(refreshes):
            await self.monitor.refresh()
            self.monitor.set_initial_load_complete()

    def state(self) -> dict[str, bool]:
        return {ls.stream_key: ls.live for ls in self.monitor.livestreams}


@pytest.fixture
def harness(monkeypatch, tmp_path) -> _Harness:
    return _Harness(monkeypatch, tmp_path)


# --- A failed poll is "unknown", not "offline" ------------------------------


async def test_one_failed_poll_does_not_take_a_live_channel_offline(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    harness.client(StreamPlatform.TWITCH, [live(), failed])

    await harness.run(2)

    assert harness.state() == {"twitch:streamer": True}
    assert harness.events == []


async def test_recovery_after_a_failed_poll_does_not_notify_again(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    harness.client(StreamPlatform.TWITCH, [live(), live(), failed, live()])

    await harness.run(4)

    assert harness.events == []


async def test_a_platform_that_raises_is_a_failed_poll(harness):
    harness.add("streamer", StreamPlatform.KICK)
    harness.client(StreamPlatform.KICK, [live(), raises, live()])

    await harness.run(3)

    assert harness.state() == {"kick:streamer": True}
    assert harness.events == []


async def test_failed_poll_keeps_the_stream_details_and_reports_the_error(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    harness.client(StreamPlatform.TWITCH, [live(viewers=42), failed, live(viewers=43)])

    await harness.run(2)
    held = harness.monitor.livestreams[0]
    assert (held.live, held.title, held.viewers, held.start_time) == (True, "t", 42, STARTED)
    assert held.error_message == "HTTP 503"

    await harness.run(1)
    assert harness.monitor.livestreams[0].error_message is None
    assert harness.monitor.livestreams[0].viewers == 43


async def test_live_state_is_held_until_the_failure_threshold(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    harness.client(StreamPlatform.TWITCH, [live()] + [failed] * (FAILED_POLL_OFFLINE_THRESHOLD - 1))

    await harness.run(FAILED_POLL_OFFLINE_THRESHOLD)

    assert harness.state() == {"twitch:streamer": True}
    assert harness.events == []


async def test_channel_shows_offline_once_failures_reach_the_threshold(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    harness.client(StreamPlatform.TWITCH, [live()] + [failed] * (FAILED_POLL_OFFLINE_THRESHOLD + 2))

    await harness.run(FAILED_POLL_OFFLINE_THRESHOLD + 3)

    assert harness.state() == {"twitch:streamer": False}
    assert harness.events == [("offline", "twitch:streamer")]


async def test_a_good_poll_resets_the_failure_count(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    below = [failed] * (FAILED_POLL_OFFLINE_THRESHOLD - 1)
    harness.client(StreamPlatform.TWITCH, [live()] + below + [live()] + below)

    await harness.run(2 * FAILED_POLL_OFFLINE_THRESHOLD)

    assert harness.state() == {"twitch:streamer": True}
    assert harness.events == []


async def test_same_broadcast_coming_back_after_a_long_outage_does_not_notify(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    outage = [failed] * (FAILED_POLL_OFFLINE_THRESHOLD + 1)
    harness.client(StreamPlatform.TWITCH, [live()] + outage + [live()])

    await harness.run(FAILED_POLL_OFFLINE_THRESHOLD + 3)

    assert harness.state() == {"twitch:streamer": True}
    assert ("online", "twitch:streamer") not in harness.events


async def test_new_broadcast_after_a_long_outage_notifies(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    outage = [failed] * FAILED_POLL_OFFLINE_THRESHOLD
    later = STARTED + timedelta(hours=3)
    harness.client(StreamPlatform.TWITCH, [live()] + outage + [live(start=later)])

    await harness.run(FAILED_POLL_OFFLINE_THRESHOLD + 2)

    assert harness.events == [("offline", "twitch:streamer"), ("online", "twitch:streamer")]


async def test_stream_that_really_ended_during_an_outage_notifies_next_time(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    outage = [failed] * FAILED_POLL_OFFLINE_THRESHOLD
    # Recovery shows it offline; a later broadcast reuses nothing from the outage.
    harness.client(StreamPlatform.TWITCH, [live()] + outage + [offline, live()])

    await harness.run(FAILED_POLL_OFFLINE_THRESHOLD + 3)

    assert harness.events[-1] == ("online", "twitch:streamer")


async def test_failed_poll_of_an_offline_channel_reports_the_error(harness):
    harness.add("streamer", StreamPlatform.KICK)
    harness.client(StreamPlatform.KICK, [offline, failed])

    await harness.run(2)

    assert harness.state() == {"kick:streamer": False}
    assert harness.monitor.livestreams[0].error_message == "HTTP 503"
    assert harness.events == []


# --- Real transitions -------------------------------------------------------


async def test_going_offline_fires_the_offline_event(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    harness.client(StreamPlatform.TWITCH, [live(), offline])

    await harness.run(2)

    assert harness.state() == {"twitch:streamer": False}
    assert harness.events == [("offline", "twitch:streamer")]


async def test_going_live_fires_the_online_event_once(harness):
    harness.add("streamer", StreamPlatform.TWITCH)
    harness.client(StreamPlatform.TWITCH, [offline, live(), live()])

    await harness.run(3)

    assert harness.events == [("online", "twitch:streamer")]


async def test_channel_removed_during_a_refresh_does_not_come_back(harness):
    harness.add("keeper", StreamPlatform.TWITCH)
    harness.add("deleted", StreamPlatform.TWITCH)

    def removed_mid_flight(chans: list[Channel]) -> list[Livestream]:
        harness.monitor.trash_channels(["twitch:deleted"])
        return [Livestream(c, live=True) for c in chans]

    client = harness.client(StreamPlatform.TWITCH, [offline, removed_mid_flight, live()])

    await harness.run(3)

    assert harness.state() == {"twitch:keeper": True}
    assert harness.events == [("online", "twitch:keeper")]
    assert client.polls == 3


# --- One slow platform must not hold back the others -------------------------


async def test_fast_platform_is_published_while_a_slow_one_is_still_running(harness):
    harness.add("fast", StreamPlatform.TWITCH)
    harness.add("slow", StreamPlatform.KICK)
    fast_published = asyncio.Event()
    harness.monitor.on_stream_online(lambda ls: fast_published.set())

    async def waits_for_the_other_platform(chans: list[Channel]) -> list[Livestream]:
        # Only returns once Twitch's result has reached the monitor's state.
        await fast_published.wait()
        assert harness.state()["twitch:fast"] is True
        return [Livestream(c, live=True) for c in chans]

    harness.client(StreamPlatform.TWITCH, [offline, live()])
    harness.client(StreamPlatform.KICK, [offline, waits_for_the_other_platform])

    await harness.run(1)
    await asyncio.wait_for(harness.monitor.refresh(), timeout=5)

    assert harness.state() == {"twitch:fast": True, "kick:slow": True}


async def test_hung_platform_is_cut_off_at_its_deadline(harness, monkeypatch):
    monkeypatch.setattr(monitor_module, "PLATFORM_REFRESH_TIMEOUT", 0.05)
    monkeypatch.setattr(monitor_module, "PLATFORM_REFRESH_TIMEOUT_PER_CHANNEL", 0.0)
    harness.add("fine", StreamPlatform.TWITCH)
    harness.add("hung", StreamPlatform.KICK)

    async def hangs(chans: list[Channel]) -> list[Livestream]:
        await asyncio.sleep(60)
        return []

    harness.client(StreamPlatform.TWITCH, [offline, live()])
    harness.client(StreamPlatform.KICK, [live(), hangs])

    await harness.run(1)
    await asyncio.wait_for(harness.monitor.refresh(), timeout=5)

    by_key = {ls.stream_key: ls for ls in harness.monitor.livestreams}
    assert by_key["twitch:fine"].live is True
    # The hung platform's channel is unknown, not offline.
    assert by_key["kick:hung"].live is True
    assert "timed out" in (by_key["kick:hung"].error_message or "")
    assert harness.events == [("online", "twitch:fine")]


def test_platform_deadline_grows_with_the_channel_count():
    floor = monitor_module.PLATFORM_REFRESH_TIMEOUT
    assert monitor_module.platform_deadline(1) == floor
    assert monitor_module.platform_deadline(2000) > floor


async def test_refresh_complete_fires_once_per_refresh(harness):
    harness.add("a", StreamPlatform.TWITCH)
    harness.add("b", StreamPlatform.KICK)
    harness.client(StreamPlatform.TWITCH, [live()])
    harness.client(StreamPlatform.KICK, [live()])
    completions: list[int] = []
    harness.monitor.on_refresh_complete(lambda streams: completions.append(len(streams)))

    await harness.run(1)

    assert completions == [2]


# --- YouTube: one channel, a stream entry per live video ----------------------


def yt_live(*video_ids: str) -> Poll:
    return lambda chans: [
        Livestream(c, live=True, video_id=vid, start_time=STARTED)
        for c in chans
        for vid in video_ids
    ]


async def test_live_youtube_channel_is_listed_once(harness):
    harness.add("UCabc", StreamPlatform.YOUTUBE)
    harness.client(StreamPlatform.YOUTUBE, [offline, yt_live("VID1")])

    await harness.run(2)

    # Not also as a stale offline row under the bare channel key.
    assert harness.state() == {"youtube:UCabc:VID1": True}
    assert [ls.stream_key for ls in harness.monitor.live_streams] == ["youtube:UCabc:VID1"]


async def test_youtube_channel_with_two_streams_lists_both(harness):
    harness.add("UCabc", StreamPlatform.YOUTUBE)
    harness.client(StreamPlatform.YOUTUBE, [yt_live("VID1", "VID2")])

    await harness.run(1)

    assert harness.state() == {"youtube:UCabc:VID1": True, "youtube:UCabc:VID2": True}


async def test_youtube_channel_is_listed_once_again_after_its_stream_ends(harness):
    harness.add("UCabc", StreamPlatform.YOUTUBE)
    harness.client(
        StreamPlatform.YOUTUBE, [offline, yt_live("VID1")] + [offline] * YOUTUBE_MISS_THRESHOLD
    )

    await harness.run(2 + YOUTUBE_MISS_THRESHOLD)

    assert harness.state() == {"youtube:UCabc": False}
    assert harness.events == [("online", "youtube:UCabc:VID1"), ("offline", "youtube:UCabc:VID1")]


async def test_youtube_last_seen_survives_the_stream_ending(harness):
    harness.add("UCabc", StreamPlatform.YOUTUBE)
    harness.client(StreamPlatform.YOUTUBE, [yt_live("VID1"), yt_live("VID1")] + [offline] * 3)
    before = datetime.now(timezone.utc)

    await harness.run(5)

    (entry,) = harness.monitor.livestreams
    assert entry.live is False
    assert entry.last_live_time is not None and entry.last_live_time >= before
    assert entry.last_seen_str == "just now"
    assert harness.monitor._serialize_channels()[0]["last_live_time"]


async def test_youtube_last_seen_survives_a_stream_seen_live_only_once(harness):
    harness.add("UCabc", StreamPlatform.YOUTUBE)
    harness.client(StreamPlatform.YOUTUBE, [offline, yt_live("VID1")] + [offline] * 3)

    await harness.run(5)

    (entry,) = harness.monitor.livestreams
    assert entry.last_live_time is not None


async def test_youtube_failed_polls_do_not_end_a_live_stream(harness):
    harness.add("UCabc", StreamPlatform.YOUTUBE)
    below = [failed] * (FAILED_POLL_OFFLINE_THRESHOLD - 1)
    harness.client(StreamPlatform.YOUTUBE, [yt_live("VID1")] + below + [yt_live("VID1")])

    await harness.run(1 + FAILED_POLL_OFFLINE_THRESHOLD)

    assert harness.state() == {"youtube:UCabc:VID1": True}
    assert harness.events == []


async def test_youtube_same_video_back_after_a_long_outage_does_not_notify(harness):
    harness.add("UCabc", StreamPlatform.YOUTUBE)
    outage = [failed] * (FAILED_POLL_OFFLINE_THRESHOLD + YOUTUBE_MISS_THRESHOLD + 1)
    harness.client(StreamPlatform.YOUTUBE, [yt_live("VID1")] + outage + [yt_live("VID1")])

    await harness.run(len(outage) + 2)

    assert harness.state() == {"youtube:UCabc:VID1": True}
    assert ("online", "youtube:UCabc:VID1") not in harness.events


async def test_youtube_new_video_after_a_long_outage_notifies(harness):
    harness.add("UCabc", StreamPlatform.YOUTUBE)
    outage = [failed] * (FAILED_POLL_OFFLINE_THRESHOLD + YOUTUBE_MISS_THRESHOLD + 1)
    harness.client(StreamPlatform.YOUTUBE, [yt_live("VID1")] + outage + [yt_live("VID2")])

    await harness.run(len(outage) + 2)

    assert harness.events[-1] == ("online", "youtube:UCabc:VID2")


# --- Twitch needs no login for status ----------------------------------------


async def test_expired_twitch_token_does_not_take_twitch_offline(harness):
    from livestream_list.api.twitch import TwitchApiClient
    from livestream_list.core.settings import TwitchSettings

    class _Response:
        def __init__(self, status: int, payload: Any) -> None:
            self.status = status
            self._payload = payload

        async def json(self) -> Any:
            return self._payload

        async def __aenter__(self) -> "_Response":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    class _Session:
        closed = False

        def get(self, url: str, **kwargs: Any) -> _Response:
            return _Response(401, {"status": 401, "message": "invalid access token"})

        def post(self, url: str, **kwargs: Any) -> _Response:
            user = {"login": "streamer", "stream": {"title": "t", "viewersCount": 1}}
            return _Response(200, {"data": {"users": [user]}})

    settings = TwitchSettings()
    settings.access_token = "expired"
    client = TwitchApiClient(settings)
    client._session = _Session()  # type: ignore[assignment]
    harness.monitor._clients[StreamPlatform.TWITCH] = client
    harness.add("streamer", StreamPlatform.TWITCH)

    await harness.run(1)

    (entry,) = harness.monitor.livestreams
    assert entry.live is True
    assert entry.error_message is None
