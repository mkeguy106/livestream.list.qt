"""Core data models for Livestream List."""

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum

# A YouTube channel id is "UC" followed by 22 base64url characters.
_YOUTUBE_CHANNEL_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{22}")


def is_youtube_channel_id(value: str) -> bool:
    """Whether a string is a YouTube channel id rather than a handle.

    A "UC" prefix alone is not enough: handles such as @UCLA start with it too,
    and treating them as ids builds /channel/UCLA URLs that do not exist.
    """
    return _YOUTUBE_CHANNEL_ID_RE.fullmatch(value) is not None


class StreamPlatform(str, Enum):
    """Supported streaming platforms."""

    TWITCH = "twitch"
    YOUTUBE = "youtube"
    KICK = "kick"
    CHATURBATE = "chaturbate"

    @property
    def label(self) -> str:
        """The platform's name as it is written for people ("YouTube", not "Youtube").

        Use this wherever a platform is named in the interface. The enum value
        is an identifier, and ``value.title()`` gets YouTube wrong.
        """
        return _PLATFORM_LABELS[self.value]


_PLATFORM_LABELS = {
    "twitch": "Twitch",
    "youtube": "YouTube",
    "kick": "Kick",
    "chaturbate": "Chaturbate",
}


class StreamQuality(str, Enum):
    """Stream quality options."""

    SOURCE = "best"
    P1080 = "1080p"
    P720 = "720p"
    P480 = "480p"
    P360 = "360p"
    AUDIO_ONLY = "audio_only"


class LaunchMethod(str, Enum):
    """Stream launch method options."""

    STREAMLINK = "streamlink"  # Use external streamlink
    YT_DLP = "yt-dlp"  # Use player directly (mpv with yt-dlp backend)


class UIStyle(int, Enum):
    """UI style options for stream list display."""

    DEFAULT = 0
    COMPACT_1 = 1
    COMPACT_2 = 2
    COMPACT_3 = 3


class SortMode(int, Enum):
    """Sort mode options for stream list."""

    NAME = 0
    VIEWERS = 1
    PLAYING = 2
    LAST_SEEN = 3
    TIME_LIVE = 4


@dataclass
class Channel:
    """Represents a monitored channel."""

    channel_id: str
    platform: StreamPlatform
    display_name: str | None = None
    imported_by: str | None = None
    dont_notify: bool = False
    favorite: bool = False
    auto_launch: bool = False
    added_at: datetime = field(default_factory=datetime.now)

    @property
    def unique_key(self) -> str:
        """Get a unique identifier for this channel across all platforms."""
        return f"{self.platform.value}:{self.channel_id}"

    def __hash__(self) -> int:
        return hash(self.unique_key)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Channel):
            return False
        return self.unique_key == other.unique_key


@dataclass
class Livestream:
    """Represents an active or offline livestream."""

    channel: Channel
    live: bool = False
    title: str | None = None
    game: str | None = None
    game_slug: str | None = None
    viewers: int = 0
    start_time: datetime | None = None
    last_live_time: datetime | None = None
    thumbnail_url: str | None = None
    is_partner: bool = False
    language: str | None = None
    is_mature: bool = False
    error_message: str | None = None
    video_id: str | None = None  # YouTube video ID for live chat
    chatroom_id: int | None = None  # Kick chatroom ID for built-in chat
    room_status: str | None = None  # Chaturbate room status (public/private/hidden/offline)

    @property
    def display_name(self) -> str:
        """Get the display name for this stream."""
        return self.channel.display_name or self.channel.channel_id

    @property
    def uptime(self) -> timedelta:
        """Get the current uptime if live."""
        if self.live and self.start_time:
            now = datetime.now(timezone.utc) if self.start_time.tzinfo else datetime.now()
            return now - self.start_time
        return timedelta()

    @property
    def uptime_str(self) -> str:
        """Get a formatted uptime string."""
        if not self.live or not self.start_time:
            return ""
        total_seconds = int(self.uptime.total_seconds())
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours > 0:
            return f"{hours}h {minutes}m"
        return f"{minutes}m {seconds}s"

    @property
    def live_duration_str(self) -> str:
        """Get a formatted live duration string in human-readable format."""
        if not self.live or not self.start_time:
            return ""
        total_seconds = int(self.uptime.total_seconds())
        total_minutes = total_seconds // 60

        if total_minutes < 5:
            return "Under 5 minutes"

        days, remainder = divmod(total_seconds, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes = remainder // 60

        parts = []
        if days > 0:
            parts.append(f"{days} day" if days == 1 else f"{days} days")
        if hours > 0 or days > 0:
            parts.append(f"{hours} hour" if hours == 1 else f"{hours} hours")
        parts.append(f"{minutes} minute" if minutes == 1 else f"{minutes} minutes")

        return " ".join(parts)

    @property
    def viewers_str(self) -> str:
        """Get a formatted viewer count string."""
        if self.viewers >= 1_000_000:
            return f"{self.viewers / 1_000_000:.1f}M"
        if self.viewers >= 1_000:
            return f"{self.viewers / 1_000:.1f}K"
        return str(self.viewers)

    @property
    def last_seen_str(self) -> str:
        """Get a formatted 'last seen' string for offline streams."""
        if self.live or not self.last_live_time:
            return ""

        now = datetime.now(timezone.utc) if self.last_live_time.tzinfo else datetime.now()
        delta = now - self.last_live_time

        total_seconds = int(delta.total_seconds())
        if total_seconds < 60:
            return "just now"

        minutes = total_seconds // 60
        if minutes < 60:
            return f"{minutes}m ago"

        hours = minutes // 60
        if hours < 24:
            return f"{hours}h ago"

        days = hours // 24
        if days < 30:
            return f"{days}d ago"

        # Compare days, not months: 360-364 days is 12 thirty-day months but
        # still zero whole years, which used to read "0y ago".
        if days < 365:
            return f"{days // 30}mo ago"

        years = days // 365
        return f"{years}y ago"

    @property
    def stream_url(self) -> str:
        """Get the stream URL for this livestream."""
        if self.channel.platform == StreamPlatform.TWITCH:
            return f"https://twitch.tv/{self.channel.channel_id}"
        elif self.channel.platform == StreamPlatform.YOUTUBE:
            # Prefer direct video URL when available — the /live endpoint
            # can sometimes serve a mobile-formatted page
            if self.video_id:
                return f"https://www.youtube.com/watch?v={self.video_id}"
            channel_id = self.channel.channel_id
            if is_youtube_channel_id(channel_id):
                return f"https://youtube.com/channel/{channel_id}/live"
            elif channel_id.startswith("@"):
                return f"https://youtube.com/{channel_id}/live"
            else:
                return f"https://youtube.com/@{channel_id}/live"
        elif self.channel.platform == StreamPlatform.KICK:
            return f"https://kick.com/{self.channel.channel_id}"
        elif self.channel.platform == StreamPlatform.CHATURBATE:
            return f"https://chaturbate.com/{self.channel.channel_id}"
        return ""

    @property
    def chat_url(self) -> str:
        """Get the chat URL for this livestream."""
        if self.channel.platform == StreamPlatform.TWITCH:
            return f"https://twitch.tv/popout/{self.channel.channel_id}/chat"
        elif self.channel.platform == StreamPlatform.YOUTUBE:
            if self.video_id:
                return f"https://youtube.com/live_chat?v={self.video_id}"
            return ""  # No chat URL without video ID
        elif self.channel.platform == StreamPlatform.KICK:
            return f"https://kick.com/popout/{self.channel.channel_id}/chat"
        elif self.channel.platform == StreamPlatform.CHATURBATE:
            return f"https://chaturbate.com/{self.channel.channel_id}"
        return ""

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

    @property
    def category_url(self) -> str:
        """Get the URL for this stream's category/game page."""
        if not self.game:
            return ""
        platform = self.channel.platform
        if platform == StreamPlatform.TWITCH and self.game_slug:
            return f"https://www.twitch.tv/directory/category/{self.game_slug}"
        if platform == StreamPlatform.KICK and self.game_slug:
            return f"https://kick.com/category/{self.game_slug}"
        return ""

    @property
    def channel_url(self) -> str:
        """Get the URL for this channel's page."""
        cid = self.channel.channel_id.lower()
        platform = self.channel.platform
        if platform == StreamPlatform.TWITCH:
            return f"https://twitch.tv/{cid}"
        if platform == StreamPlatform.KICK:
            return f"https://kick.com/{cid}"
        if platform == StreamPlatform.YOUTUBE:
            if self.video_id:
                return f"https://www.youtube.com/watch?v={self.video_id}"
            if cid.startswith("@"):
                return f"https://youtube.com/{cid}/live"
            if is_youtube_channel_id(self.channel.channel_id):
                return f"https://youtube.com/channel/{self.channel.channel_id}/live"
            return f"https://youtube.com/@{cid}/live"
        if platform == StreamPlatform.CHATURBATE:
            return f"https://chaturbate.com/{cid}"
        return f"https://twitch.tv/{cid}"

    def set_offline(self) -> None:
        """Mark the stream as offline."""
        self.live = False
        self.viewers = 0
        self.start_time = None

    def update_from(self, other: "Livestream") -> bool:
        """
        Update this livestream with data from another instance.
        Returns True if the stream went live (was offline, now online).
        """
        went_live = not self.live and other.live

        self.live = other.live
        self.title = other.title
        self.game = other.game
        self.game_slug = other.game_slug
        self.viewers = other.viewers
        self.start_time = other.start_time
        self.thumbnail_url = other.thumbnail_url
        self.is_partner = other.is_partner
        self.language = other.language
        self.is_mature = other.is_mature
        self.error_message = other.error_message
        self.video_id = other.video_id
        self.room_status = other.room_status

        if other.live:
            self.last_live_time = datetime.now(timezone.utc)
        elif other.last_live_time:
            # Preserve last_live_time from API for offline channels
            self.last_live_time = other.last_live_time

        return went_live

    def __hash__(self) -> int:
        return hash(self.channel)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Livestream):
            return False
        return self.channel == other.channel
