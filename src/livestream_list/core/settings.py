"""Settings management for Livestream List."""

import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field, is_dataclass
from dataclasses import fields as dc_fields
from datetime import datetime

# Import ThemeMode here to avoid circular imports - it's defined in gui.theme
# but we need a local definition for settings serialization
from enum import Enum as _Enum
from pathlib import Path
from typing import Any, TypeVar

from appdirs import user_config_dir, user_data_dir  # type: ignore[import-untyped]

from . import credential_store
from .models import LaunchMethod, SortMode, StreamQuality, UIStyle

logger = logging.getLogger(__name__)

# Every secret that lives in the keyring: (keyring key, settings section, field).
# The section name doubles as the platform key of ``keyring_ok`` in ``_to_dict``.
_KEYRING_SECRETS: tuple[tuple[str, str, str], ...] = (
    (credential_store.KEY_TWITCH_ACCESS_TOKEN, "twitch", "access_token"),
    (credential_store.KEY_TWITCH_REFRESH_TOKEN, "twitch", "refresh_token"),
    (credential_store.KEY_TWITCH_BROWSER_AUTH_TOKEN, "twitch", "browser_auth_token"),
    (credential_store.KEY_TWITCH_CLIENT_SECRET, "twitch", "client_secret"),
    (credential_store.KEY_YOUTUBE_COOKIES, "youtube", "cookies"),
    (credential_store.KEY_KICK_ACCESS_TOKEN, "kick", "access_token"),
    (credential_store.KEY_KICK_REFRESH_TOKEN, "kick", "refresh_token"),
    (credential_store.KEY_KICK_CLIENT_SECRET, "kick", "client_secret"),
)

# What went wrong reading settings.json this session, oldest first. ``load()``
# never raises, and the first load happens before file logging is configured,
# so this is how startup code and the UI find out the file was set aside.
LOAD_PROBLEMS: list[str] = []

_HEX_COLOR_RE = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")


def is_hex_color(value: object) -> bool:
    """True for ``#rgb``, ``#rrggbb`` and ``#aarrggbb`` and nothing else.

    Colours read from files end up interpolated into Qt stylesheets, so
    anything that is not strictly a hex colour could carry extra rules.
    """
    return isinstance(value, str) and _HEX_COLOR_RE.fullmatch(value) is not None


class ThemeMode(str, _Enum):
    """Theme mode options."""

    AUTO = "auto"  # Follow system preference
    LIGHT = "light"
    DARK = "dark"
    HIGH_CONTRAST = "high_contrast"
    CUSTOM = "custom"  # User-defined or built-in named theme


APP_NAME = "livestream-list-qt"
APP_AUTHOR = "livestream-list-qt"


def get_config_dir() -> Path:
    """Get the configuration directory."""
    path = Path(user_config_dir(APP_NAME, APP_AUTHOR))
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_data_dir() -> Path:
    """Get the data directory."""
    path = Path(user_data_dir(APP_NAME, APP_AUTHOR))
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class StreamlinkSettings:
    """Streamlink-related settings."""

    enabled: bool = True
    path: str = "streamlink"
    player: str = "mpv"
    player_args: str = (
        "--cache=yes --demuxer-readahead-secs=5 --demuxer-max-bytes=100MiB"
        " --demuxer-max-back-bytes=50MiB --cache-pause=yes"
        " --cache-pause-initial=yes --cache-pause-wait=3 --audio-stream-silence=yes"
    )
    default_quality: StreamQuality = StreamQuality.SOURCE
    additional_args: str = "--twitch-low-latency --kick-low-latency"

    # Per-platform launch method (streamlink or yt-dlp)
    twitch_launch_method: LaunchMethod = LaunchMethod.STREAMLINK
    youtube_launch_method: LaunchMethod = LaunchMethod.YT_DLP
    kick_launch_method: LaunchMethod = LaunchMethod.STREAMLINK
    # No longer read: Chaturbate always plays through core/chaturbate_relay.py.
    # Kept so settings files and exports that carry it still load and round-trip.
    chaturbate_launch_method: LaunchMethod = LaunchMethod.YT_DLP

    # Pass Twitch OAuth token to streamlink for Turbo/subscriber ad-free viewing
    twitch_turbo: bool = True

    # Show a console window with streamlink/yt-dlp output
    show_console: bool = False

    # Auto-close the console window when the process exits
    auto_close_console: bool = True

    # Record streams to disk while watching
    record_streams: bool = False
    record_directory: str = ""

    # Video preview on hover
    preview_on_hover: bool = True
    preview_audio: bool = False

    # Global auto-play toggle — when False, no channels auto-launch on go-live
    auto_play_enabled: bool = True


@dataclass
class NotificationSettings:
    """Notification-related settings."""

    enabled: bool = True
    sound_enabled: bool = False
    show_game: bool = True
    show_title: bool = True
    excluded_channels: list[str] = field(default_factory=list)
    backend: str = "auto"  # auto, dbus, notify-send
    custom_sound_path: str = ""  # empty = system default
    urgency: str = "normal"  # low, normal, critical
    timeout_seconds: int = 0  # 0 = system default
    platform_filter: list[str] = field(
        default_factory=lambda: ["twitch", "youtube", "kick", "chaturbate"]
    )
    quiet_hours_enabled: bool = False
    quiet_hours_start: str = "22:00"  # HH:MM 24h
    quiet_hours_end: str = "08:00"
    raid_notifications_enabled: bool = True
    mention_notifications_enabled: bool = True
    mention_custom_sound_path: str = ""  # empty = bell.oga default


@dataclass
class TwitchSettings:
    """Twitch API settings."""

    client_id: str = ""
    client_secret: str = ""
    access_token: str = ""
    refresh_token: str = ""
    login_name: str = ""  # Twitch username of the logged-in account
    browser_auth_token: str = ""  # Browser auth-token cookie for streamlink Turbo


@dataclass
class YouTubeSettings:
    """YouTube API settings."""

    api_key: str = ""
    cookies: str = ""  # Browser cookies for chat sending (InnerTube)
    use_ytdlp_fallback: bool = True  # Fall back to yt-dlp if HTML scraping fails
    cookie_browser: str = ""  # Browser ID used for import (e.g. "firefox", "chrome")
    cookie_auto_refresh: bool = True  # Auto-refresh cookies when expired
    login_name: str = ""  # YouTube handle for @mention matching (e.g. "angeloftheodd")


@dataclass
class KickSettings:
    """Kick API settings for OAuth authentication."""

    client_id: str = ""
    client_secret: str = ""
    access_token: str = ""
    refresh_token: str = ""
    login_name: str = ""  # Kick username of the logged-in account


@dataclass
class ChaturbateSettings:
    """Chaturbate settings."""

    login_name: str = ""  # Username of logged-in account


@dataclass
class WindowSettings:
    """Window state settings."""

    width: int = 1000
    height: int = 700
    x: int | None = None
    y: int | None = None
    maximized: bool = False
    always_on_top: bool = False


@dataclass
class ChatWindowSettings:
    """Chat window position/size persistence."""

    width: int = 400
    height: int = 600
    x: int | None = None
    y: int | None = None


@dataclass
class ChatColorSettings:
    """Color settings for chat UI - separate instances for dark and light themes."""

    alt_row_color_even: str = "#00000000"  # AARRGGBB: transparent (default bg)
    alt_row_color_odd: str = "#0fffffff"  # AARRGGBB: white at ~6% opacity
    tab_active_color: str = "#6441a5"  # Twitch purple
    tab_inactive_color: str = "#16213e"  # Dark blue
    mention_highlight_color: str = "#33ff8800"  # AARRGGBB: orange at ~20% opacity
    banner_bg_color: str = "#16213e"  # Dark blue
    banner_text_color: str = "#cccccc"  # Light gray


# Default colors for light theme
def _default_light_colors() -> ChatColorSettings:
    return ChatColorSettings(
        alt_row_color_even="#00000000",  # transparent
        alt_row_color_odd="#0a000000",  # black at ~4% opacity
        tab_active_color="#6441a5",  # Twitch purple
        tab_inactive_color="#e0e0e8",  # Light gray-blue
        mention_highlight_color="#33ff8800",  # orange at ~20% opacity
        banner_bg_color="#e8e8f0",  # Light gray
        banner_text_color="#333333",  # Dark gray
    )


@dataclass
class BuiltinChatSettings:
    """Settings for the built-in chat client."""

    font_size: int = 13
    show_timestamps: bool = False
    timestamp_format: str = "12h"  # "12h" or "24h"
    show_badges: bool = True
    show_mod_badges: bool = True
    show_emotes: bool = True
    animate_emotes: bool = True
    line_spacing: int = 4
    max_messages: int = 1000
    emote_providers: list[str] = field(default_factory=lambda: ["7tv", "bttv", "ffz"])
    show_alternating_rows: bool = True
    show_metrics: bool = True
    blocked_users: list[str] = field(default_factory=list)  # "platform:user_id" strings
    blocked_user_names: dict[str, str] = field(default_factory=dict)  # user_key → display name
    highlight_keywords: list[str] = field(default_factory=list)
    user_nicknames: dict[str, str] = field(default_factory=dict)  # user_key → nickname
    user_nickname_display_names: dict[str, str] = field(default_factory=dict)  # user_key → original
    user_notes: dict[str, str] = field(default_factory=dict)  # user_key → note text
    user_note_display_names: dict[str, str] = field(default_factory=dict)  # user_key → display name
    use_platform_name_colors: bool = True
    # Banner settings (stream title + socials)
    show_stream_title: bool = True
    show_socials_banner: bool = True
    show_sub_anniversary_banner: bool = True
    dismissed_sub_anniversaries: dict[str, str] = field(
        default_factory=dict
    )  # channel_key → renewsAt (persists dismissal per billing cycle)
    spellcheck_enabled: bool = True
    autocorrect_enabled: bool = True
    moderated_message_display: str = "strikethrough"  # strikethrough, truncated, hidden
    user_card_hover: bool = True
    always_on_top: bool = False
    window: ChatWindowSettings = field(default_factory=ChatWindowSettings)
    # Theme-specific color settings
    dark_colors: ChatColorSettings = field(default_factory=ChatColorSettings)
    light_colors: ChatColorSettings = field(default_factory=_default_light_colors)

    @property
    def ts_strftime(self) -> str:
        """Return strftime format string based on timestamp_format setting."""
        return "%I:%M %p" if self.timestamp_format == "12h" else "%H:%M"

    @property
    def ts_measure_text(self) -> str:
        """Return a representative text for measuring timestamp width."""
        return "00:00 AM" if self.timestamp_format == "12h" else "00:00"

    def get_colors(self, is_dark: bool) -> ChatColorSettings:
        """Get the color settings for the current theme mode.

        Args:
            is_dark: True for dark mode, False for light mode.

        Returns:
            The appropriate ChatColorSettings for the theme.
        """
        return self.dark_colors if is_dark else self.light_colors


@dataclass
class ChatLoggingSettings:
    """Chat logging and history settings."""

    enabled: bool = False  # Off by default
    max_disk_mb: int = 100
    log_format: str = "jsonl"  # "jsonl" or "text"
    load_history_on_open: bool = True
    history_lines: int = 100


@dataclass
class ChatSettings:
    """Chat-related settings."""

    enabled: bool = True
    mode: str = "builtin"  # "browser" or "builtin"
    browser: str = "default"  # default, chrome, chromium, edge, firefox
    url_type: int = 0  # 0=Popout, 1=Embedded, 2=Default (legacy)
    auto_open: bool = False  # Auto-open chat when launching stream
    new_window: bool = True  # Open chat in new window instead of tab
    recent_channels: list[str] = field(default_factory=list)  # recent chat channel keys
    builtin: BuiltinChatSettings = field(default_factory=BuiltinChatSettings)
    logging: ChatLoggingSettings = field(default_factory=ChatLoggingSettings)


@dataclass
class PerformanceSettings:
    """Performance-related settings for API concurrency."""

    youtube_concurrency: int = 10  # Concurrent HTTP requests for YouTube (I/O-bound)
    kick_concurrency: int = 10  # Concurrent API calls for Kick


@dataclass
class LoggingSettings:
    """File logging settings."""

    enabled: bool = True
    log_directory: str = ""  # empty = default (data_dir / "logs")
    log_level: str = "INFO"  # "INFO" or "DEBUG"


@dataclass
class ChannelInfoSettings:
    """Channel row information visibility settings."""

    show_live_duration: bool = True
    show_viewers: bool = True


@dataclass
class ChannelIconSettings:
    """Channel row icon visibility settings."""

    show_platform: bool = True
    show_play: bool = True
    show_favorite: bool = True
    show_chat: bool = True
    show_browser: bool = True


_E = TypeVar("_E", bound=_Enum)
_MISMATCH: Any = object()


def _as_dict(value: object) -> dict[str, Any]:
    """``value`` if it is a dict, else an empty one (a section that is ``null`` or a list)."""
    return value if isinstance(value, dict) else {}


def _enum_or(enum_cls: type[_E], value: object, default: _E) -> _E:
    """Convert a stored value to ``enum_cls``, or ``default`` when it is not a member.

    A newer version may have written a member this version does not know.
    """
    try:
        return enum_cls(value)
    except (ValueError, TypeError, KeyError):
        return default


def _conform(default: Any, value: Any) -> Any:
    """Return ``value`` if it is the kind of thing ``default`` is, else ``_MISMATCH``.

    Lists and dicts come back as copies holding only their string entries:
    every list field is ``list[str]`` and every dict field ``dict[str, str]``.
    A ``None`` default marks an optional int (a window coordinate).
    """
    if isinstance(default, _Enum):
        return value if isinstance(value, type(default)) else _MISMATCH
    if isinstance(default, bool):
        return value if isinstance(value, bool) else _MISMATCH
    if isinstance(default, int) or default is None:
        if value is None and default is None:
            return value
        return value if isinstance(value, int) and not isinstance(value, bool) else _MISMATCH
    if isinstance(default, str):
        return value if isinstance(value, str) else _MISMATCH
    if isinstance(default, list):
        if not isinstance(value, list):
            return _MISMATCH
        return [v for v in value if isinstance(v, str)]
    if isinstance(default, dict):
        if not isinstance(value, dict):
            return _MISMATCH
        return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)}
    return value


def _repair_types(obj: Any, defaults: Any) -> None:
    """Reset every field of ``obj`` holding the wrong type to its default, recursively."""
    for f in dc_fields(obj):
        default = getattr(defaults, f.name)
        value = getattr(obj, f.name)
        if is_dataclass(default):
            if type(value) is type(default):
                _repair_types(value, default)
            else:
                setattr(obj, f.name, default)
            continue
        fixed = _conform(default, value)
        if fixed is _MISMATCH:
            logger.warning("Ignoring invalid value for setting %r", f.name)
            setattr(obj, f.name, default)
        elif fixed is not value:
            setattr(obj, f.name, fixed)


def _set_aside_unreadable(path: Path) -> Path | None:
    """Move a settings file that cannot be parsed out of the way, keeping its content.

    Returns where it was kept, or None if it could be neither renamed nor copied.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    kept = path.with_name(f"{path.name}.corrupt-{stamp}")
    try:
        os.replace(path, kept)
        return kept
    except OSError:
        pass
    try:
        shutil.copy2(path, kept)
        return kept
    except OSError:
        return None


@dataclass
class Settings:
    """Application settings."""

    # General
    refresh_interval: int = 60  # seconds
    minimize_to_tray: bool = True
    start_minimized: bool = False
    check_for_updates: bool = True
    autostart: bool = False  # Launch on system startup
    close_to_tray: bool = False  # Minimize to tray instead of closing
    close_to_tray_asked: bool = False  # Whether user has been asked about close behavior
    emote_cache_mb: int = 500  # Disk cache size for emotes (MB)

    # UI preferences
    sort_mode: SortMode = SortMode.VIEWERS
    hide_offline: bool = False
    favorites_only: bool = False
    auto_launch_only: bool = False
    ui_style: UIStyle = UIStyle.DEFAULT
    platform_colors: bool = True  # Color platform icons and channel names
    font_size: int = 0  # 0 = system default, otherwise point size for stream list
    theme_mode: ThemeMode = ThemeMode.AUTO  # auto, light, or dark
    custom_theme_slug: str = ""  # slug of active custom/built-in named theme
    custom_theme_base: str = "dark"  # "dark" or "light" for CUSTOM mode is_dark_mode()

    # Platform settings
    twitch: TwitchSettings = field(default_factory=TwitchSettings)
    youtube: YouTubeSettings = field(default_factory=YouTubeSettings)
    kick: KickSettings = field(default_factory=KickSettings)
    chaturbate: ChaturbateSettings = field(default_factory=ChaturbateSettings)

    # Feature settings
    streamlink: StreamlinkSettings = field(default_factory=StreamlinkSettings)
    notifications: NotificationSettings = field(default_factory=NotificationSettings)
    window: WindowSettings = field(default_factory=WindowSettings)
    chat: ChatSettings = field(default_factory=ChatSettings)
    channel_info: ChannelInfoSettings = field(default_factory=ChannelInfoSettings)
    channel_icons: ChannelIconSettings = field(default_factory=ChannelIconSettings)
    performance: PerformanceSettings = field(default_factory=PerformanceSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)

    def __post_init__(self) -> None:
        # Keyring keys this object has read from, or written to, the keyring.
        # save() only deletes a keyring entry that is listed here: an empty
        # secret in memory means "logged out" only if we once held the value.
        # Without that, settings that failed to load (corrupt file, locked
        # wallet) would erase every stored login on the next save.
        self._keyring_secrets: set[str] = set()

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        """Load settings from file. Never raises.

        A file that cannot be read or parsed is renamed to
        ``settings.json.corrupt-<timestamp>`` and defaults are used instead;
        stored logins are still read from the keyring.
        """
        if path is None:
            path = get_config_dir() / "settings.json"

        settings = cls._read_file(path)
        try:
            settings._overlay_keyring_secrets(path)
        except Exception:
            logger.error("Could not read stored logins from the keyring", exc_info=True)
        return settings

    @classmethod
    def _read_file(cls, path: Path) -> "Settings":
        """Parse ``path`` into a Settings object, or defaults when it is missing or bad."""
        try:
            if not path.exists():
                return cls()
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise TypeError(f"expected a JSON object, found {type(data).__name__}")
            return cls._from_dict(data)
        except Exception as e:
            kept = _set_aside_unreadable(path)
            problem = (
                f"Could not read settings from {path} ({type(e).__name__}: {e}). "
                "Starting with default settings; stored logins are kept. "
                + (
                    f"The unreadable file was kept as {kept}."
                    if kept
                    else "The unreadable file could not be backed up."
                )
            )
            logger.error(problem)
            LOAD_PROBLEMS.append(problem)
            return cls()

    def _overlay_keyring_secrets(self, path: Path) -> None:
        """Fill in secrets from the keyring, and move file-fallback secrets into it."""
        if not credential_store.is_available():
            return

        needs_resave = False
        for key, section, name in _KEYRING_SECRETS:
            holder = getattr(self, section)
            in_keyring = credential_store.get_secret(key)
            if in_keyring:
                self._keyring_secrets.add(key)
            if getattr(holder, name):
                # save() only leaves a secret in the file when the keyring
                # could not take it, so the file's value is the newer one even
                # if the keyring still holds an older entry. Preferring the
                # keyring here would bring back a token that has been rotated.
                needs_resave = True
            elif in_keyring:
                setattr(holder, name, in_keyring)

        # Re-save to move those secrets into the keyring and out of the file
        if needs_resave:
            try:
                self.save(path)
            except OSError:
                logger.warning("Could not re-save settings after migrating secrets", exc_info=True)

    def save(self, path: Path | None = None) -> None:
        """Save settings to file."""
        if path is None:
            path = get_config_dir() / "settings.json"

        path.parent.mkdir(parents=True, exist_ok=True)

        # Store secrets in keyring, tracking which ones succeed
        use_keyring = credential_store.is_available()
        keyring_ok = {"twitch": True, "youtube": True, "kick": True}
        if use_keyring:
            for key, section, name in _KEYRING_SECRETS:
                value = getattr(getattr(self, section), name)
                if value:
                    if credential_store.store_secret(key, value):
                        self._keyring_secrets.add(key)
                    else:
                        keyring_ok[section] = False
                elif key in self._keyring_secrets:
                    # We held this secret and it has been emptied: a logout.
                    credential_store.delete_secret(key)
                    self._keyring_secrets.discard(key)
            for section, ok in keyring_ok.items():
                if not ok:
                    logger.warning(
                        "Keyring store failed for %s — falling back to file", section.capitalize()
                    )
        else:
            # No keyring available at all — secrets will be in plaintext JSON
            has_secrets = any(
                getattr(getattr(self, section), name)
                for _key, section, name in _KEYRING_SECRETS
                if name != "client_secret"
            )
            if has_secrets:
                logger.warning(
                    "System keyring unavailable — credentials stored in plaintext "
                    "settings.json (protected by file permissions)"
                )

        # Atomic write: write to temp file then rename to prevent corruption on crash
        fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp", prefix="settings_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(
                    self._to_dict(exclude_secrets=use_keyring, keyring_ok=keyring_ok),
                    f,
                    indent=2,
                )
                # Without this, a power loss soon after the rename can leave a
                # truncated settings.json behind.
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)  # Atomic on POSIX
        except Exception:
            # Clean up temp file on error
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

        if not use_keyring:
            # Fallback: protect the file with restrictive permissions
            credential_store.secure_file_permissions(str(path))

    @staticmethod
    def _validate_int(
        value: object, default: int, min_val: int = 0, max_val: int | None = None
    ) -> int:
        """Validate and constrain an integer value."""
        if not isinstance(value, int):
            return default
        if value < min_val:
            return min_val
        if max_val is not None and value > max_val:
            return max_val
        return value

    @staticmethod
    def _color_settings_from_dict(
        data: dict[str, Any], defaults: ChatColorSettings
    ) -> ChatColorSettings:
        """Create ChatColorSettings from a dict, filling missing fields from defaults."""
        return ChatColorSettings(
            **{
                f.name: data.get(f.name, getattr(defaults, f.name))
                for f in dc_fields(ChatColorSettings)
            }
        )

    @staticmethod
    def _simple_dc_from_dict(dc_class: type, data: dict[str, Any]) -> Any:
        """Create a dataclass from a dict, using field defaults for missing keys.

        Only for dataclasses where _from_dict defaults match dataclass field
        defaults and no validation or enum conversion is needed.
        """
        kwargs = {}
        for f in dc_fields(dc_class):
            if f.name in data:
                kwargs[f.name] = data[f.name]
        return dc_class(**kwargs)

    @classmethod
    def _from_dict(cls, data: dict[str, Any]) -> "Settings":
        """Create Settings from a dictionary with validation."""
        settings = cls()

        # General settings with validation
        settings.refresh_interval = cls._validate_int(
            data.get("refresh_interval"), 60, min_val=10, max_val=3600
        )
        settings.minimize_to_tray = data.get("minimize_to_tray", settings.minimize_to_tray)
        settings.start_minimized = data.get("start_minimized", settings.start_minimized)
        settings.check_for_updates = data.get("check_for_updates", settings.check_for_updates)
        settings.autostart = data.get("autostart", settings.autostart)
        settings.close_to_tray = data.get("close_to_tray", settings.close_to_tray)
        settings.close_to_tray_asked = data.get("close_to_tray_asked", settings.close_to_tray_asked)
        settings.emote_cache_mb = cls._validate_int(
            data.get("emote_cache_mb"), 500, min_val=50, max_val=5000
        )

        # UI preferences
        old_sort_mode = data.get("sort_mode", settings.sort_mode.value)
        # Valid sort modes: 0=Name, 1=Viewers, 2=Playing, 3=Last Seen, 4=Time Live
        settings.sort_mode = _enum_or(SortMode, old_sort_mode, SortMode.VIEWERS)
        settings.hide_offline = data.get("hide_offline", settings.hide_offline)
        settings.favorites_only = data.get("favorites_only", settings.favorites_only)
        settings.auto_launch_only = data.get("auto_launch_only", settings.auto_launch_only)
        old_ui_style = data.get("ui_style", settings.ui_style.value)
        settings.ui_style = _enum_or(UIStyle, old_ui_style, UIStyle.DEFAULT)
        settings.platform_colors = data.get("platform_colors", settings.platform_colors)
        settings.font_size = data.get("font_size", settings.font_size)
        old_theme_mode = data.get("theme_mode", settings.theme_mode.value)
        settings.theme_mode = _enum_or(ThemeMode, old_theme_mode, ThemeMode.AUTO)
        settings.custom_theme_slug = data.get("custom_theme_slug", "")
        settings.custom_theme_base = data.get("custom_theme_base", "dark")

        # Twitch
        if isinstance(data.get("twitch"), dict):
            settings.twitch = cls._simple_dc_from_dict(TwitchSettings, data["twitch"])

        # YouTube
        if isinstance(data.get("youtube"), dict):
            settings.youtube = cls._simple_dc_from_dict(YouTubeSettings, data["youtube"])

        # Kick
        if isinstance(data.get("kick"), dict):
            settings.kick = cls._simple_dc_from_dict(KickSettings, data["kick"])

        # Chaturbate
        if isinstance(data.get("chaturbate"), dict):
            settings.chaturbate = cls._simple_dc_from_dict(ChaturbateSettings, data["chaturbate"])

        # Streamlink
        if isinstance(data.get("streamlink"), dict):
            s = data["streamlink"]
            # Missing keys take the dataclass defaults, so a file written by
            # an older version does not come back with blank player arguments.
            sd = StreamlinkSettings()
            settings.streamlink = StreamlinkSettings(
                enabled=s.get("enabled", sd.enabled),
                path=s.get("path", sd.path),
                player=s.get("player", sd.player),
                player_args=s.get("player_args", sd.player_args),
                default_quality=_enum_or(
                    StreamQuality, s.get("default_quality"), sd.default_quality
                ),
                additional_args=s.get("additional_args", sd.additional_args),
                twitch_launch_method=_enum_or(
                    LaunchMethod, s.get("twitch_launch_method"), sd.twitch_launch_method
                ),
                youtube_launch_method=_enum_or(
                    LaunchMethod, s.get("youtube_launch_method"), sd.youtube_launch_method
                ),
                kick_launch_method=_enum_or(
                    LaunchMethod, s.get("kick_launch_method"), sd.kick_launch_method
                ),
                chaturbate_launch_method=_enum_or(
                    LaunchMethod, s.get("chaturbate_launch_method"), sd.chaturbate_launch_method
                ),
                twitch_turbo=s.get("twitch_turbo", sd.twitch_turbo),
                show_console=s.get("show_console", sd.show_console),
                auto_close_console=s.get("auto_close_console", sd.auto_close_console),
                record_streams=s.get("record_streams", sd.record_streams),
                record_directory=s.get("record_directory", sd.record_directory),
                preview_on_hover=s.get("preview_on_hover", sd.preview_on_hover),
                preview_audio=s.get("preview_audio", sd.preview_audio),
                auto_play_enabled=s.get("auto_play_enabled", sd.auto_play_enabled),
            )

        # Notifications
        if isinstance(data.get("notifications"), dict):
            n = data["notifications"]
            settings.notifications = NotificationSettings(
                enabled=n.get("enabled", True),
                sound_enabled=n.get("sound_enabled", False),
                show_game=n.get("show_game", True),
                show_title=n.get("show_title", True),
                excluded_channels=n.get("excluded_channels", []),
                backend=n.get("backend", "auto"),
                custom_sound_path=n.get("custom_sound_path", ""),
                urgency=n.get("urgency", "normal"),
                timeout_seconds=cls._validate_int(
                    n.get("timeout_seconds"), 0, min_val=0, max_val=60
                ),
                platform_filter=n.get(
                    "platform_filter", ["twitch", "youtube", "kick", "chaturbate"]
                ),
                quiet_hours_enabled=n.get("quiet_hours_enabled", False),
                quiet_hours_start=n.get("quiet_hours_start", "22:00"),
                quiet_hours_end=n.get("quiet_hours_end", "08:00"),
                raid_notifications_enabled=n.get("raid_notifications_enabled", True),
                mention_notifications_enabled=n.get("mention_notifications_enabled", True),
                mention_custom_sound_path=n.get("mention_custom_sound_path", ""),
            )

        # Window (with validation for reasonable dimensions)
        if isinstance(data.get("window"), dict):
            w = data["window"]
            settings.window = WindowSettings(
                width=cls._validate_int(w.get("width"), 1000, min_val=200, max_val=10000),
                height=cls._validate_int(w.get("height"), 700, min_val=200, max_val=10000),
                x=w.get("x"),
                y=w.get("y"),
                maximized=bool(w.get("maximized", False)),
                always_on_top=bool(w.get("always_on_top", False)),
            )

        # Chat
        if isinstance(data.get("chat"), dict):
            c = data["chat"]
            builtin_data = _as_dict(c.get("builtin"))
            chat_window = cls._simple_dc_from_dict(
                ChatWindowSettings, _as_dict(builtin_data.get("window"))
            )
            # Load dark/light color settings (with migration from legacy single-color fields)
            dark_data = _as_dict(builtin_data.get("dark_colors"))
            light_data = _as_dict(builtin_data.get("light_colors"))

            # Default dark colors
            dark_defaults = ChatColorSettings()
            # Default light colors
            light_defaults = _default_light_colors()

            # Check for legacy fields and migrate to dark_colors if new structure not present
            if not dark_data:
                # Migrate legacy top-level color fields to dark_colors
                dark_colors = cls._color_settings_from_dict(builtin_data, dark_defaults)
            else:
                dark_colors = cls._color_settings_from_dict(dark_data, dark_defaults)

            light_colors = cls._color_settings_from_dict(light_data, light_defaults)

            builtin = BuiltinChatSettings(
                font_size=cls._validate_int(
                    builtin_data.get("font_size"), 13, min_val=8, max_val=72
                ),
                show_timestamps=builtin_data.get("show_timestamps", False),
                timestamp_format=builtin_data.get("timestamp_format", "12h"),
                show_badges=builtin_data.get("show_badges", True),
                show_mod_badges=builtin_data.get("show_mod_badges", True),
                show_emotes=builtin_data.get("show_emotes", True),
                animate_emotes=builtin_data.get("animate_emotes", True),
                line_spacing=cls._validate_int(
                    builtin_data.get("line_spacing"), 4, min_val=0, max_val=20
                ),
                max_messages=cls._validate_int(
                    builtin_data.get("max_messages"), 1000, min_val=100, max_val=50000
                ),
                emote_providers=builtin_data.get("emote_providers", ["7tv", "bttv", "ffz"]),
                show_alternating_rows=builtin_data.get("show_alternating_rows", True),
                show_metrics=builtin_data.get("show_metrics", True),
                blocked_users=builtin_data.get("blocked_users", []),
                blocked_user_names=builtin_data.get("blocked_user_names", {}),
                highlight_keywords=builtin_data.get("highlight_keywords", []),
                user_nicknames=builtin_data.get("user_nicknames", {}),
                user_nickname_display_names=builtin_data.get("user_nickname_display_names", {}),
                user_notes=builtin_data.get("user_notes", {}),
                user_note_display_names=builtin_data.get("user_note_display_names", {}),
                use_platform_name_colors=builtin_data.get("use_platform_name_colors", True),
                show_stream_title=builtin_data.get("show_stream_title", True),
                show_socials_banner=builtin_data.get("show_socials_banner", True),
                show_sub_anniversary_banner=builtin_data.get("show_sub_anniversary_banner", True),
                dismissed_sub_anniversaries=builtin_data.get("dismissed_sub_anniversaries", {}),
                spellcheck_enabled=builtin_data.get("spellcheck_enabled", True),
                autocorrect_enabled=builtin_data.get("autocorrect_enabled", True),
                user_card_hover=builtin_data.get("user_card_hover", True),
                always_on_top=builtin_data.get("always_on_top", False),
                moderated_message_display=builtin_data.get(
                    "moderated_message_display", "strikethrough"
                ),
                window=chat_window,
                dark_colors=dark_colors,
                light_colors=light_colors,
            )
            # Chat logging settings
            log_data = _as_dict(c.get("logging"))
            chat_logging = ChatLoggingSettings(
                enabled=log_data.get("enabled", False),
                max_disk_mb=cls._validate_int(
                    log_data.get("max_disk_mb"), 100, min_val=10, max_val=5000
                ),
                log_format=log_data.get("log_format", "jsonl"),
                load_history_on_open=log_data.get("load_history_on_open", True),
                history_lines=cls._validate_int(
                    log_data.get("history_lines"), 100, min_val=10, max_val=1000
                ),
            )
            settings.chat = ChatSettings(
                enabled=c.get("enabled", True),
                mode=c.get("mode", "builtin"),
                browser=c.get("browser", "default"),
                url_type=c.get("url_type", 0),
                auto_open=c.get("auto_open", False),
                new_window=c.get("new_window", True),
                recent_channels=c.get("recent_channels", []),
                builtin=builtin,
                logging=chat_logging,
            )

        # Channel info
        if isinstance(data.get("channel_info"), dict):
            settings.channel_info = cls._simple_dc_from_dict(
                ChannelInfoSettings, data["channel_info"]
            )

        # Channel icons
        if isinstance(data.get("channel_icons"), dict):
            settings.channel_icons = cls._simple_dc_from_dict(
                ChannelIconSettings, data["channel_icons"]
            )

        # Performance (with validation to prevent resource exhaustion)
        if isinstance(data.get("performance"), dict):
            perf = data["performance"]
            settings.performance = PerformanceSettings(
                youtube_concurrency=cls._validate_int(
                    perf.get("youtube_concurrency"), 10, min_val=1, max_val=50
                ),
                kick_concurrency=cls._validate_int(
                    perf.get("kick_concurrency"), 10, min_val=1, max_val=50
                ),
            )

        # Logging
        if isinstance(data.get("logging"), dict):
            settings.logging = cls._simple_dc_from_dict(LoggingSettings, data["logging"])

        # Whatever the file held, every field ends up with a value of the
        # type the rest of the app expects.
        _repair_types(settings, cls())

        return settings

    def _to_dict(
        self,
        exclude_secrets: bool = False,
        keyring_ok: dict[str, bool] | None = None,
    ) -> dict[str, Any]:
        """Convert Settings to a dictionary.

        If exclude_secrets is True, sensitive tokens/cookies are omitted
        for platforms where keyring storage succeeded. Secrets for platforms
        where keyring failed are kept in the dict as fallback.

        Args:
            exclude_secrets: Whether to exclude secrets (True when keyring is available).
            keyring_ok: Per-platform keyring success status. Keys: "twitch", "youtube",
                "kick". If None, all platforms are treated as successful.
        """
        if keyring_ok is None:
            keyring_ok = {"twitch": True, "youtube": True, "kick": True}

        def _enum_dict_factory(items: list[tuple[str, Any]]) -> dict[str, Any]:
            return {k: v.value if isinstance(v, _Enum) else v for k, v in items}

        result: dict[str, Any] = asdict(self, dict_factory=_enum_dict_factory)

        if exclude_secrets:
            if keyring_ok.get("twitch", True):
                for key in (
                    "access_token",
                    "refresh_token",
                    "browser_auth_token",
                    "client_secret",
                ):
                    result["twitch"].pop(key, None)
            if keyring_ok.get("youtube", True):
                result["youtube"].pop("cookies", None)
            if keyring_ok.get("kick", True):
                for key in ("access_token", "refresh_token", "client_secret"):
                    result["kick"].pop(key, None)

        return result


# ---------------------------------------------------------------------------
# Importing settings from an export file
# ---------------------------------------------------------------------------

# Never taken from an import file. An export is something people pass around
# ("here is my channel list"), so it must not be able to hand over credentials,
# choose which program runs, point the app at paths on another machine, or
# move windows. apply_imported_settings() reports these when a file sets them.
_IMPORT_EXCLUDED: frozenset[str] = frozenset(
    {
        # Secrets
        "twitch.client_id",
        "twitch.client_secret",
        "twitch.access_token",
        "twitch.refresh_token",
        "twitch.browser_auth_token",
        "youtube.api_key",
        "youtube.cookies",
        "kick.client_id",
        "kick.client_secret",
        "kick.access_token",
        "kick.refresh_token",
        # Programs and their arguments
        "streamlink.path",
        "streamlink.player",
        "streamlink.player_args",
        "streamlink.additional_args",
        # Directories and files
        "streamlink.record_directory",
        "logging.log_directory",
        "notifications.custom_sound_path",
        "notifications.mention_custom_sound_path",
        # Window geometry
        "window.width",
        "window.height",
        "window.x",
        "window.y",
        "window.maximized",
        "chat.builtin.window.width",
        "chat.builtin.window.height",
        "chat.builtin.window.x",
        "chat.builtin.window.y",
    }
)

# Also never imported, but not worth telling the user about: these record
# something about this installation rather than a preference. A login name
# belongs to the account whose credentials are not imported, and several
# places treat a non-empty one as "signed in".
_IMPORT_LOCAL_STATE: frozenset[str] = frozenset(
    {
        "close_to_tray_asked",
        "twitch.login_name",
        "youtube.login_name",
        "kick.login_name",
        "chaturbate.login_name",
    }
)

# The same limits _from_dict applies when loading settings.json.
_IMPORT_INT_RANGES: dict[str, tuple[int, int]] = {
    "refresh_interval": (10, 3600),
    "emote_cache_mb": (50, 5000),
    "notifications.timeout_seconds": (0, 60),
    "chat.builtin.font_size": (8, 72),
    "chat.builtin.line_spacing": (0, 20),
    "chat.builtin.max_messages": (100, 50000),
    "chat.logging.max_disk_mb": (10, 5000),
    "chat.logging.history_lines": (10, 1000),
    "performance.youtube_concurrency": (1, 50),
    "performance.kick_concurrency": (1, 50),
}

# String settings that are really a choice from a fixed list.
_IMPORT_CHOICES: dict[str, frozenset[str]] = {
    "custom_theme_base": frozenset({"dark", "light"}),
    "notifications.backend": frozenset({"auto", "dbus", "notify-send"}),
    "notifications.urgency": frozenset({"low", "normal", "critical"}),
    "chat.mode": frozenset({"browser", "builtin"}),
    "chat.browser": frozenset({"default", "chrome", "chromium", "edge", "firefox"}),
    "chat.builtin.timestamp_format": frozenset({"12h", "24h"}),
    "chat.builtin.moderated_message_display": frozenset({"strikethrough", "truncated", "hidden"}),
    "chat.logging.log_format": frozenset({"jsonl", "text"}),
    "logging.log_level": frozenset({"INFO", "DEBUG"}),
}

_IMPORT_TIME_FIELDS = frozenset(
    {"notifications.quiet_hours_start", "notifications.quiet_hours_end"}
)
_HH_MM_RE = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
_IMPORT_COLOR_PREFIXES = ("chat.builtin.dark_colors.", "chat.builtin.light_colors.")


def _imported_value(dotted: str, current: Any, raw: Any) -> Any:
    """Validate one imported value against the field it is for.

    Returns the value to assign, or ``_MISMATCH`` to keep the current one.
    """
    if isinstance(current, _Enum):
        # bool is an int, and True == 1 would otherwise select a member.
        if isinstance(raw, bool):
            return _MISMATCH
        try:
            return type(current)(raw)
        except (ValueError, TypeError, KeyError):
            return _MISMATCH

    value = _conform(current, raw)
    if value is _MISMATCH:
        return _MISMATCH
    if dotted in _IMPORT_INT_RANGES:
        low, high = _IMPORT_INT_RANGES[dotted]
        return max(low, min(high, value))
    if dotted in _IMPORT_CHOICES and value not in _IMPORT_CHOICES[dotted]:
        return _MISMATCH
    if dotted in _IMPORT_TIME_FIELDS and not _HH_MM_RE.fullmatch(value):
        return _MISMATCH
    if dotted.startswith(_IMPORT_COLOR_PREFIXES) and not is_hex_color(value):
        return _MISMATCH
    return value


def _apply_imported(target: Any, data: dict[str, Any], prefix: str, skipped: list[str]) -> None:
    for f in dc_fields(target):
        if f.name not in data:
            continue
        raw = data[f.name]
        dotted = prefix + f.name
        current = getattr(target, f.name)

        if is_dataclass(current):
            if isinstance(raw, dict):
                _apply_imported(current, raw, dotted + ".", skipped)
            continue
        if dotted in _IMPORT_LOCAL_STATE:
            continue
        if dotted in _IMPORT_EXCLUDED:
            if raw is not None and raw != "" and raw != current:
                skipped.append(dotted)
            continue

        value = _imported_value(dotted, current, raw)
        if value is _MISMATCH:
            continue
        # Lists and dicts are refilled rather than replaced, for the same
        # reason the sub-objects are: something may be holding on to them.
        if isinstance(current, list):
            current[:] = value
        elif isinstance(current, dict):
            current.clear()
            current.update(value)
        else:
            setattr(target, f.name, value)


def apply_imported_settings(settings: Settings, data: dict[str, Any]) -> list[str]:
    """Copy the preferences from an export file's ``settings`` object into ``settings``.

    Values are assigned field by field **in place**: every sub-object
    (``settings.streamlink``, ``.notifications``, ``.chat`` and so on) and
    every list and dict keeps its identity, because the stream launcher, the
    notifier, the chat launcher and the API clients hold references to them.

    Missing keys, unknown keys, values of the wrong type, unknown enum members
    and unknown choices are ignored, leaving the current value. Numbers are
    clamped to the same ranges as when settings.json is loaded.

    Never imported: secrets, anything naming a program or its arguments,
    directories and file paths, and window geometry (``_IMPORT_EXCLUDED``), and
    the account state in ``_IMPORT_LOCAL_STATE``.

    Returns the dotted names of the ``_IMPORT_EXCLUDED`` fields the file tried
    to set to a non-empty value different from the current one, in settings
    order, so the caller can tell the user what was left alone.
    """
    skipped: list[str] = []
    if isinstance(data, dict):
        _apply_imported(settings, data, "", skipped)
    return skipped
