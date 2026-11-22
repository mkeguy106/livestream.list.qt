# YouTube Multi-Stream Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Support YouTube channels with multiple concurrent livestreams, showing each as its own row in the stream list with independent chat, playback, and notifications.

**Architecture:** Add a `stream_key` property to `Livestream` that includes the `video_id` for YouTube live streams, distinguishing concurrent streams from the same channel. The monitor stores multiple livestream entries per channel (keyed by `stream_key`), and the YouTube API client returns all concurrent streams instead of just one. All downstream consumers (stream list model, playing state, chat tabs, streamlink) switch from `channel.unique_key` to `stream_key`.

**Tech Stack:** Python 3.10+, PySide6, aiohttp, yt-dlp

**Spec:** `docs/superpowers/specs/2026-04-01-youtube-multi-stream-design.md`

---

### Task 1: Add `stream_key` property to Livestream

**Files:**
- Modify: `src/livestream_list/core/models.py:81-283`
- Test: `tests/test_models.py`

- [ ] **Step 1: Write failing tests for `stream_key`**

Add to `tests/test_models.py`:

```python
# --- Livestream.stream_key ---


def test_stream_key_twitch_equals_unique_key():
    """Non-YouTube platforms: stream_key == channel.unique_key."""
    ch = Channel(channel_id="streamer", platform=StreamPlatform.TWITCH)
    ls = Livestream(channel=ch)
    assert ls.stream_key == "twitch:streamer"
    assert ls.stream_key == ch.unique_key


def test_stream_key_kick_equals_unique_key():
    ch = Channel(channel_id="kickuser", platform=StreamPlatform.KICK)
    ls = Livestream(channel=ch)
    assert ls.stream_key == "kick:kickuser"
    assert ls.stream_key == ch.unique_key


def test_stream_key_youtube_no_video_id():
    """YouTube without video_id: stream_key == channel.unique_key."""
    ch = Channel(channel_id="UC1234", platform=StreamPlatform.YOUTUBE)
    ls = Livestream(channel=ch)
    assert ls.stream_key == "youtube:UC1234"
    assert ls.stream_key == ch.unique_key


def test_stream_key_youtube_with_video_id():
    """YouTube with video_id: stream_key includes video_id."""
    ch = Channel(channel_id="UC1234", platform=StreamPlatform.YOUTUBE)
    ls = Livestream(channel=ch, video_id="dQw4w9WgXcQ")
    assert ls.stream_key == "youtube:UC1234:dQw4w9WgXcQ"
    assert ls.stream_key != ch.unique_key


def test_stream_key_youtube_two_streams_differ():
    """Two YouTube streams from same channel have different stream_keys."""
    ch = Channel(channel_id="UC1234", platform=StreamPlatform.YOUTUBE)
    ls1 = Livestream(channel=ch, video_id="video1")
    ls2 = Livestream(channel=ch, video_id="video2")
    assert ls1.stream_key != ls2.stream_key
    assert ls1.channel.unique_key == ls2.channel.unique_key
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_models.py::test_stream_key_twitch_equals_unique_key -v`
Expected: FAIL with `AttributeError: 'Livestream' object has no attribute 'stream_key'`

- [ ] **Step 3: Implement `stream_key` property**

Add to `Livestream` class in `src/livestream_list/core/models.py`, after the `category_url` property (around line 240):

```python
@property
def stream_key(self) -> str:
    """Key that uniquely identifies this stream instance.

    For YouTube with a video_id, includes the video_id to distinguish
    concurrent streams from the same channel. For all other cases,
    falls back to channel.unique_key.
    """
    if self.channel.platform == StreamPlatform.YOUTUBE and self.video_id:
        return f"{self.channel.unique_key}:{self.video_id}"
    return self.channel.unique_key
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_models.py -k stream_key -v`
Expected: All 6 new tests PASS

- [ ] **Step 5: Run full test suite and lint**

Run: `pytest tests/ && ruff check src/ && mypy src/`
Expected: All pass, no regressions

- [ ] **Step 6: Commit**

```bash
git add src/livestream_list/core/models.py tests/test_models.py
git commit -m "Add stream_key property to Livestream for multi-stream support"
```

---

### Task 2: YouTube API client returns multiple concurrent streams

**Files:**
- Modify: `src/livestream_list/api/youtube.py:386-429` (`_get_livestream_scrape`), `670-687` (`get_livestream`), `689-750` (`get_livestreams`)
- Test: `tests/test_youtube_parsing.py`

- [ ] **Step 1: Write failing tests for multi-stream fetching**

Add to `tests/test_youtube_parsing.py` (or create a new test file if more appropriate — check what exists first):

```python
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from livestream_list.core.models import Channel, Livestream, StreamPlatform


@pytest.fixture
def youtube_channel():
    return Channel(channel_id="UC_AP", platform=StreamPlatform.YOUTUBE, display_name="AP")


class TestGetAllConcurrentStreams:
    """Test _get_all_concurrent_streams returns multiple Livestreams."""

    async def test_single_stream_returns_one(self, youtube_channel):
        """Channel with one live stream returns a single-element list."""
        from livestream_list.api.youtube import YouTubeApiClient

        settings = MagicMock()
        settings.use_ytdlp_fallback = False
        client = YouTubeApiClient(settings)

        primary = Livestream(
            channel=youtube_channel, live=True, video_id="vid1", title="Stream 1"
        )

        with patch.object(client, "_get_livestream_scrape", return_value=primary):
            with patch.object(
                client, "_fetch_concurrent_live_video_ids", return_value=["vid1"]
            ):
                result = await client._get_all_concurrent_streams(youtube_channel)

        assert len(result) == 1
        assert result[0].video_id == "vid1"
        await client.close()

    async def test_two_streams_returns_two(self, youtube_channel):
        """Channel with two live streams returns both."""
        from livestream_list.api.youtube import YouTubeApiClient

        settings = MagicMock()
        settings.use_ytdlp_fallback = False
        client = YouTubeApiClient(settings)

        primary = Livestream(
            channel=youtube_channel, live=True, video_id="vid1", title="Stream 1"
        )
        secondary_data = {"videoDetails": {
            "videoId": "vid2", "isLive": True, "isLiveContent": True,
            "title": "Stream 2", "author": "AP", "viewCount": "500",
        }}
        secondary = Livestream(
            channel=youtube_channel, live=True, video_id="vid2", title="Stream 2"
        )

        with patch.object(client, "_get_livestream_scrape", return_value=primary):
            with patch.object(
                client, "_fetch_concurrent_live_video_ids", return_value=["vid1", "vid2"]
            ):
                with patch.object(
                    client, "_fetch_video_player_response", return_value=secondary_data
                ):
                    with patch.object(
                        client, "_extract_livestream_from_data", return_value=secondary
                    ):
                        result = await client._get_all_concurrent_streams(youtube_channel)

        assert len(result) == 2
        video_ids = {ls.video_id for ls in result}
        assert video_ids == {"vid1", "vid2"}
        await client.close()

    async def test_offline_returns_single_offline(self, youtube_channel):
        """Offline channel returns single offline Livestream."""
        from livestream_list.api.youtube import YouTubeApiClient

        settings = MagicMock()
        settings.use_ytdlp_fallback = False
        client = YouTubeApiClient(settings)

        offline = Livestream(channel=youtube_channel, live=False)

        with patch.object(client, "_get_livestream_scrape", return_value=offline):
            result = await client._get_all_concurrent_streams(youtube_channel)

        assert len(result) == 1
        assert result[0].live is False
        await client.close()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_youtube_parsing.py::TestGetAllConcurrentStreams -v`
Expected: FAIL with `AttributeError: 'YouTubeApiClient' object has no attribute '_get_all_concurrent_streams'`

- [ ] **Step 3: Implement `_get_all_concurrent_streams`**

Add new method to `YouTubeApiClient` in `src/livestream_list/api/youtube.py`:

```python
async def _get_all_concurrent_streams(self, channel: Channel) -> list[Livestream]:
    """Get all concurrent livestreams for a YouTube channel.

    Returns a list of Livestream objects — one per concurrent live stream.
    For offline channels, returns a single offline Livestream.
    """
    # Get primary stream via existing path
    primary = await self._get_livestream_scrape(channel)
    if primary is None:
        # Scrape failed entirely, try yt-dlp fallback
        if self._ytdlp_path and self.settings.use_ytdlp_fallback:
            fallback = await self._get_livestream_ytdlp(channel)
            return [fallback]
        return [Livestream(channel=channel, live=False)]

    if not primary.live:
        return [primary]

    # Channel is live — check for additional concurrent streams
    live_ids = await self._fetch_concurrent_live_video_ids(channel.channel_id)
    if len(live_ids) <= 1:
        # Only one stream (or detection failed) — return the primary
        return [primary]

    # Multiple concurrent streams detected
    results: list[Livestream] = [primary]
    additional_ids = [vid for vid in live_ids if vid != primary.video_id]

    for vid in additional_ids:
        data = await self._fetch_video_player_response(vid)
        if data:
            ls = self._extract_livestream_from_data(data, channel)
            if ls and ls.live:
                results.append(ls)

    return results
```

- [ ] **Step 4: Update `get_livestream` to use `_get_all_concurrent_streams`**

The existing `get_livestream` method (line 670) stays as-is — it's used for single-channel adds and returns a single Livestream. No change needed here.

- [ ] **Step 5: Update `get_livestreams` to return multiple streams per channel**

Modify `get_livestreams` in `src/livestream_list/api/youtube.py`. Replace the inner `fetch_with_semaphore` to call `_get_all_concurrent_streams` and flatten results:

```python
async def get_livestreams(self, channels: list[Channel]) -> list[Livestream]:
    """Get livestream status for multiple channels.

    Returns a flat list of Livestream objects. YouTube channels with multiple
    concurrent streams produce multiple entries in the result list.
    """
    if not channels:
        return []

    semaphore = asyncio.Semaphore(self.concurrency)

    async def fetch_with_semaphore(channel: Channel) -> list[Livestream]:
        async with semaphore:
            try:
                return await self._get_all_concurrent_streams(channel)
            except Exception as e:
                logger.error(f"Error fetching {channel.display_name}: {e}")
                return [Livestream(channel=channel, live=False, error_message=str(e))]

    tasks = [fetch_with_semaphore(channel) for channel in channels]
    results = await asyncio.gather(*tasks)

    # Flatten: each channel may have produced multiple Livestreams
    final_results: list[Livestream] = []
    for channel_streams in results:
        final_results.extend(channel_streams)

    # Second pass: fetch full metadata for live channels via yt-dlp
    if self._ytdlp_path:
        live_indices = [i for i, ls in enumerate(final_results) if ls.live]
        if live_indices:
            logger.debug(f"Fetching full metadata for {len(live_indices)} live YT streams")
            ytdlp_semaphore = asyncio.Semaphore(4)

            async def fetch_ytdlp(idx: int) -> tuple[int, Livestream]:
                async with ytdlp_semaphore:
                    ls = final_results[idx]
                    full_ls = await self._get_livestream_ytdlp(ls.channel, video_id=ls.video_id)
                    if full_ls.live and full_ls.start_time:
                        return (idx, full_ls)
                    return (idx, ls)

            ytdlp_tasks = [fetch_ytdlp(idx) for idx in live_indices]
            ytdlp_results = await asyncio.gather(*ytdlp_tasks, return_exceptions=True)

            for ytdlp_result in ytdlp_results:
                if isinstance(ytdlp_result, tuple):
                    idx, ls = ytdlp_result
                    final_results[idx] = ls

    return final_results
```

- [ ] **Step 6: Run tests to verify they pass**

Run: `pytest tests/test_youtube_parsing.py -v`
Expected: All tests PASS (both existing and new)

- [ ] **Step 7: Run lint and type check**

Run: `ruff check src/livestream_list/api/youtube.py && mypy src/`
Expected: PASS

- [ ] **Step 8: Commit**

```bash
git add src/livestream_list/api/youtube.py tests/test_youtube_parsing.py
git commit -m "YouTube API client returns all concurrent livestreams"
```

---

### Task 3: Monitor handles multiple livestreams per channel

**Files:**
- Modify: `src/livestream_list/core/monitor.py:162-224` (refresh), `276-301` (add_channel), `303-311` (remove_channel), `350-355` (remove_channels), `441-460` (serialize), `491-542` (load), `576-594` (trash)

- [ ] **Step 1: Update `refresh()` to key by `stream_key` and handle expand/collapse**

In `src/livestream_list/core/monitor.py`, replace the `refresh` method (lines 162-224):

```python
async def refresh(self) -> None:
    """Refresh all livestream statuses."""
    with self._state_lock:
        if not self._channels:
            return
        channels_snapshot = list(self._channels.values())

    # Group channels by platform
    by_platform: dict[StreamPlatform, list[Channel]] = {}
    for channel in channels_snapshot:
        if channel.platform not in by_platform:
            by_platform[channel.platform] = []
        by_platform[channel.platform].append(channel)

    # Query each platform concurrently
    tasks = []
    for platform, channels in by_platform.items():
        client = self._clients[platform]
        tasks.append(self._query_platform(client, channels))

    results = await asyncio.gather(*tasks, return_exceptions=True)

    # Process results
    all_livestreams: list[Livestream] = []
    for result in results:
        if isinstance(result, BaseException):
            logger.error(f"Platform query error: {result}")
            continue
        all_livestreams.extend(result)

    # Update internal state and fire events
    events_to_fire: list[tuple[str, Livestream]] = []

    with self._state_lock:
        # Track which stream_keys we received per channel (for cleanup)
        new_keys_by_channel: dict[str, set[str]] = {}
        for livestream in all_livestreams:
            channel_key = livestream.channel.unique_key
            new_keys_by_channel.setdefault(channel_key, set()).add(livestream.stream_key)

        # Process incoming livestreams
        for livestream in all_livestreams:
            key = livestream.stream_key
            existing = self._livestreams.get(key)

            if existing:
                went_live = existing.update_from(livestream)
                if went_live:
                    events_to_fire.append(("online", existing))
                elif not livestream.live and existing.live:
                    events_to_fire.append(("offline", existing))
            else:
                self._livestreams[key] = livestream
                if livestream.live:
                    events_to_fire.append(("online", livestream))

        # Cleanup: remove stale YouTube stream_keys that are no longer live
        # (e.g., one of two concurrent streams ended)
        stale_keys: list[str] = []
        for key, ls in list(self._livestreams.items()):
            if ls.channel.platform != StreamPlatform.YOUTUBE:
                continue
            channel_key = ls.channel.unique_key
            if channel_key not in new_keys_by_channel:
                continue  # Channel wasn't refreshed this cycle
            new_keys = new_keys_by_channel[channel_key]
            if key not in new_keys and key != channel_key:
                # This stream_key (with video_id) is no longer in results
                stale_keys.append(key)

        for key in stale_keys:
            stale_ls = self._livestreams.pop(key)
            if stale_ls.live:
                events_to_fire.append(("offline", stale_ls))

    # Fire events outside the lock
    for event_type, livestream in events_to_fire:
        if event_type == "online":
            self._fire_stream_online(livestream)
        else:
            self._fire_stream_offline(livestream)

    # Fire refresh complete
    for callback in self._on_refresh_complete:
        try:
            callback(self.livestreams)
        except Exception as e:
            logger.error(f"Refresh callback error: {e}")
```

- [ ] **Step 2: Update `add_channel()` to use `stream_key`**

In `add_channel` (line 276), change how the initial livestream is stored:

```python
async def add_channel(self, channel_id: str, platform: StreamPlatform) -> Channel | None:
    """Add a channel to monitor."""
    client = self._clients[platform]

    channel = await client.get_channel_info(channel_id)
    if not channel:
        return None

    with self._state_lock:
        if channel.unique_key in self._channels:
            return self._channels[channel.unique_key]
        self._channels[channel.unique_key] = channel

    # Create initial livestream entry
    livestream = await client.get_livestream(channel)

    with self._state_lock:
        self._livestreams[livestream.stream_key] = livestream

    await self._save_channels()
    return channel
```

- [ ] **Step 3: Update `remove_channel()` to remove all stream_keys for the channel**

Replace `remove_channel` (line 303):

```python
async def remove_channel(self, channel: Channel) -> None:
    """Remove a channel from monitoring."""
    key = channel.unique_key

    with self._state_lock:
        self._channels.pop(key, None)
        # Remove all stream_keys for this channel (base key + any with video_id suffix)
        keys_to_remove = [
            k for k in self._livestreams if k == key or k.startswith(key + ":")
        ]
        for k in keys_to_remove:
            self._livestreams.pop(k, None)

    await self._save_channels()
```

- [ ] **Step 4: Update `remove_channels()` similarly**

Replace `remove_channels` (line 350):

```python
def remove_channels(self, keys: list[str]) -> None:
    """Remove multiple channels by their unique keys."""
    with self._state_lock:
        for key in keys:
            self._channels.pop(key, None)
            keys_to_remove = [
                k for k in self._livestreams if k == key or k.startswith(key + ":")
            ]
            for k in keys_to_remove:
                self._livestreams.pop(k, None)
```

- [ ] **Step 5: Update `trash_channels()` to remove all stream_keys**

In `trash_channels` (line 576), change the livestream removal:

```python
def trash_channels(self, keys: list[str]) -> None:
    """Move channels to trash by their unique keys."""
    with self._state_lock:
        for key in keys:
            ch = self._channels.pop(key, None)
            # Remove all stream_keys for this channel
            keys_to_remove = [
                k for k in self._livestreams if k == key or k.startswith(key + ":")
            ]
            for k in keys_to_remove:
                self._livestreams.pop(k, None)
            if ch:
                self._trash.append(
                    {
                        "channel_id": ch.channel_id,
                        "platform": ch.platform.value,
                        "display_name": ch.display_name,
                        "favorite": ch.favorite,
                        "dont_notify": ch.dont_notify,
                        "trashed_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
    self._save_channels_sync()
    self._save_trash()
```

- [ ] **Step 6: Update `_serialize_channels()` to pick best `last_live_time` across stream_keys**

Replace `_serialize_channels` (line 441):

```python
def _serialize_channels(self) -> list[dict[str, Any]]:
    """Serialize channels to a list of dicts for JSON persistence."""
    data = []
    with self._state_lock:
        for ch in self._channels.values():
            ch_data = {
                "channel_id": ch.channel_id,
                "platform": ch.platform.value,
                "display_name": ch.display_name,
                "imported_by": ch.imported_by,
                "dont_notify": ch.dont_notify,
                "favorite": ch.favorite,
                "auto_launch": ch.auto_launch,
                "added_at": ch.added_at.isoformat(),
            }
            # Pick the most recent last_live_time across all stream_keys for this channel
            best_last_live: datetime | None = None
            for key, ls in self._livestreams.items():
                if key == ch.unique_key or key.startswith(ch.unique_key + ":"):
                    if ls.last_live_time:
                        if best_last_live is None or ls.last_live_time > best_last_live:
                            best_last_live = ls.last_live_time
            if best_last_live:
                ch_data["last_live_time"] = best_last_live.isoformat()
            data.append(ch_data)
    return data
```

- [ ] **Step 7: Update `import_follows()` and `add_channel_direct()` to use `stream_key`**

In `import_follows` (line 327), change:
```python
self._livestreams[channel.unique_key] = Livestream(channel=channel)
```
No change needed here — an offline Livestream has `stream_key == channel.unique_key`, so this is already correct.

Same for `add_channel_direct` (line 347) and `restore_from_trash` (line 614) — offline Livestreams have `stream_key == channel.unique_key`.

- [ ] **Step 8: Run lint and type check**

Run: `ruff check src/livestream_list/core/monitor.py && mypy src/`
Expected: PASS

- [ ] **Step 9: Commit**

```bash
git add src/livestream_list/core/monitor.py
git commit -m "Monitor supports multiple livestreams per YouTube channel"
```

---

### Task 4: Stream list model uses `stream_key`

**Files:**
- Modify: `src/livestream_list/gui/stream_list/stream_model.py`

- [ ] **Step 1: Replace all `channel.unique_key` with `stream_key` in `StreamListModel`**

In `src/livestream_list/gui/stream_list/stream_model.py`, replace every occurrence of `channel.unique_key` with `stream_key`. There are occurrences at lines 55, 57, 70, 85, 114, 143, 160, 175, 194.

Use find-and-replace: `livestream.channel.unique_key` → `livestream.stream_key` and `stream.channel.unique_key` → `stream.stream_key` and `s.channel.unique_key` → `s.stream_key`.

The affected lines:

```python
# line 55 (data method - PlayingRole)
return livestream.stream_key in self._playing_keys

# line 57 (data method - SelectionRole)
return livestream.stream_key in self._selected_keys

# line 70 (set_streams - cleanup selected keys)
current_keys = {s.stream_key for s in streams}

# line 85 (update_streams_in_place - key comparison)
if stream.stream_key != self._streams[i].stream_key:

# line 114 (update_playing_keys - find changed rows)
if stream.stream_key in changed_keys:

# line 143 (toggle_selection)
key = self._streams[row].stream_key

# line 160 (set_selected)
key = self._streams[row].stream_key

# line 175 (select_all)
self._selected_keys = {s.stream_key for s in self._streams}

# line 194 (select_range)
self._selected_keys.add(self._streams[i].stream_key)
```

- [ ] **Step 2: Run lint and type check**

Run: `ruff check src/livestream_list/gui/stream_list/stream_model.py && mypy src/`
Expected: PASS

- [ ] **Step 3: Commit**

```bash
git add src/livestream_list/gui/stream_list/stream_model.py
git commit -m "Stream list model uses stream_key for multi-stream support"
```

---

### Task 5: Main window uses `stream_key` for playing state and sort

**Files:**
- Modify: `src/livestream_list/gui/main_window.py`

- [ ] **Step 1: Update `_populate_list` key tracking (line 824)**

Change:
```python
new_keys = [ls.channel.unique_key for ls in livestreams]
```
to:
```python
new_keys = [ls.stream_key for ls in livestreams]
```

- [ ] **Step 2: Update sort key in `_get_filtered_sorted_livestreams` (line 779)**

Change:
```python
is_playing = 0 if ls.channel.unique_key in playing_keys else 1
```
to:
```python
is_playing = 0 if ls.stream_key in playing_keys else 1
```

- [ ] **Step 3: Update context menu playing check (line 1280)**

Change:
```python
is_playing = self._stream_model and channel.unique_key in self._stream_model._playing_keys
```
to:
```python
is_playing = self._stream_model and livestream.stream_key in self._stream_model._playing_keys
```

- [ ] **Step 4: Update stop stream in context menu (line 1283)**

Change:
```python
stop_action.triggered.connect(lambda: self._on_stop_stream(channel.unique_key))
```
to:
```python
stop_action.triggered.connect(lambda: self._on_stop_stream(livestream.stream_key))
```

- [ ] **Step 5: Update console window key (line 1128)**

Change:
```python
livestream.channel.unique_key,
```
to:
```python
livestream.stream_key,
```

- [ ] **Step 6: Update auto-play sort filter (line 1709)**

Change:
```python
and self.app.streamlink.is_playing(livestream.channel.unique_key)
```
to:
```python
and self.app.streamlink.is_playing(livestream.stream_key)
```

- [ ] **Step 7: Keep channel-level operations unchanged**

The following lines use `channel.unique_key` and should NOT change because they are channel-level operations (favorite, auto-launch, notification settings):
- Line 1308: `_on_toggle_favorite(channel.unique_key)` — KEEP
- Line 1312: `_on_toggle_auto_launch(channel.unique_key)` — KEEP

- [ ] **Step 8: Run lint and type check**

Run: `ruff check src/livestream_list/gui/main_window.py && mypy src/`
Expected: PASS

- [ ] **Step 9: Commit**

```bash
git add src/livestream_list/gui/main_window.py
git commit -m "Main window uses stream_key for playing state and sort"
```

---

### Task 6: Streamlink launcher uses `stream_key`

**Files:**
- Modify: `src/livestream_list/core/streamlink.py:373`

- [ ] **Step 1: Update `launch()` to use `stream_key`**

In `src/livestream_list/core/streamlink.py`, line 373, change:
```python
channel_key = livestream.channel.unique_key
```
to:
```python
channel_key = livestream.stream_key
```

This is the only change needed. The `is_playing()`, `stop_stream()`, `get_playing_streams()` methods all take string keys and are agnostic — they'll work with the new `stream_key` format.

- [ ] **Step 2: Run lint and type check**

Run: `ruff check src/livestream_list/core/streamlink.py && mypy src/`
Expected: PASS

- [ ] **Step 3: Commit**

```bash
git add src/livestream_list/core/streamlink.py
git commit -m "Streamlink launcher uses stream_key for per-stream tracking"
```

---

### Task 7: App auto-launch uses `stream_key`

**Files:**
- Modify: `src/livestream_list/gui/app.py:509`

- [ ] **Step 1: Update auto-launch playing check**

In `src/livestream_list/gui/app.py`, line 509, change:
```python
if not self.streamlink.is_playing(livestream.channel.unique_key):
```
to:
```python
if not self.streamlink.is_playing(livestream.stream_key):
```

- [ ] **Step 2: Run lint and type check**

Run: `ruff check src/livestream_list/gui/app.py && mypy src/`
Expected: PASS

- [ ] **Step 3: Commit**

```bash
git add src/livestream_list/gui/app.py
git commit -m "Auto-launch uses stream_key for per-stream tracking"
```

---

### Task 8: Chat window uses `stream_key` for tab deduplication

**Files:**
- Modify: `src/livestream_list/gui/chat/chat_window.py`

- [ ] **Step 1: Update `open_chat()` to use `stream_key`**

In `src/livestream_list/gui/chat/chat_window.py`, in the `open_chat` method (line 785), change:
```python
channel_key = livestream.channel.unique_key
```
to:
```python
channel_key = livestream.stream_key
```

- [ ] **Step 2: Update `ChatManager.open_chat()` to use `stream_key`**

In `src/livestream_list/chat/manager.py`, line 254, change:
```python
channel_key = livestream.channel.unique_key
```
to:
```python
channel_key = livestream.stream_key
```

This affects the key used for `self._connections`, `self._web_chat_keys`, `self._livestreams`, and the `chat_opened` signal emission (lines 254-283). The signal carries `channel_key` to `ChatWindow._on_chat_opened()`, so both sides will now use `stream_key`.

- [ ] **Step 3: Run lint and type check**

Run: `ruff check src/livestream_list/gui/chat/chat_window.py && mypy src/`
Expected: PASS

- [ ] **Step 4: Commit**

```bash
git add src/livestream_list/gui/chat/chat_window.py src/livestream_list/chat/manager.py
git commit -m "Chat window uses stream_key for tab deduplication"
```

---

### Task 9: Integration test and manual verification

**Files:**
- Test: `tests/test_models.py`

- [ ] **Step 1: Run full test suite**

Run: `pytest tests/ -v`
Expected: All tests PASS

- [ ] **Step 2: Run full lint and type check**

Run: `ruff check src/ && ruff format --check src/ && mypy src/`
Expected: PASS

- [ ] **Step 3: Manual smoke test**

Launch the app and verify:
```bash
pkill -9 -f livestream-list-qt 2>/dev/null; sleep 0.5
.venv/bin/livestream-list-qt 2>&1 &
```

1. Add a YouTube channel known to have multiple concurrent streams (e.g., `@AssociatedPress` if still multi-streaming, or any news channel with concurrent feeds)
2. Verify both streams appear as separate rows in the stream list
3. Verify each row shows a different title
4. Verify right-clicking each row and opening chat opens separate chat tabs
5. Verify launching playback on one stream doesn't affect the other
6. Verify that when one stream ends, it disappears and the other stays
7. Verify that when all streams end, one offline row remains
8. Verify Twitch/Kick/Chaturbate channels are unaffected

- [ ] **Step 4: Final commit (if any fixups needed)**

```bash
git add -A
git commit -m "Fix integration issues from multi-stream testing"
```
