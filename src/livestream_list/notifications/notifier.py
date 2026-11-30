"""Desktop notification handler."""

import asyncio
import concurrent.futures
import html
import logging
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from ..core.models import Livestream
from ..core.platform import IS_FLATPAK, IS_WINDOWS, SUBPROCESS_NO_WINDOW, host_command
from ..core.settings import NotificationSettings

logger = logging.getLogger(__name__)

APP_NAME = "Livestream List (Qt)"

# How long one way of showing a notification may take before we give up on it.
_TRANSPORT_TIMEOUT = 10.0


class Notifier:
    """Handles desktop notifications for stream events.

    Two ways of showing a notification exist: the ``notify-send`` program
    (run on the host when inside Flatpak) and the desktop-notifier library,
    which speaks D-Bus on Linux and uses native toasts on Windows. Which one
    is used follows the ``backend`` preference:

    - ``notify-send``: only notify-send.
    - ``dbus``: only desktop-notifier.
    - ``auto``: notify-send when it is there, otherwise desktop-notifier; and
      if notify-send turns out not to work, desktop-notifier from then on.

    A notification is handed to a background thread and exactly one of them
    shows it. The caller never waits, and a notification that could not be
    shown is logged rather than dropped silently.
    """

    def __init__(
        self,
        settings: NotificationSettings,
        on_open_stream: Callable[[Livestream], None] | None = None,
    ) -> None:
        self.settings = settings
        self.on_open_stream = on_open_stream
        self._notifier: Any = None
        self._backend = "none"
        self._backend_setting = ""
        # Set once notify-send has failed, so "auto" stops trying it first.
        self._notify_send_broken = False
        self._pending_streams: dict[str, Livestream] = {}
        self._notification_log: list[dict[str, Any]] = []
        # Deliveries run on one long-lived event loop in a daemon thread:
        # desktop-notifier needs a running loop for its D-Bus connection and
        # for the Watch button callback, and the GUI thread must not wait on
        # a subprocess or a bus call.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_lock = threading.Lock()
        # The most recent delivery, so tests (and nothing else) can wait for it.
        self._last_delivery: concurrent.futures.Future[bool] | None = None
        self._init_backend()

    def _init_backend(self) -> None:
        """Initialize the notification backend based on settings."""
        backend = self.settings.backend
        if backend not in ("auto", "dbus", "notify-send"):
            logger.warning(f"Unknown backend: {backend}, using auto")
            backend = self.settings.backend = "auto"
        self._backend_setting = backend

        if backend != "notify-send" and self._notifier is None:
            try:
                from desktop_notifier import DesktopNotifier

                self._notifier = DesktopNotifier(app_name=APP_NAME, app_icon=None)
            except Exception as e:
                logger.warning(f"desktop-notifier is not usable: {e}")

        transports = self._transports()
        self._backend = transports[0] if transports else "none"
        if transports:
            logger.info(f"Using {self._backend} backend for notifications")
        else:
            logger.error(f"No notification backend available (preference: {backend})")

    def _notify_send_available(self) -> bool:
        """Whether running notify-send is worth trying."""
        if IS_WINDOWS:
            return False
        if IS_FLATPAK:
            # It runs on the host, which we cannot inspect cheaply. Trying it
            # tells us, and a failure falls back to desktop-notifier.
            return True
        return shutil.which("notify-send") is not None

    def _transports(self) -> list[str]:
        """The ways to show a notification right now, in the order to try them."""
        if self.settings.backend != self._backend_setting:
            # The preference was changed in place; nothing calls update_settings().
            self._init_backend()
        backend = self._backend_setting
        if backend == "notify-send":
            order = ["notify-send"]
        elif backend == "dbus":
            order = ["desktop-notifier"]
        elif self._notify_send_broken:
            order = ["desktop-notifier", "notify-send"]
        else:
            order = ["notify-send", "desktop-notifier"]
        return [
            transport
            for transport in order
            if (transport == "notify-send" and self._notify_send_available())
            or (transport == "desktop-notifier" and self._notifier is not None)
        ]

    def _is_quiet_hours(self) -> bool:
        """Check if current time falls within quiet hours."""
        if not self.settings.quiet_hours_enabled:
            return False
        try:
            now = datetime.now().strftime("%H:%M")
            start = self.settings.quiet_hours_start
            end = self.settings.quiet_hours_end
            if start <= end:
                # Same-day range (e.g., 09:00 to 17:00)
                return start <= now < end
            else:
                # Crosses midnight (e.g., 22:00 to 08:00)
                return now >= start or now < end
        except Exception:
            return False

    def _play_sound(self, sound_path: str | None = None) -> None:
        """Play a notification sound file.

        Args:
            sound_path: Path to a sound file, or None to play the system default.
        """
        try:
            if sys.platform == "win32":
                import winsound

                if sound_path and os.path.isfile(sound_path):
                    winsound.PlaySound(sound_path, winsound.SND_FILENAME | winsound.SND_ASYNC)
                else:
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                return

            if sound_path and os.path.isfile(sound_path):
                # Custom sound file — play directly
                for player_cmd in [
                    ["paplay", sound_path],
                    ["aplay", sound_path],
                    ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", sound_path],
                ]:
                    if shutil.which(player_cmd[0]):
                        subprocess.Popen(
                            player_cmd,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        return
            else:
                # Default sound — play freedesktop sound file directly via paplay
                # (canberra-gtk-play returns success but produces no audio from Qt)
                for path in [
                    "/usr/share/sounds/freedesktop/stereo/message-new-instant.oga",
                    "/usr/share/sounds/freedesktop/stereo/message.oga",
                ]:
                    if os.path.isfile(path) and shutil.which("paplay"):
                        subprocess.Popen(
                            ["paplay", path],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        return
        except Exception as e:
            logger.warning(f"Failed to play notification sound: {e}")

    def update_settings(self, settings: NotificationSettings) -> None:
        """Update settings and reinitialize backend if needed."""
        old_backend = self.settings.backend
        self.settings = settings
        if settings.backend != old_backend:
            self._init_backend()

    # ------------------------------------------------------------------
    # Delivery
    # ------------------------------------------------------------------

    def _notify_send_command(self, title: str, body: str) -> list[str]:
        """Build the notify-send command line for a notification.

        Title and body come from stream titles and chat messages. They go
        after ``--`` so that text beginning with a dash ("--- CHILL STREAM
        ---") is not read as an option, which made notify-send exit without
        showing anything. The body is escaped because notification servers
        render it as markup: a raw ``<`` or ``&`` garbled the text, and a
        chatter could put a disguised link into a mention notification.
        """
        cmd = ["notify-send", f"--app-name={APP_NAME}"]

        # Urgency (only add when non-default)
        if self.settings.urgency in ("low", "critical"):
            cmd.extend(["--urgency", self.settings.urgency])

        # Timeout (notify-send uses milliseconds)
        if self.settings.timeout_seconds > 0:
            cmd.extend(["--expire-time", str(self.settings.timeout_seconds * 1000)])

        cmd.extend(["--", title, html.escape(body, quote=False)])
        return host_command(cmd)

    async def _notify_send(self, title: str, body: str) -> bool:
        """Show a notification with notify-send. True if it reported success."""
        process = await asyncio.create_subprocess_exec(
            *self._notify_send_command(title, body),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **SUBPROCESS_NO_WINDOW,
        )
        _out, err = await process.communicate()
        if process.returncode != 0:
            detail = (err or b"").decode("utf-8", errors="replace").strip()[:300]
            logger.warning("notify-send exited with %s: %s", process.returncode, detail)
            return False
        return True

    async def _desktop_notify(self, title: str, body: str, watch_key: str | None) -> bool:
        """Show a notification through desktop-notifier."""
        from desktop_notifier import Button, Urgency

        buttons = []
        if self.on_open_stream and watch_key:
            _key = watch_key

            def _on_watch() -> None:
                self._handle_watch(_key)

            buttons.append(Button(title="Watch", on_pressed=_on_watch))

        urgency_map = {
            "low": Urgency.Low,
            "normal": Urgency.Normal,
            "critical": Urgency.Critical,
        }
        # Freedesktop notification servers treat the body as markup; Windows
        # toasts take plain text and would show the entities literally.
        message = html.escape(body, quote=False) if sys.platform.startswith("linux") else body
        timeout = self.settings.timeout_seconds
        await self._notifier.send(
            title=title,
            message=message,
            urgency=urgency_map.get(self.settings.urgency, Urgency.Normal),
            buttons=buttons,  # Pass empty list, not None
            timeout=timeout if timeout > 0 else -1,
        )
        return True

    async def _deliver(
        self, transports: list[str], title: str, body: str, watch_key: str | None
    ) -> bool:
        """Show one notification, by the first transport that manages it."""
        for transport in transports:
            try:
                if transport == "notify-send":
                    shown = await asyncio.wait_for(
                        self._notify_send(title, body), _TRANSPORT_TIMEOUT
                    )
                else:
                    shown = await asyncio.wait_for(
                        self._desktop_notify(title, body, watch_key), _TRANSPORT_TIMEOUT
                    )
            except asyncio.TimeoutError:
                # It may yet appear, so trying another way could show it twice.
                logger.warning("Notification via %s timed out: %s", transport, title)
                return False
            except Exception as e:
                logger.warning("Notification via %s failed: %s", transport, e)
                shown = False
            if shown:
                return True
            if transport == "notify-send":
                self._notify_send_broken = True
        logger.warning("Notification could not be shown: %s", title)
        return False

    def _delivery_loop(self) -> asyncio.AbstractEventLoop:
        """The background event loop deliveries run on, started on first use."""
        with self._loop_lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()

                def run() -> None:
                    asyncio.set_event_loop(loop)
                    loop.run_forever()

                threading.Thread(target=run, daemon=True, name="notifier").start()
                self._loop = loop
            return self._loop

    def _post(self, title: str, body: str, watch_key: str | None = None) -> None:
        """Hand a notification to the delivery thread. Returns at once; never raises."""
        try:
            transports = self._transports()
            if not transports:
                logger.warning(
                    "Notification not shown, no notification backend is available "
                    "(preference: %s): %s",
                    self.settings.backend,
                    title,
                )
                return
            self._last_delivery = asyncio.run_coroutine_threadsafe(
                self._deliver(transports, title, body, watch_key), self._delivery_loop()
            )
        except Exception:
            logger.warning("Could not send notification: %s", title, exc_info=True)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _stream_notification_text(self, livestream: Livestream) -> tuple[str, str]:
        """Title and body for a "now live" notification."""
        title = f"{livestream.display_name} is live!"

        body_parts = []
        if self.settings.show_game and livestream.game:
            body_parts.append(f"Playing: {livestream.game}")
        if self.settings.show_title and livestream.title:
            body_parts.append(livestream.title)

        body = "\n".join(body_parts) if body_parts else "Stream is now live"
        return title, body

    async def notify_stream_online(self, livestream: Livestream) -> None:
        """Send a notification that a stream is now live."""
        if not self.settings.enabled:
            return

        # Check if channel is excluded
        channel_key = livestream.channel.unique_key
        if channel_key in self.settings.excluded_channels:
            return

        # Check platform filter
        platform_str = livestream.channel.platform.value
        if platform_str not in self.settings.platform_filter:
            return

        # Check quiet hours
        if self._is_quiet_hours():
            return

        title, body = self._stream_notification_text(livestream)
        await self._send_notification(title, body, channel_key, livestream)

    async def send_test_notification(self) -> bool:
        """Send a test notification. Returns True if successful."""
        title = "Livestream List"
        body = "Test notification - notifications are working!"
        return await self._send_notification(title, body)

    async def _send_notification(
        self,
        title: str,
        body: str,
        channel_key: str | None = None,
        livestream: Livestream | None = None,
    ) -> bool:
        """Send a notification using the configured backend."""
        transports = self._transports()
        if not transports:
            logger.warning("No notification backend available")
            return False

        if channel_key and livestream:
            self._pending_streams[channel_key] = livestream

        future = asyncio.run_coroutine_threadsafe(
            self._deliver(transports, title, body, channel_key), self._delivery_loop()
        )
        return await asyncio.wrap_future(future)

    def _handle_watch(self, channel_key: str) -> None:
        """Handle watch button click."""
        if self.on_open_stream and channel_key in self._pending_streams:
            livestream = self._pending_streams[channel_key]
            try:
                self.on_open_stream(livestream)
            except Exception as e:
                logger.error(f"Error handling watch callback: {e}")

    def send_notification_sync(self, livestream: Livestream, is_test: bool = False) -> None:
        """Send a "now live" notification without waiting for it to be shown.

        Thread-safe and safe on the GUI thread: delivery happens on the
        notifier's own thread.

        Args:
            livestream: The livestream to notify about.
            is_test: If True, bypasses enabled check and exclusion list.
        """
        # Skip enabled check for test notifications
        if not is_test and not self.settings.enabled:
            return

        # Check if channel is excluded (skip for test)
        channel_key = livestream.channel.unique_key
        if not is_test and channel_key in self.settings.excluded_channels:
            return

        # Check platform filter (skip for test)
        if not is_test:
            platform_str = livestream.channel.platform.value
            if platform_str not in self.settings.platform_filter:
                return

        # Check quiet hours (skip for test)
        if not is_test and self._is_quiet_hours():
            return

        # Store for Watch button callback
        self._pending_streams[channel_key] = livestream

        title, body = self._stream_notification_text(livestream)
        self._post(title, body, watch_key=channel_key)

        # The sound and the log entry do not depend on the popup having been
        # shown: with no notification backend at all they are all there is.
        # Play sound directly (notify-send hints don't work on all DEs)
        if self.settings.sound_enabled or is_test:
            self._play_sound(self.settings.custom_sound_path or None)

        if not is_test:
            self._log_notification(livestream)

    def send_raid_notification_sync(
        self, channel_name: str, raider_name: str, viewer_count: int
    ) -> None:
        """Send a raid notification without waiting for it to be shown.

        Args:
            channel_name: Display name of the channel being raided.
            raider_name: Display name of the raider.
            viewer_count: Number of viewers in the raid.
        """
        if not self.settings.raid_notifications_enabled:
            return

        if self._is_quiet_hours():
            return

        title = f"Raid on {channel_name}!"
        body = f"{raider_name} raided with {viewer_count:,} viewers"
        self._post(title, body)

        if self.settings.sound_enabled:
            self._play_sound(self.settings.custom_sound_path or None)

    def _play_mention_sound(self) -> None:
        """Play a distinct sound for @mention notifications.

        Uses bell.oga (different from stream-live's message-new-instant.oga),
        or the user's custom mention sound path if configured.
        """
        custom = self.settings.mention_custom_sound_path
        if custom and os.path.isfile(custom):
            self._play_sound(custom)
            return
        if sys.platform == "win32":
            import winsound

            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            return
        # Default: freedesktop bell sound
        for path in [
            "/usr/share/sounds/freedesktop/stereo/bell.oga",
            "/usr/share/sounds/freedesktop/stereo/complete.oga",
        ]:
            if os.path.isfile(path) and shutil.which("paplay"):
                subprocess.Popen(
                    ["paplay", path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return

    def send_mention_notification_sync(
        self, channel_name: str, sender_name: str, text_preview: str
    ) -> None:
        """Send a desktop notification for an @mention.

        Args:
            channel_name: Display name of the channel.
            sender_name: Display name of the person who mentioned us.
            text_preview: Preview of the message text (truncated).
        """
        if not self.settings.mention_notifications_enabled:
            return

        if self._is_quiet_hours():
            return

        title = f"@mention in {channel_name}"
        body = f"{sender_name}: {text_preview[:100]}"
        self._post(title, body)

        self._play_mention_sound()

    def test_mention_notification_sync(self) -> None:
        """Send a test @mention notification (bypasses enabled check)."""
        self._post("@mention in Test Channel", "TestUser: hey @you check this out!")

        self._play_mention_sound()

    def _log_notification(self, livestream: Livestream) -> None:
        """Record a notification in the in-memory log (max 50 entries)."""
        entry = {
            "channel_key": livestream.channel.unique_key,
            "display_name": livestream.display_name,
            "platform": livestream.channel.platform.value,
            "title": livestream.title or "",
            "game": livestream.game or "",
            "timestamp": datetime.now(timezone.utc),
        }
        self._notification_log.append(entry)
        if len(self._notification_log) > 50:
            self._notification_log = self._notification_log[-50:]

    @property
    def notification_log(self) -> list[dict[str, Any]]:
        """Read-only access to the notification log (most recent last)."""
        return list(self._notification_log)

    async def clear_all(self) -> None:
        """Clear all pending notifications."""
        try:
            if self._notifier:
                future = asyncio.run_coroutine_threadsafe(
                    self._notifier.clear_all(), self._delivery_loop()
                )
                await asyncio.wrap_future(future)
            self._pending_streams.clear()
        except Exception as e:
            logger.error(f"Failed to clear notifications: {e}")

    @property
    def backend_name(self) -> str:
        """Get a human-readable name for the current backend."""
        transports = self._transports()
        backend = transports[0] if transports else "none"
        if backend == "desktop-notifier":
            return "D-Bus (desktop-notifier)"
        elif backend == "notify-send":
            return "notify-send"
        return "None"
