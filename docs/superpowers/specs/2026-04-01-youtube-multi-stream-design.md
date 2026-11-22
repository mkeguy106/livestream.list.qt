# YouTube Multi-Stream Support

## Problem

YouTube channels can have multiple concurrent livestreams (e.g., `@AssociatedPress` running two simultaneous feeds). The app currently enforces a strict 1:1 mapping between channels and livestreams, so only one stream per channel is ever displayed. The YouTube API client already detects concurrent streams via `_fetch_concurrent_live_video_ids()` but discards all but one.

## Design Decisions

- Each concurrent stream appears as its own row in the stream list
- The channel remains the persistent entity (one offline row when nothing is live, expands to N rows when N streams are live)
- Each stream row is fully independent: own chat tab, own player launch, own notifications
- Other platforms (Twitch, Kick, Chaturbate) are unaffected

## Approach: Composite Stream Key

Introduce a `stream_key` property on `Livestream` that extends `channel.unique_key` with the `video_id` when present. This becomes the primary key for stream-level state throughout the app.

### Key Format

| State | Key |
|-------|-----|
| YouTube live (has video_id) | `youtube:{channel_id}:{video_id}` |
| YouTube offline (no video_id) | `youtube:{channel_id}` |
| All other platforms | `{platform}:{channel_id}` (unchanged) |

### Storage Model

- `_channels` dict: keyed by `channel.unique_key` (unchanged, 1:1 with channels)
- `_livestreams` dict: re-keyed by `stream_key` (allows N entries per channel for YouTube)

## Changes by File

### `core/models.py`

Add `stream_key` property to `Livestream`:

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

### `api/youtube.py`

Change `get_livestreams()` to return multiple `Livestream` objects per channel when concurrent streams are detected:

1. Primary path (HTML scraping of `/live` page) returns the first stream as before
2. Call `_fetch_concurrent_live_video_ids()` to get all live video IDs
3. For each additional video_id beyond the first, fetch metadata and build a Livestream
4. Return all Livestreams for the channel (not just one)

The existing `_fetch_concurrent_live_video_ids()` and metadata-fetching infrastructure is reused.

### `core/monitor.py`

#### Refresh Logic

The `refresh()` method changes to handle stream expansion/collapse:

1. **Before processing**: snapshot current YouTube stream_keys per channel_key (to detect ended streams)
2. **Processing**: key incoming livestreams by `stream_key` instead of `channel.unique_key`
3. **After processing**: for each YouTube channel, any stream_keys that existed before but are absent from new results are ended streams -- fire `on_stream_offline` and remove them
4. **Collapse**: if a YouTube channel has zero live streams, ensure exactly one offline placeholder remains keyed by `channel.unique_key`

#### Channel Management

`add_channel()`, `remove_channel()`, `trash_channels()`, `restore_from_trash()`: these still operate on `channel.unique_key`. When removing a channel, also remove all stream_keys that start with that channel's unique_key prefix.

#### Serialization

`_serialize_channels()` and `_load_channels()`: channels.json persists channels only (unchanged). `last_live_time` picks the most recent across all stream_keys for a channel.

### `gui/stream_list/stream_model.py`

Replace `channel.unique_key` with `stream_key` throughout:

- `_playing_keys` and `_selected_keys` use `stream_key`
- `update_streams_in_place()` compares by `stream_key`
- `set_streams()` cleans selected keys by `stream_key`
- `toggle_selection()`, `set_selected()`, `select_all()`, `select_range()` use `stream_key`
- `data()` returns playing/selection state by `stream_key`

### `gui/main_window.py`

Use `stream_key` for:

- Playing state tracking (`_playing_streams` set)
- Launch targets (streamlink/yt-dlp launch uses `stream_key` to track which specific stream is playing)
- Right-click context menu actions operate on the specific stream row

### `gui/chat/chat_window.py`

Use `stream_key` for tab deduplication. Opening chat on a YouTube stream row creates a tab keyed by `stream_key` (which includes the video_id), so each concurrent stream gets its own chat tab.

### `gui/app.py`

Use `stream_key` where it currently uses `unique_key` for stream-level operations (auto-launch, playing state signals).

## Display

No changes to display_name. Multiple streams from the same channel naturally differentiate by their title, which is already shown in all UI styles. The stream rows will show the same channel name but different titles/viewer counts.

## Notifications

Each new `stream_key` that goes live fires `on_stream_online` independently. If AP starts a second concurrent stream, the user gets a notification for it.

## What Doesn't Change

- Channel persistence (channels.json) -- channels are the persistent entity
- Other platforms (Twitch, Kick, Chaturbate) -- `stream_key` falls through to `channel.unique_key`
- Channel management UI (add, remove, favorite, dont_notify, auto_launch) -- these are channel-level
- Theme system, emote system, spellcheck -- no interaction
