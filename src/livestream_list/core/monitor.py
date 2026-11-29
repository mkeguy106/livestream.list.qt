"""Stream monitoring service."""

import asyncio
import contextlib
import json
import logging
import os
import tempfile
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..api.base import BaseApiClient, describe_error
from ..api.chaturbate import ChaturbateApiClient
from ..api.kick import KickApiClient
from ..api.twitch import TwitchApiClient
from ..api.youtube import YouTubeApiClient
from .models import Channel, Livestream, StreamPlatform
from .settings import Settings, get_data_dir

logger = logging.getLogger(__name__)

# Debounce delay for saving channels (in seconds)
SAVE_DEBOUNCE_DELAY = 2.0

# Number of consecutive refreshes a YouTube concurrent-stream video_id must be
# missing before we declare it offline. Protects against transient YouTube
# scrape failures (HTTP timeouts, parse errors) causing a real live stream to
# be removed and then re-notified when the next refresh succeeds.
YOUTUBE_MISS_THRESHOLD = 2

# Consecutive failed polls after which a live channel is shown offline.
#
# A poll result that carries an error means "could not ask", not "the stream
# ended", so the channel keeps the state it had: applying it as offline flipped
# every live channel of a platform on one blip (resume from suspend, a 5xx),
# and the next good poll then re-notified and re-auto-launched all of them.
# But a row cannot claim "live" for ever on no evidence. At the default 60s
# refresh, 3 holds the state through about two minutes of failures, which
# covers a resume or a short outage, and shows offline on the third. It is a
# count of polls rather than a time span, like YOUTUBE_MISS_THRESHOLD.
FAILED_POLL_OFFLINE_THRESHOLD = 3

# The longest one platform's status lookup may take before it is abandoned for
# this refresh and its channels are treated as a failed poll. A refresh is only
# finished when every platform has answered, so without a limit one hung
# platform kept all of them from being refreshed again (the Chaturbate fallback
# once took four minutes; hung Kick connections could take over twenty).
#
# It is a backstop against hangs, not a performance target, so it is generous:
# abandoning a platform that is merely slow would lose its statuses every time.
# The allowance grows with the channel count for the same reason. A large
# YouTube list legitimately takes a minute or more.
PLATFORM_REFRESH_TIMEOUT = 120.0
PLATFORM_REFRESH_TIMEOUT_PER_CHANNEL = 0.5


def platform_deadline(channel_count: int) -> float:
    """Seconds one platform may spend on a refresh of this many channels."""
    return max(PLATFORM_REFRESH_TIMEOUT, PLATFORM_REFRESH_TIMEOUT_PER_CHANNEL * channel_count)


def _write_json_atomic(path: Path, data: Any) -> None:
    """Write JSON so a crash leaves the old file or the new one, never part of one.

    Opening the real file for writing truncates it first, so a crash, a power
    cut or a full disk part-way through left it empty or cut short.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _keep_unreadable_copy(path: Path) -> Path | None:
    """Copy a file that could not be read in full to "<name>.corrupt-<time>".

    Returns the copy, or None if none could be made. A file that already has
    an identical copy is not copied again, so a file that stays broken does
    not gain one more copy on every launch.
    """
    try:
        content = path.read_bytes()
        for existing in path.parent.glob(f"{path.name}.corrupt-*"):
            if existing.read_bytes() == content:
                return existing
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.corrupt-{stamp}")
        suffix = 1
        while backup.exists():
            suffix += 1
            backup = path.with_name(f"{path.name}.corrupt-{stamp}-{suffix}")
        backup.write_bytes(content)
        return backup
    except OSError as e:
        logger.error(f"Could not keep a copy of {path}: {e}")
        return None


class StreamMonitor:
    """
    Central service for monitoring livestreams across platforms.
    Handles channel persistence, periodic refreshing, and event notifications.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._channels: dict[str, Channel] = {}
        self._livestreams: dict[str, Livestream] = {}
        self._clients: dict[StreamPlatform, BaseApiClient] = {}
        self._running = False
        self._refresh_task: asyncio.Task[None] | None = None

        # Event callbacks
        self._on_stream_online: list[Callable[[Livestream], None]] = []
        self._on_stream_offline: list[Callable[[Livestream], None]] = []
        self._on_refresh_complete: list[Callable[[list[Livestream]], None]] = []

        # Trash bin for deleted channels
        self._trash: list[dict[str, Any]] = []

        # Track initial load to suppress startup notifications
        self._initial_load_complete = False

        # Consecutive-miss counters for YouTube concurrent-stream keys
        # (keyed by stream_key with :video_id suffix). A stream_key is only
        # removed after YOUTUBE_MISS_THRESHOLD consecutive misses, which
        # absorbs transient YouTube scrape failures.
        self._youtube_miss_counts: dict[str, int] = {}

        # Consecutive failed polls per channel (keyed by unique_key); see
        # FAILED_POLL_OFFLINE_THRESHOLD.
        self._failed_polls: dict[str, int] = {}

        # Streams that were shown offline only because polls kept failing:
        # stream_key -> (channel unique_key, start time of that broadcast).
        # If the same broadcast is still running when polls work again, it
        # never went offline, so it must not notify or auto-launch again.
        self._lost_broadcasts: dict[str, tuple[str, datetime | None]] = {}

        # Debounced save mechanism
        self._save_timer: threading.Timer | None = None
        self._save_lock = threading.Lock()
        self._pending_save = False

        # Lock for protecting channel/livestream state from concurrent access
        self._state_lock = threading.RLock()

        # Serializes writes of channels.json and trash.json. Saves come from
        # worker threads, the debounce timer thread and the GUI thread.
        self._file_lock = threading.Lock()

        # Set when channels.json could be neither read nor copied aside.
        # Saving would then replace the only copy of the user's channel list
        # with whatever little was loaded, so saves are refused instead.
        self._channels_file_blocked = False

        # Initialize API clients
        self._init_clients()

    def _init_clients(self) -> None:
        """Initialize API clients for each platform."""
        self._clients[StreamPlatform.TWITCH] = TwitchApiClient(self.settings.twitch)
        self._clients[StreamPlatform.YOUTUBE] = YouTubeApiClient(
            self.settings.youtube,
            concurrency=self.settings.performance.youtube_concurrency,
        )
        self._clients[StreamPlatform.KICK] = KickApiClient(
            self.settings.kick,
            concurrency=self.settings.performance.kick_concurrency,
        )
        self._clients[StreamPlatform.CHATURBATE] = ChaturbateApiClient(self.settings.chaturbate)

    @property
    def channels(self) -> list[Channel]:
        """Get all monitored channels (thread-safe snapshot)."""
        with self._state_lock:
            return list(self._channels.values())

    @property
    def livestreams(self) -> list[Livestream]:
        """Get all livestreams (live and offline) (thread-safe snapshot)."""
        with self._state_lock:
            return self._listed_livestreams()

    @property
    def live_streams(self) -> list[Livestream]:
        """Get only live streams (thread-safe snapshot)."""
        with self._state_lock:
            return [s for s in self._listed_livestreams() if s.live]

    def _listed_livestreams(self) -> list[Livestream]:
        """One entry per stream, without a channel's placeholder while it is live.

        A live YouTube stream is stored under "youtube:<id>:<video_id>", next to
        the channel's own "youtube:<id>" entry, which stays behind to hold the
        row while the channel is offline. That entry is not refreshed while a
        video is live, so listing both showed the channel twice: once live and
        once as a stale offline row. Caller must hold the state lock.
        """
        channels_with_streams = {
            ls.channel.unique_key
            for key, ls in self._livestreams.items()
            if key != ls.channel.unique_key
        }
        return [ls for key, ls in self._livestreams.items() if key not in channels_with_streams]

    def get_client(self, platform: StreamPlatform) -> BaseApiClient:
        """Get the API client for a platform."""
        return self._clients[platform]

    def on_stream_online(self, callback: Callable[[Livestream], None]) -> None:
        """Register a callback for when a stream goes online."""
        self._on_stream_online.append(callback)

    def on_stream_offline(self, callback: Callable[[Livestream], None]) -> None:
        """Register a callback for when a stream goes offline."""
        self._on_stream_offline.append(callback)

    def on_refresh_complete(self, callback: Callable[[list[Livestream]], None]) -> None:
        """Register a callback for when a refresh cycle completes."""
        self._on_refresh_complete.append(callback)

    async def initialize(self) -> None:
        """Initialize the monitor service."""
        # Load saved channels
        await self._load_channels()

        # Authorize API clients
        for platform, client in self._clients.items():
            if self._has_channels_for_platform(platform):
                if not await client.is_authorized():
                    try:
                        await client.authorize()
                    except Exception as e:
                        logger.error(f"Failed to authorize {client.name}: {e}")

        # Initial refresh (notifications suppressed)
        await self.refresh()

        # Mark initial load complete - subsequent refreshes will send notifications
        self._initial_load_complete = True

    async def start(self) -> None:
        """Start the monitoring loop."""
        if self._running:
            return

        self._running = True
        self._refresh_task = asyncio.create_task(self._refresh_loop())

    async def stop(self) -> None:
        """Stop the monitoring loop."""
        self._running = False

        if self._refresh_task:
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except asyncio.CancelledError:
                pass

        # Close API clients
        for client in self._clients.values():
            await client.close()

    async def _refresh_loop(self) -> None:
        """Main refresh loop."""
        while self._running:
            try:
                await asyncio.sleep(self.settings.refresh_interval)
                await self.refresh()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in refresh loop: {e}")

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

        # Query each platform concurrently, and apply each one's results as
        # soon as it answers. Waiting for all of them made every platform as
        # slow as the slowest: nothing was published, and no notification
        # sent, until the last one finished.
        tasks = [
            asyncio.ensure_future(self._query_platform_within_deadline(self._clients[p], chans))
            for p, chans in by_platform.items()
        ]
        try:
            for next_finished in asyncio.as_completed(tasks):
                try:
                    results = await next_finished
                except Exception as e:
                    logger.error(f"Platform query error: {describe_error(e)}")
                    continue
                self._apply_results(results)
        finally:
            for task in tasks:
                task.cancel()

        # Fire refresh complete
        for callback in self._on_refresh_complete:
            try:
                callback(self.livestreams)
            except Exception as e:
                logger.error(f"Refresh callback error: {e}")

    def _apply_results(self, results: list[Livestream]) -> None:
        """Apply one platform's poll results to the shared state and fire events."""
        events_to_fire: list[tuple[str, Livestream]] = []

        with self._state_lock:
            # Track which stream_keys we received per channel (for cleanup)
            new_keys_by_channel: dict[str, set[str]] = {}

            for livestream in results:
                channel_key = livestream.channel.unique_key
                key = livestream.stream_key

                # Removed while the request was in flight. Applying the result
                # would bring the row back as a ghost that notifies now and is
                # never refreshed again.
                if channel_key not in self._channels:
                    self._failed_polls.pop(channel_key, None)
                    continue

                failed = bool(livestream.error_message) and not livestream.live
                if failed:
                    failures = self._failed_polls.get(channel_key, 0) + 1
                    self._failed_polls[channel_key] = failures
                    if failures < FAILED_POLL_OFFLINE_THRESHOLD and self._hold_live_state(
                        livestream
                    ):
                        continue
                else:
                    self._failed_polls.pop(channel_key, None)

                new_keys_by_channel.setdefault(channel_key, set()).add(key)

                # Is this the broadcast that failed polls took offline?
                resumed = False
                if not failed and key in self._lost_broadcasts:
                    _, lost_start = self._lost_broadcasts.pop(key)
                    # A YouTube key names the video. Elsewhere the start time
                    # is what tells one broadcast from the next.
                    resumed = livestream.live and (
                        key != channel_key
                        or (lost_start is not None and lost_start == livestream.start_time)
                    )

                existing = self._livestreams.get(key)

                if existing:
                    was_live = existing.live
                    previous_start = existing.start_time
                    went_live = existing.update_from(livestream)
                    if went_live:
                        if not resumed:
                            events_to_fire.append(("online", existing))
                    elif was_live and not existing.live:
                        if failed:
                            self._lost_broadcasts[key] = (channel_key, previous_start)
                        events_to_fire.append(("offline", existing))
                else:
                    self._livestreams[key] = livestream
                    if livestream.live and not resumed:
                        events_to_fire.append(("online", livestream))

            # Cleanup: remove stale YouTube stream_keys that are no longer live
            # (e.g., one of two concurrent streams ended). A stream_key is
            # only considered stale after YOUTUBE_MISS_THRESHOLD consecutive
            # misses to tolerate transient scrape failures that would
            # otherwise trigger duplicate online notifications.
            stale_keys: list[str] = []
            for key, ls in list(self._livestreams.items()):
                if ls.channel.platform != StreamPlatform.YOUTUBE:
                    continue
                channel_key = ls.channel.unique_key
                if channel_key not in new_keys_by_channel:
                    continue  # Channel wasn't refreshed this cycle
                new_keys = new_keys_by_channel[channel_key]
                if key == channel_key:
                    continue  # Never reap the bare channel key here
                if key in new_keys:
                    # Present this cycle — reset miss counter
                    self._youtube_miss_counts.pop(key, None)
                    continue
                # Missing this cycle — increment miss counter
                misses = self._youtube_miss_counts.get(key, 0) + 1
                if misses >= YOUTUBE_MISS_THRESHOLD:
                    stale_keys.append(key)
                else:
                    self._youtube_miss_counts[key] = misses
                    logger.debug(
                        "YouTube stream %s missing (%d/%d), keeping in state",
                        key,
                        misses,
                        YOUTUBE_MISS_THRESHOLD,
                    )

            for key in stale_keys:
                stale_ls = self._livestreams.pop(key)
                self._youtube_miss_counts.pop(key, None)
                channel_key = stale_ls.channel.unique_key
                if stale_ls.live:
                    if channel_key in self._failed_polls:
                        self._lost_broadcasts[key] = (channel_key, stale_ls.start_time)
                    events_to_fire.append(("offline", stale_ls))

                # "Last seen" lived only on the entry being dropped. Hand it to
                # the channel's own entry, which is the one left to show it.
                last_live = stale_ls.last_live_time
                if last_live is None and stale_ls.live:
                    last_live = datetime.now(timezone.utc)
                if last_live is not None:
                    channel_entry = self._livestreams.get(channel_key)
                    if channel_entry is None:
                        channel_entry = Livestream(channel=stale_ls.channel)
                        self._livestreams[channel_key] = channel_entry
                    channel_entry.last_live_time = last_live

            # A channel that answered has nothing left to resume: whatever is
            # not live in this answer did end.
            for key, (channel_key, _) in list(self._lost_broadcasts.items()):
                answered = channel_key in new_keys_by_channel
                if channel_key not in self._channels or (
                    answered and channel_key not in self._failed_polls
                ):
                    del self._lost_broadcasts[key]

        # Fire events outside the lock
        for event_type, livestream in events_to_fire:
            if event_type == "online":
                self._fire_stream_online(livestream)
            else:
                self._fire_stream_offline(livestream)

    def _hold_live_state(self, failed: Livestream) -> bool:
        """Keep a channel's live entries as they are through a failed poll.

        Records the error on them so it can still be reported. Returns False
        when the channel has no live entry, in which case there is nothing to
        protect and the result is applied as usual. Caller must hold the state
        lock.
        """
        channel_key = failed.channel.unique_key
        if failed.channel.platform == StreamPlatform.YOUTUBE:
            prefix = channel_key + ":"
            entries = [
                ls
                for key, ls in self._livestreams.items()
                if key == channel_key or key.startswith(prefix)
            ]
        else:
            entry = self._livestreams.get(channel_key)
            entries = [entry] if entry else []

        held = False
        for ls in entries:
            if ls.live:
                ls.error_message = failed.error_message
                held = True
        return held

    async def _query_platform_within_deadline(
        self, client: BaseApiClient, channels: list[Channel]
    ) -> list[Livestream]:
        """Query a platform, giving up when it overruns its deadline."""
        deadline = platform_deadline(len(channels))
        try:
            return await asyncio.wait_for(self._query_platform(client, channels), deadline)
        except asyncio.TimeoutError:
            logger.warning(f"{client.name} did not answer within {deadline:.0f}s, skipping it")
            return [
                Livestream(
                    channel=ch,
                    live=False,
                    error_message=f"{client.name} refresh timed out",
                )
                for ch in channels
            ]

    async def _query_platform(
        self, client: BaseApiClient, channels: list[Channel]
    ) -> list[Livestream]:
        """Query a platform for livestream status."""
        try:
            if not await client.ready_for_status():
                # Return offline status for all channels
                return [
                    Livestream(
                        channel=ch,
                        live=False,
                        error_message=f"{client.name} not authorized",
                    )
                    for ch in channels
                ]

            return await client.get_livestreams(channels)
        except Exception as e:
            logger.error(f"Error querying {client.name}: {describe_error(e)}")
            return [
                Livestream(channel=ch, live=False, error_message=describe_error(e))
                for ch in channels
            ]

    def _fire_stream_online(self, livestream: Livestream) -> None:
        """Fire stream online callbacks."""
        # Suppress notifications during initial startup
        if not self._initial_load_complete:
            return

        if livestream.channel.dont_notify:
            return

        for callback in self._on_stream_online:
            try:
                callback(livestream)
            except Exception as e:
                logger.error(f"Stream online callback error: {e}")

    def _fire_stream_offline(self, livestream: Livestream) -> None:
        """Fire stream offline callbacks."""
        for callback in self._on_stream_offline:
            try:
                callback(livestream)
            except Exception as e:
                logger.error(f"Stream offline callback error: {e}")

    def _has_channels_for_platform(self, platform: StreamPlatform) -> bool:
        """Check if we have any channels for a platform."""
        with self._state_lock:
            return any(c.platform == platform for c in self._channels.values())

    async def add_channel(self, channel_id: str, platform: StreamPlatform) -> Channel | None:
        """Add a channel to monitor."""
        client = self._clients[platform]

        # Verify the channel exists
        channel = await client.get_channel_info(channel_id)
        if not channel:
            return None

        with self._state_lock:
            # Check for duplicates
            if channel.unique_key in self._channels:
                return self._channels[channel.unique_key]

            self._channels[channel.unique_key] = channel

        # Create initial livestream entry
        livestream = await client.get_livestream(channel)

        with self._state_lock:
            self._livestreams[livestream.stream_key] = livestream

        # Save to disk
        await self._save_channels()

        return channel

    async def remove_channel(self, channel: Channel) -> None:
        """Remove a channel from monitoring."""
        key = channel.unique_key

        with self._state_lock:
            self._channels.pop(key, None)
            # Remove all stream_keys for this channel (base key + any with video_id suffix)
            keys_to_remove = [k for k in self._livestreams if k == key or k.startswith(key + ":")]
            for k in keys_to_remove:
                self._livestreams.pop(k, None)
                self._youtube_miss_counts.pop(k, None)

        await self._save_channels()

    async def import_follows(self, username: str, platform: StreamPlatform) -> list[Channel]:
        """Import followed channels for a user."""
        client = self._clients[platform]

        try:
            channels = await client.get_followed_channels(username)
        except NotImplementedError:
            return []

        added: list[Channel] = []
        with self._state_lock:
            for channel in channels:
                if channel.unique_key not in self._channels:
                    self._channels[channel.unique_key] = channel
                    self._livestreams[channel.unique_key] = Livestream(channel=channel)
                    added.append(channel)

        if added:
            await self._save_channels()
            await self.refresh()

        return added

    def add_channel_direct(self, channel: Channel) -> bool:
        """Add a channel directly without API verification.

        Used for import operations where the channel data is already known.
        Returns True if the channel was added (not a duplicate).
        """
        key = channel.unique_key
        with self._state_lock:
            if key in self._channels:
                return False
            self._channels[key] = channel
            self._livestreams[key] = Livestream(channel=channel)
            return True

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

    def has_channel(self, key: str) -> bool:
        """Check if a channel exists by its unique key."""
        with self._state_lock:
            return key in self._channels

    def reset_all_sessions(self) -> None:
        """Forget the calling thread's API client sessions.

        Call before running async operations in a new event loop. Sessions in
        use by other worker threads are not touched.
        """
        for client in self._clients.values():
            client.reset_session()

    async def close_all_sessions(self) -> None:
        """Close the API client sessions that belong to the running event loop."""
        for client in self._clients.values():
            await client.close()

    async def load_channels(self) -> None:
        """Public method to load channels from disk."""
        await self._load_channels()

    def set_initial_load_complete(self) -> None:
        """Mark initial load as complete, enabling notifications."""
        self._initial_load_complete = True

    def suppress_notifications(self) -> None:
        """Temporarily suppress stream online notifications."""
        self._initial_load_complete = False

    def resume_notifications(self) -> None:
        """Resume stream online notifications after suppression."""
        self._initial_load_complete = True

    def set_dont_notify(self, channel: Channel, dont_notify: bool) -> None:
        """Set the notification preference for a channel."""
        with self._state_lock:
            if channel.unique_key in self._channels:
                self._channels[channel.unique_key].dont_notify = dont_notify
        self._schedule_debounced_save()

    def set_favorite(self, channel: Channel, favorite: bool) -> None:
        """Set the favorite status for a channel."""
        with self._state_lock:
            if channel.unique_key in self._channels:
                self._channels[channel.unique_key].favorite = favorite
        self._schedule_debounced_save()

    def set_auto_launch(self, channel: Channel, auto_launch: bool) -> None:
        """Set the auto-launch status for a channel."""
        with self._state_lock:
            if channel.unique_key in self._channels:
                self._channels[channel.unique_key].auto_launch = auto_launch
        self._schedule_debounced_save()

    def _schedule_debounced_save(self) -> None:
        """Schedule a debounced save operation.

        This prevents excessive disk writes when multiple flag changes happen
        in quick succession (e.g., bulk operations).
        """
        with self._save_lock:
            # Cancel existing timer if any
            if self._save_timer is not None:
                self._save_timer.cancel()

            self._pending_save = True

            # Schedule new save after delay
            self._save_timer = threading.Timer(SAVE_DEBOUNCE_DELAY, self._execute_debounced_save)
            self._save_timer.daemon = True
            self._save_timer.start()

    def _execute_debounced_save(self) -> None:
        """Execute the debounced save synchronously."""
        with self._save_lock:
            if not self._pending_save:
                return
            self._pending_save = False
            self._save_timer = None

        # Save synchronously (this runs in timer thread)
        self._save_channels_sync()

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

    def _write_channels(self) -> None:
        """Write channels.json. Raises if it cannot, or must not, be written."""
        # Serialize inside the lock: whichever save runs last then also holds
        # the newest state, so an older snapshot cannot land on top of it.
        with self._file_lock:
            if self._channels_file_blocked:
                raise OSError(
                    "channels.json could not be read or copied aside, so it is not being saved over"
                )
            _write_json_atomic(get_data_dir() / "channels.json", self._serialize_channels())

    def _save_channels_sync(self) -> None:
        """Save channels to disk synchronously."""
        try:
            self._write_channels()
        except Exception as e:
            logger.error(f"Error saving channels: {e}")

    def flush_pending_save(self) -> None:
        """Immediately save any pending changes.

        Call this on application shutdown to ensure no data is lost.
        """
        with self._save_lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None

            if self._pending_save:
                self._pending_save = False
                self._save_channels_sync()

    async def save_channels(self) -> None:
        """Public method to save channels to disk."""
        await self._save_channels()

    async def _load_channels(self) -> None:
        """Load channels from disk."""
        path = get_data_dir() / "channels.json"

        if not path.exists():
            return

        self._read_channels_file(path)
        self._load_trash()

    def _read_channels_file(self, path: Path) -> None:
        """Load every readable entry of channels.json.

        Whatever cannot be read is never silently lost: the next save writes
        only what was loaded, so the file as found is copied aside first.
        """
        try:
            raw = path.read_bytes()
        except OSError as e:
            logger.error(f"Error loading channels: {e}")
            # Unreadable means it cannot be copied either. Leave it alone.
            self._channels_file_blocked = True
            return

        if not raw.strip():
            return  # Empty file: nothing to load and nothing to lose

        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, list):
                raise ValueError("expected a list of channels")
        except ValueError as e:  # Includes JSONDecodeError and UnicodeDecodeError
            logger.error(f"Error loading channels: {e}")
            self._preserve_channels_file(path)
            return

        skipped = 0
        for ch_data in data:
            # One entry at a time: a single bad entry used to abort the loop
            # and drop every channel after it.
            try:
                loaded = self._parse_channel_entry(ch_data)
            except (KeyError, TypeError, ValueError, AttributeError) as e:
                logger.warning("Skipping unreadable channel entry %.200r: %r", ch_data, e)
                skipped += 1
                continue
            if loaded is None:
                continue
            channel, livestream = loaded
            self._channels[channel.unique_key] = channel
            self._livestreams[channel.unique_key] = livestream

        if skipped:
            self._preserve_channels_file(path)

    def _preserve_channels_file(self, path: Path) -> None:
        """Keep a copy of a channels.json that could not be read in full."""
        backup = _keep_unreadable_copy(path)
        if backup is None:
            self._channels_file_blocked = True
            logger.error(
                "channels.json could not be read in full or copied aside. Channel "
                "changes will not be saved this session, so the file is left as it is."
            )
        else:
            logger.error(f"channels.json could not be read in full; a copy was kept at {backup}")

    @staticmethod
    def _parse_channel_entry(ch_data: Any) -> tuple[Channel, Livestream] | None:
        """Build a channel from one channels.json entry.

        Returns None for an entry to skip quietly (unknown platform) and
        raises for one that is malformed.
        """
        if not isinstance(ch_data, dict):
            raise TypeError("entry is not an object")
        try:
            platform = StreamPlatform(ch_data["platform"])
        except ValueError:
            logger.warning(
                "Skipping channel with unknown platform: %s",
                ch_data.get("platform"),
            )
            return None
        channel_id = ch_data["channel_id"]
        if not isinstance(channel_id, str) or not channel_id:
            raise ValueError("channel_id is not a name")
        channel = Channel(
            channel_id=channel_id,
            platform=platform,
            display_name=ch_data.get("display_name"),
            imported_by=ch_data.get("imported_by"),
            dont_notify=ch_data.get("dont_notify", False),
            favorite=ch_data.get("favorite", False),
            auto_launch=ch_data.get("auto_launch", False),
        )

        if "added_at" in ch_data:
            try:
                channel.added_at = datetime.fromisoformat(ch_data["added_at"])
            except (ValueError, TypeError):
                pass

        livestream = Livestream(channel=channel)
        # Restore last_live_time if saved
        if "last_live_time" in ch_data:
            try:
                livestream.last_live_time = datetime.fromisoformat(ch_data["last_live_time"])
            except (ValueError, TypeError):
                pass
        return channel, livestream

    async def _save_channels(self) -> None:
        """Save channels to disk."""
        self._write_channels()

    # --- Trash bin management ---

    def _load_trash(self) -> None:
        """Load trash from disk."""
        path = get_data_dir() / "trash.json"
        if not path.exists():
            return
        try:
            data = json.loads(path.read_bytes().decode("utf-8"))
            if not isinstance(data, list):
                raise ValueError("expected a list of trashed channels")
            self._trash = [entry for entry in data if isinstance(entry, dict)]
        except (ValueError, OSError) as e:  # ValueError covers bad JSON and bad UTF-8
            logger.error(f"Error loading trash: {e}")
            self._trash = []

    def _save_trash(self) -> None:
        """Save trash to disk."""
        try:
            with self._file_lock:
                _write_json_atomic(get_data_dir() / "trash.json", self._trash)
        except Exception as e:
            logger.error(f"Error saving trash: {e}")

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
                            "auto_launch": ch.auto_launch,
                            "imported_by": ch.imported_by,
                            "added_at": ch.added_at.isoformat(),
                            "trashed_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
        self._save_channels_sync()
        self._save_trash()

    def restore_from_trash(self, indices: list[int]) -> None:
        """Restore channels from trash by their indices (sorted descending for safe removal)."""
        restored: list[dict[str, Any]] = []
        for idx in sorted(indices, reverse=True):
            if 0 <= idx < len(self._trash):
                restored.append(self._trash.pop(idx))

        with self._state_lock:
            for entry in restored:
                channel = Channel(
                    channel_id=entry["channel_id"],
                    platform=StreamPlatform(entry["platform"]),
                    display_name=entry.get("display_name"),
                    favorite=entry.get("favorite", False),
                    dont_notify=entry.get("dont_notify", False),
                    auto_launch=entry.get("auto_launch", False),
                    imported_by=entry.get("imported_by"),
                )
                # Entries trashed by older versions have no added_at; those
                # keep the default, the time of the restore.
                try:
                    channel.added_at = datetime.fromisoformat(entry["added_at"])
                except (KeyError, ValueError, TypeError):
                    pass
                if channel.unique_key not in self._channels:
                    self._channels[channel.unique_key] = channel
                    self._livestreams[channel.unique_key] = Livestream(channel=channel)

        self._save_channels_sync()
        self._save_trash()

    def permanently_delete_trash(self, indices: list[int]) -> None:
        """Permanently delete entries from trash by indices."""
        for idx in sorted(indices, reverse=True):
            if 0 <= idx < len(self._trash):
                self._trash.pop(idx)
        self._save_trash()

    def empty_trash(self) -> None:
        """Clear all trash entries."""
        self._trash.clear()
        self._save_trash()

    def get_trash(self) -> list[dict[str, Any]]:
        """Return a copy of the trash list."""
        return list(self._trash)
