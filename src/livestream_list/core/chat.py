"""Chat launcher for opening stream chat in browser."""

import logging
import shutil
import subprocess
import threading

from .models import StreamPlatform, is_youtube_channel_id
from .platform import IS_FLATPAK, IS_WINDOWS, host_command
from .settings import ChatSettings
from .urls import is_web_url, open_url

logger = logging.getLogger(__name__)


# Chat URL templates by platform
TWITCH_CHAT_URLS = {
    0: "https://www.twitch.tv/popout/{channel}/chat",  # Popout (recommended)
    1: "https://www.twitch.tv/embed/{channel}/chat",  # Embedded
    2: "https://www.twitch.tv/{channel}/chat",  # Default (legacy)
}

KICK_CHAT_URL = "https://kick.com/popout/{channel}/chat"
YOUTUBE_CHAT_URL = "https://www.youtube.com/live_chat?v={video_id}"

# Browser executable names by platform
if IS_WINDOWS:
    BROWSER_COMMANDS = {
        "chrome": ["chrome", "google-chrome"],
        "chromium": ["chromium"],
        "edge": ["msedge", "microsoft-edge"],
        "firefox": ["firefox"],
    }
else:
    BROWSER_COMMANDS = {
        "chrome": ["google-chrome", "google-chrome-stable", "chrome"],
        "chromium": ["chromium", "chromium-browser"],
        "edge": ["microsoft-edge", "microsoft-edge-stable", "msedge"],
        "firefox": ["firefox"],
    }


class ChatLauncher:
    """Launcher for opening stream chat in browser."""

    def __init__(self, settings: ChatSettings) -> None:
        self.settings = settings

    def get_chat_url(
        self,
        channel: str,
        platform: StreamPlatform = StreamPlatform.TWITCH,
        video_id: str | None = None,
    ) -> str | None:
        """Get the chat URL for a channel based on platform and settings."""
        if platform == StreamPlatform.TWITCH:
            url_template = TWITCH_CHAT_URLS.get(self.settings.url_type, TWITCH_CHAT_URLS[0])
            return url_template.format(channel=channel.lower())
        elif platform == StreamPlatform.KICK:
            return KICK_CHAT_URL.format(channel=channel.lower())
        elif platform == StreamPlatform.YOUTUBE:
            if not video_id:
                logger.warning(f"Cannot open YouTube chat without video ID for {channel}")
                return None
            return YOUTUBE_CHAT_URL.format(video_id=video_id)
        elif platform == StreamPlatform.CHATURBATE:
            return f"https://chaturbate.com/{channel.lower()}"
        else:
            # Fallback to Twitch
            url_template = TWITCH_CHAT_URLS.get(self.settings.url_type, TWITCH_CHAT_URLS[0])
            return url_template.format(channel=channel.lower())

    def _find_browser_executable(self, browser: str) -> str | None:
        """Find the executable path for a browser."""
        if browser == "default":
            return None  # Use system default

        commands = BROWSER_COMMANDS.get(browser, [])
        for cmd in commands:
            if IS_FLATPAK:
                # Check on host system via flatpak-spawn
                try:
                    result = subprocess.run(
                        ["flatpak-spawn", "--host", "which", cmd],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        return cmd  # Return command name, not full path
                except Exception:
                    pass
            else:
                path = shutil.which(cmd)
                if path:
                    return path

        logger.warning(f"Browser '{browser}' not found, falling back to default")
        return None

    def _open_url_in_browser(self, url: str, description: str) -> bool:
        """
        Open a URL in the configured browser, without blocking the caller.

        Args:
            url: The URL to open.
            description: Description for logging (e.g., "chat for channelname").

        Returns:
            True if the URL was handed to a browser, False otherwise.
        """
        # The URL becomes a command-line argument for a browser, and part of
        # it is a channel name from the network.
        if not is_web_url(url):
            logger.warning("Not opening %s: %r is not a web address", description, url)
            return False

        browser = self.settings.browser
        try:
            if browser == "default":
                return self._open_in_default_browser(url, description)
            if IS_FLATPAK:
                # Finding a named browser means asking the host for each of
                # its possible command names, which can take seconds.
                threading.Thread(
                    target=self._open_in_named_browser,
                    args=(browser, url, description),
                    daemon=True,
                    name="open-browser",
                ).start()
                return True
            return self._open_in_named_browser(browser, url, description)
        except Exception as e:
            logger.error(f"Failed to open {description}: {e}")
            return False

    def _open_in_default_browser(self, url: str, description: str) -> bool:
        """Open a URL in the system's default browser.

        "New window" cannot be asked of a default browser: the desktop's URL
        opener (and the portal, inside Flatpak) takes a URL and nothing else.
        """
        opened = open_url(url)
        if opened:
            logger.info(f"Opened {description} in default browser")
        return opened

    def _open_in_named_browser(self, browser: str, url: str, description: str) -> bool:
        """Open a URL in a specific browser, or the default one if it is not installed."""
        try:
            executable = self._find_browser_executable(browser)
            if not executable:
                return self._open_in_default_browser(url, f"{description} (fallback)")
            cmd = [executable]
            if self.settings.new_window:
                cmd.append("--new-window")
            cmd.append(url)
            subprocess.Popen(
                host_command(cmd),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info(f"Opened {description} in {browser}")
            return True
        except Exception as e:
            logger.error(f"Failed to open {description}: {e}")
            return False

    def open_chat(
        self,
        channel: str,
        platform: StreamPlatform = StreamPlatform.TWITCH,
        video_id: str | None = None,
    ) -> bool:
        """
        Open chat for a channel in the configured browser.

        Args:
            channel: The channel name to open chat for.
            platform: The streaming platform.
            video_id: YouTube video ID (required for YouTube chat).

        Returns:
            True if chat was opened successfully, False otherwise.
        """
        if not self.settings.enabled:
            logger.debug("Chat is disabled in settings")
            return False

        url = self.get_chat_url(channel, platform, video_id)
        if not url:
            return False

        return self._open_url_in_browser(url, f"chat for {channel}")

    def get_channel_url(
        self,
        channel: str,
        platform: StreamPlatform = StreamPlatform.TWITCH,
        video_id: str | None = None,
    ) -> str:
        """Get the channel URL for a channel based on platform."""
        if platform == StreamPlatform.TWITCH:
            return f"https://twitch.tv/{channel.lower()}"
        elif platform == StreamPlatform.KICK:
            return f"https://kick.com/{channel.lower()}"
        elif platform == StreamPlatform.YOUTUBE:
            # Prefer direct video URL — the /live endpoint can serve a mobile layout
            if video_id:
                return f"https://www.youtube.com/watch?v={video_id}"
            if channel.startswith("@"):
                return f"https://youtube.com/{channel}/live"
            elif is_youtube_channel_id(channel):
                return f"https://youtube.com/channel/{channel}/live"
            else:
                return f"https://youtube.com/@{channel}/live"
        elif platform == StreamPlatform.CHATURBATE:
            return f"https://chaturbate.com/{channel.lower()}"
        else:
            return f"https://twitch.tv/{channel.lower()}"

    def open_channel(
        self,
        channel: str,
        platform: StreamPlatform = StreamPlatform.TWITCH,
        video_id: str | None = None,
    ) -> bool:
        """
        Open channel page in the configured browser.

        Args:
            channel: The channel name to open.
            platform: The streaming platform.
            video_id: YouTube video ID (uses direct URL instead of /live endpoint).

        Returns:
            True if page was opened successfully, False otherwise.
        """
        url = self.get_channel_url(channel, platform, video_id=video_id)
        return self._open_url_in_browser(url, f"channel {channel}")

    def open_chat_app_mode(
        self,
        channel: str,
        platform: StreamPlatform = StreamPlatform.TWITCH,
        video_id: str | None = None,
    ) -> bool:
        """
        Open chat in app mode (Chrome/Chromium/Edge only).

        This opens the chat without browser UI elements (address bar, etc.),
        similar to Twitch's popout window.

        Args:
            channel: The channel name to open chat for.
            platform: The streaming platform.
            video_id: YouTube video ID (required for YouTube chat).

        Returns:
            True if chat was opened successfully, False otherwise.
        """
        if not self.settings.enabled:
            return False

        url = self.get_chat_url(channel, platform, video_id)
        if not url:
            return False
        browser = self.settings.browser

        # App mode only works with Chromium-based browsers
        if browser in ("chrome", "chromium", "edge"):
            executable = self._find_browser_executable(browser)
            if executable:
                try:
                    cmd = host_command([executable, f"--app={url}"])
                    subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    logger.info(f"Opened chat for {channel} in {browser} app mode")
                    return True
                except Exception as e:
                    logger.error(f"Failed to open chat in app mode: {e}")

        # Fall back to regular open
        return self.open_chat(channel, platform, video_id)
