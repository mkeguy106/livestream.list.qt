"""Streamlink integration for launching streams."""

import asyncio
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Callable
from datetime import datetime, timezone
from typing import IO, Any

from .chaturbate_relay import ChaturbateRelay, RelayError
from .models import LaunchMethod, Livestream, StreamPlatform, StreamQuality
from .platform import IS_FLATPAK, IS_WINDOWS, SUBPROCESS_NO_WINDOW, host_command
from .settings import StreamlinkSettings
from .urls import open_url

logger = logging.getLogger(__name__)

# Options whose value is a credential: the Twitch browser session token, or
# whatever header or cookie the user added under "additional arguments".
_SECRET_VALUE_FLAGS = frozenset({"--twitch-api-header", "--http-header", "--http-cookie"})
_AUTH_SCHEME_RE = re.compile(r"\b((?:OAuth|Bearer)\s+)\S+", re.IGNORECASE)
# Signed playlist URLs (what yt-dlp resolves to) carry their tokens in the query.
_SECRET_QUERY_RE = re.compile(
    r"([?&][^=&#\s]*(?:token|sig|auth|key|secret|pass|session)[^=&#\s]*=)[^&#\s]+",
    re.IGNORECASE,
)


def redact_command(cmd: list[str]) -> str:
    """Join a command for logging, with every secret value replaced by ``***``.

    The Twitch header holds the browser's ``auth-token`` cookie, which is a
    full twitch.tv session rather than a scoped OAuth grant, and users paste
    their logs into public bug reports. Every log line that prints a command
    must go through here.
    """
    parts: list[str] = []
    hide_next = False
    for raw in cmd:
        arg = str(raw)
        if hide_next:
            parts.append("***")
            hide_next = False
            continue
        flag, has_value, _value = arg.partition("=")
        if flag in _SECRET_VALUE_FLAGS:
            if has_value:
                parts.append(f"{flag}=***")
            else:
                parts.append(arg)
                hide_next = True
            continue
        arg = _AUTH_SCHEME_RE.sub(r"\1***", arg)
        arg = _SECRET_QUERY_RE.sub(r"\1***", arg)
        parts.append(arg)
    return " ".join(parts)


# How soon a streamlink exit counts as "rejected at the door". When we can
# read streamlink's output the text decides and the window is only a sanity
# bound; when the console window owns the output the exit code is all we have,
# so the window is the original, tighter one.
_AUTH_FAILURE_WINDOW = 15.0
_BLIND_AUTH_FAILURE_WINDOW = 3.0
# Twitch answers a bad token with {"error": "Unauthorized", "message": 'The
# "Authorization" token is invalid.'}, which streamlink prints as
# 'error: Unauthorized: The "Authorization" token is invalid.'
_AUTH_FAILURE_RE = re.compile(r"unauthorized|authorization\W+token", re.IGNORECASE)
# Only the start of a stream's output is kept; errors that end a launch are there.
_KEPT_OUTPUT_BYTES = 64 * 1024

# Programs known to exist on the host, by name, with when they were found
# (monotonic seconds). Inside Flatpak every lookup is a flatpak-spawn round
# trip, and preflight() is called on the GUI thread, so a hit is reused for a
# while. Misses are never cached: someone who just installed mpv must not be
# told it is still missing.
_host_programs_found: dict[str, float] = {}
_HOST_FOUND_TTL = 300.0
_HOST_LOOKUP_TIMEOUT = 3.0
_HOST_LOOKUP_SCRIPT = (
    'for p in "$@"; do '
    'if command -v "$p" >/dev/null 2>&1; then echo found; else echo missing; fi; '
    "done"
)


def _lookup_names(program: str) -> list[str]:
    """Names to try for a configured program.

    Older streamlink accepted arguments inside ``--player`` ("mpv --fs"), so a
    value with spaces that is not itself a program is retried as its first word.
    """
    names = [program]
    if any(ch.isspace() for ch in program):
        try:
            first = shlex.split(program)[0]
        except (ValueError, IndexError):
            first = ""
        if first and first != program:
            names.append(first)
    return names


def _missing_programs(programs: list[str]) -> list[str]:
    """Return the entries of ``programs`` that cannot be found where they will run.

    Natively that is this process's PATH. Inside Flatpak streams are started on
    the host through ``flatpak-spawn --host``, so the host's PATH is what
    counts, and the sandbox's own PATH says nothing. If the host cannot be
    asked (no answer within a few seconds), nothing is reported missing: the
    launch goes ahead and fails with its own error if it must.
    """
    if not IS_FLATPAK:
        return [
            program
            for program in programs
            if not any(shutil.which(name) for name in _lookup_names(program))
        ]

    now = time.monotonic()
    unknown = [
        name
        for program in programs
        for name in _lookup_names(program)
        if now - _host_programs_found.get(name, -_HOST_FOUND_TTL) >= _HOST_FOUND_TTL
    ]
    if unknown:
        try:
            result = subprocess.run(
                ["flatpak-spawn", "--host", "sh", "-c", _HOST_LOOKUP_SCRIPT, "sh", *unknown],
                capture_output=True,
                text=True,
                timeout=_HOST_LOOKUP_TIMEOUT,
            )
            answers = result.stdout.split()
        except Exception as e:
            logger.debug("Could not look for %s on the host: %s", unknown, e)
            return []
        if len(answers) != len(unknown) or set(answers) - {"found", "missing"}:
            logger.debug("Unexpected answer looking for %s on the host", unknown)
            return []
        for name, answer in zip(unknown, answers, strict=True):
            if answer == "found":
                _host_programs_found[name] = now
            else:
                _host_programs_found.pop(name, None)

    return [
        program
        for program in programs
        if not any(name in _host_programs_found for name in _lookup_names(program))
    ]


def _where_looked(program: str) -> str:
    """Describe where a program was looked for, for an error message."""
    if os.path.dirname(program):
        place = "at that location"
    else:
        place = "on the PATH"
    if IS_FLATPAK:
        place += " of the host system (this app runs in Flatpak and starts players outside it)"
    return place


def _validate_additional_args(args_str: str) -> list[str]:
    """Validate and parse additional arguments safely.

    Uses shlex.split for proper parsing and validates that all args
    start with - or -- to prevent command injection.
    """
    if not args_str:
        return []

    try:
        args = shlex.split(args_str)
    except ValueError as e:
        logger.warning(f"Invalid additional_args syntax: {e}")
        return []

    validated = []
    prev_was_flag = False
    for arg in args:
        if arg.startswith("-"):
            validated.append(arg)
            # Flag that takes a value (no =, so next arg is likely its value)
            prev_was_flag = "=" not in arg
        elif prev_was_flag:
            # Value for the previous flag (e.g., "debug" after "--loglevel")
            validated.append(arg)
            prev_was_flag = False
        else:
            logger.warning(f"Skipping invalid argument (must start with -): {arg}")
            prev_was_flag = False
    return validated


class StreamlinkLauncher:
    """Launches streams using streamlink."""

    def __init__(
        self,
        settings: StreamlinkSettings,
        twitch_auth_token: Callable[[], str] | None = None,
        chaturbate_relay: ChaturbateRelay | None = None,
    ) -> None:
        self.settings = settings
        self._twitch_auth_token = twitch_auth_token
        # Chaturbate streams play through this (see core/chaturbate_relay.py).
        # Cheap to make: its server only starts on the first stream. Made here,
        # not on first use, so parallel launches cannot each build their own.
        self._relay = chaturbate_relay if chaturbate_relay is not None else ChaturbateRelay()
        # The relay session behind each running Chaturbate player. Changes
        # together with _active_streams, under _lock, so ending one stream can
        # never end the session of a newer launch of the same channel.
        self._relay_urls: dict[str, str] = {}
        # Why the most recent launch() returned None, in words a user can act
        # on. Empty when the last launch started a process.
        self.last_error: str = ""
        # Track active streams: {channel_key: (process, livestream)}
        self._active_streams: dict[str, tuple[subprocess.Popen[Any], Livestream]] = {}
        # Channels with a launch() in flight. Checking for a running stream,
        # resolving the URL (seconds, for yt-dlp) and registering the new
        # process cannot happen under the lock, so this is what stops a second
        # click from starting a second player that nothing tracks.
        self._launching: set[str] = set()
        # Processes this launcher terminated itself, so their exit is not
        # mistaken for streamlink giving up.
        self._stopped_by_us: weakref.WeakSet[subprocess.Popen[Any]] = weakref.WeakSet()
        # Callbacks for when a stream stops
        self._on_stream_stopped: list[Callable[[str], None]] = []
        # Callbacks for when a turbo-authenticated launch fails
        self._on_turbo_auth_failed: list[Callable[[Livestream], None]] = []
        # Callbacks for when streamlink fails due to unrecognized arguments
        self._on_unrecognized_args: list[Callable[[str], None]] = []
        # Lock to protect _active_streams from concurrent access
        self._lock = threading.Lock()

    def on_stream_stopped(self, callback: Callable[[str], None]) -> None:
        """Register callback for when a stream stops playing."""
        self._on_stream_stopped.append(callback)

    def on_turbo_auth_failed(self, callback: Callable[[Livestream], None]) -> None:
        """Register callback for when a turbo-authenticated launch fails quickly."""
        self._on_turbo_auth_failed.append(callback)

    def on_unrecognized_args(self, callback: Callable[[str], None]) -> None:
        """Register callback for when streamlink exits due to unrecognized arguments."""
        self._on_unrecognized_args.append(callback)

    @property
    def chaturbate_relay(self) -> ChaturbateRelay:
        """The relay Chaturbate streams play through (the hover preview uses it too)."""
        return self._relay

    def is_playing(self, channel_key: str) -> bool:
        """Check if a stream is currently playing."""
        with self._lock:
            if channel_key not in self._active_streams:
                return False
            process, _ = self._active_streams[channel_key]
            # Check if process is still running
            if process.poll() is None:
                return True
            # Process has exited, clean up
            del self._active_streams[channel_key]
            relay_url = self._relay_urls.pop(channel_key, "")
        if relay_url:
            self._relay.release(relay_url)
        return False

    def get_playing_streams(self) -> list[str]:
        """Get list of channel keys that are currently playing."""
        # Clean up dead processes first
        self.cleanup_dead_processes()
        with self._lock:
            return list(self._active_streams.keys())

    def cleanup_dead_processes(self) -> list[str]:
        """Remove dead processes from tracking. Returns list of stopped channel keys."""
        stopped = []
        released = []
        # Collect stopped keys while holding lock
        with self._lock:
            for key in list(self._active_streams.keys()):
                process, _ = self._active_streams[key]
                if process.poll() is not None:
                    del self._active_streams[key]
                    stopped.append(key)
                    if relay_url := self._relay_urls.pop(key, ""):
                        released.append(relay_url)

        # The process is gone, but it may have handed the stream to a player
        # that is still running; the relay keeps the session while it is used.
        for relay_url in released:
            self._relay.release(relay_url)

        # Fire callbacks outside of lock to avoid deadlocks
        for key in stopped:
            for callback in self._on_stream_stopped:
                try:
                    callback(key)
                except Exception as e:
                    logger.error(f"Stream stopped callback error: {e}")
        return stopped

    def stop_stream(self, channel_key: str) -> bool:
        """Stop a playing stream."""
        with self._lock:
            if channel_key not in self._active_streams:
                return False
            process, _ = self._active_streams[channel_key]
            try:
                self._stopped_by_us.add(process)
                process.terminate()
                # Give it a moment to terminate gracefully
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                del self._active_streams[channel_key]
                relay_url = self._relay_urls.pop(channel_key, "")
            except Exception as e:
                logger.error(f"Failed to stop stream: {e}")
                return False
        if relay_url:
            self._relay.close(relay_url)

        # Fire callbacks outside of lock to avoid deadlocks
        for callback in self._on_stream_stopped:
            try:
                callback(channel_key)
            except Exception as e:
                logger.error(f"Stream stopped callback error: {e}")
        return True

    def stop_all_streams(self) -> None:
        """Stop all playing streams."""
        with self._lock:
            keys = list(self._active_streams.keys())
        for key in keys:
            self.stop_stream(key)

    def is_available(self) -> bool:
        """Check if streamlink is installed and accessible."""
        return not _missing_programs([self.settings.path or "streamlink"])

    def preflight(self, livestream: Livestream) -> str | None:
        """Say why ``livestream`` cannot be launched, or return None if it can.

        Checks that the programs this launch needs exist where they will run:
        streamlink and the configured player for the streamlink method, the
        player alone for the yt-dlp method (which runs the player directly).
        Inside Flatpak both run on the host, so that is where it looks.

        Safe on the GUI thread: natively it only searches PATH; inside Flatpak
        it makes at most one short host call, and remembers what it found.
        """
        method = self._get_launch_method(livestream.channel.platform)
        if self._uses_relay(livestream) or method == LaunchMethod.YT_DLP:
            needed = [("The video player", self.settings.player or "mpv")]
        else:
            needed = [("Streamlink", self.settings.path or "streamlink")]
            # With no player set, streamlink picks its own (its config, or VLC).
            if self.settings.player:
                needed.append(("The video player", self.settings.player))

        missing = set(_missing_programs([program for _label, program in needed]))
        if not missing:
            return None
        problems = [
            f'{label} was not found: looked for "{program}" {_where_looked(program)}.'
            for label, program in needed
            if program in missing
        ]
        return " ".join(problems) + " Install it, or set where it is in Preferences > Playback."

    def get_version(self) -> str | None:
        """Get the installed streamlink version."""
        try:
            cmd = host_command([self.settings.path, "--version"])
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5,
                **SUBPROCESS_NO_WINDOW,
            )
            if result.returncode == 0:
                # Parse version from output like "streamlink 6.5.0"
                parts = result.stdout.strip().split()
                if len(parts) >= 2:
                    return str(parts[1])
            return None
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return None

    def _twitch_auth_header(self, livestream: Livestream) -> str | None:
        """The Twitch API header to send for this stream, or None when there is none."""
        if (
            self.settings.twitch_turbo
            and livestream.channel.platform == StreamPlatform.TWITCH
            and self._twitch_auth_token
        ):
            token = self._twitch_auth_token()
            if token:
                return f"Authorization=OAuth {token}"
        return None

    def build_command(
        self,
        livestream: Livestream,
        quality: StreamQuality | None = None,
    ) -> list[str]:
        """Build the streamlink command for a stream."""
        cmd = [self.settings.path or "streamlink"]

        # Player
        if self.settings.player:
            cmd.extend(["--player", self.settings.player])

        # Player arguments
        if self.settings.player_args:
            cmd.extend(["--player-args", self.settings.player_args])

        # Additional arguments (validated to prevent command injection)
        if self.settings.additional_args:
            cmd.extend(_validate_additional_args(self.settings.additional_args))

        # Twitch Turbo: pass browser auth-token for ad-free viewing.
        # The token stays on the command line on purpose. The only other way
        # in is a file passed with --config, and naming any --config makes
        # streamlink skip the user's own config file; in Flatpak the file
        # would also have to sit at a path both the sandbox and the host see.
        header = self._twitch_auth_header(livestream)
        if header:
            cmd.extend(["--twitch-api-header", header])

        # Record to disk
        if self.settings.record_streams and self.settings.record_directory:
            record_dir = os.path.expanduser(self.settings.record_directory)
            if os.path.isdir(record_dir):
                # Safe filename: ChannelName_2026-02-16_14-30-00.ts
                safe_name = re.sub(r"[^\w\-.]", "_", livestream.channel.display_name or "")
                timestamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d_%H-%M-%S")
                filename = f"{safe_name}_{timestamp}.ts"
                record_path = os.path.join(record_dir, filename)
                cmd.extend(["--record", record_path])

        # Stream URL
        cmd.append(livestream.stream_url)

        # Quality
        quality = quality or self.settings.default_quality
        cmd.append(quality.value)

        return cmd

    def _find_ytdlp(self) -> str | None:
        """Find yt-dlp executable, checking PATH and Python venv."""
        path = shutil.which("yt-dlp")
        if not path:
            path = shutil.which("yt-dlp", path=os.path.dirname(sys.executable))
        return path

    def _resolve_stream_url(self, url: str) -> str | None:
        """Use yt-dlp to resolve a stream URL to a direct playable URL.

        Returns the direct URL (e.g. HLS manifest) or None on failure.
        """
        ytdlp = self._find_ytdlp()
        if not ytdlp:
            return None
        try:
            result = subprocess.run(
                [ytdlp, "-g", "-f", "best", "--no-warnings", url],
                capture_output=True,
                text=True,
                timeout=15,
                **SUBPROCESS_NO_WINDOW,
            )
            if result.returncode == 0 and result.stdout.strip():
                return str(result.stdout.strip().splitlines()[0])
        except Exception as e:
            logger.warning(f"yt-dlp URL resolve failed: {e}")
        return None

    def _build_ytdlp_command(self, livestream: Livestream) -> list[str]:
        """Build command to launch stream directly with player (using yt-dlp backend).

        Resolves the stream URL via yt-dlp first, then passes the direct URL to the
        player. This avoids relying on mpv's built-in ytdl_hook which may be outdated.
        """
        cmd = [self.settings.player or "mpv"]

        # Player arguments (validated to prevent command injection)
        if self.settings.player_args:
            cmd.extend(_validate_additional_args(self.settings.player_args))

        # Resolve stream URL via yt-dlp to get a direct playable URL
        direct_url = self._resolve_stream_url(livestream.stream_url)
        if direct_url:
            logger.info(f"Resolved stream URL via yt-dlp for {livestream.channel.display_name}")
            cmd.append(f"--force-media-title={livestream.channel.display_name}")
            cmd.append(direct_url)
        else:
            # Fallback: pass original URL and let mpv's ytdl_hook handle it
            logger.warning("yt-dlp resolve failed, falling back to mpv ytdl_hook")
            cmd.append(livestream.stream_url)

        return cmd

    @staticmethod
    def _uses_relay(livestream: Livestream) -> bool:
        """Whether this stream plays through the app's relay instead of streamlink or yt-dlp.

        Chaturbate's video servers refuse every client that does not look like
        a browser, which rules out both; streamlink has no Chaturbate plugin anyway.
        """
        return livestream.channel.platform == StreamPlatform.CHATURBATE

    def _build_relay_command(self, livestream: Livestream, relay_url: str) -> list[str]:
        """The player command for a Chaturbate stream served at ``relay_url``."""
        player = self.settings.player or "mpv"
        cmd = [player]
        is_mpv = os.path.basename(player).lower().startswith("mpv")
        if is_mpv:
            # mpv's popular low-latency profile skips stream probing, which
            # cannot open Chaturbate's HLS (separate audio and video). Before
            # the user's own arguments, so an explicit choice there wins.
            cmd.append("--demuxer-lavf-probe-info=auto")
        if self.settings.player_args:
            cmd.extend(_validate_additional_args(self.settings.player_args))
        if is_mpv:
            name = livestream.channel.display_name or livestream.channel.channel_id
            cmd.append(f"--force-media-title={name}")
        cmd.append(relay_url)
        return cmd

    @staticmethod
    def _drain(stream: IO[bytes]) -> str:
        """Read a process's output until it closes; return the start of it as text.

        The pipe has to be emptied for as long as the process lives or it
        would block on a full pipe, but a long stream must not pile up in memory.
        """
        kept = bytearray()
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                if len(kept) < _KEPT_OUTPUT_BYTES:
                    kept.extend(chunk[: _KEPT_OUTPUT_BYTES - len(kept)])
        except (ValueError, OSError):
            pass  # Pipe closed under us
        return kept.decode("utf-8", errors="replace")

    def _watch_streamlink(
        self,
        process: subprocess.Popen[Any],
        livestream: Livestream,
        token_sent: bool,
        can_read_output: bool,
    ) -> None:
        """Work out why a streamlink launch ended (runs in a daemon thread).

        Reports two things the user can fix: arguments this streamlink does
        not know, and a Twitch token that Twitch rejected. Anything else that
        ends a stream (channel offline, player closed, us stopping it) is not
        an authentication failure and must not be reported as one.
        """
        started = time.monotonic()
        output = ""
        try:
            if can_read_output and process.stdout is not None:
                output = self._drain(process.stdout)
                process.wait(timeout=5)
            else:
                # The console window is reading the output; all we can see is
                # how quickly the process went away.
                process.wait(timeout=_BLIND_AUTH_FAILURE_WINDOW)
        except subprocess.TimeoutExpired:
            return  # Still running: the stream is working
        elapsed = time.monotonic() - started

        with self._lock:
            stopped_by_us = process in self._stopped_by_us
        if stopped_by_us or process.returncode == 0:
            return

        if process.returncode == 2 and "error: unrecognized arguments:" in output:
            # Extract the unrecognized argument(s) from the error line
            bad_args = ""
            for err_line in output.splitlines():
                if "error: unrecognized arguments:" in err_line:
                    bad_args = err_line.split("error: unrecognized arguments:")[-1].strip()
                    break
            logger.warning(f"Streamlink unrecognized arguments: {bad_args}")
            for args_callback in self._on_unrecognized_args:
                try:
                    args_callback(bad_args)
                except Exception as e:
                    logger.error(f"Unrecognized args callback error: {e}")
            return

        if not token_sent:
            return  # Nothing was authenticated, so nothing was rejected
        if can_read_output:
            rejected = elapsed <= _AUTH_FAILURE_WINDOW and bool(_AUTH_FAILURE_RE.search(output))
        else:
            rejected = True
        if not rejected:
            return
        logger.warning("Streamlink exited early with the Twitch token rejected")
        for callback in self._on_turbo_auth_failed:
            try:
                callback(livestream)
            except Exception as e:
                logger.error(f"Turbo auth failed callback error: {e}")

    def _get_launch_method(self, platform: StreamPlatform) -> LaunchMethod:
        """Get the configured launch method for a platform."""
        if platform == StreamPlatform.TWITCH:
            return self.settings.twitch_launch_method
        elif platform == StreamPlatform.YOUTUBE:
            return self.settings.youtube_launch_method
        elif platform == StreamPlatform.KICK:
            return self.settings.kick_launch_method
        elif platform == StreamPlatform.CHATURBATE:
            return self.settings.chaturbate_launch_method
        # Default to streamlink for unknown platforms
        return LaunchMethod.STREAMLINK

    def _fail(self, reason: str) -> None:
        """Record why a launch did not happen."""
        self.last_error = reason
        logger.error("Stream not launched: %s", reason)

    def launch(
        self,
        livestream: Livestream,
        quality: StreamQuality | None = None,
    ) -> subprocess.Popen[Any] | None:
        """Launch a stream using the configured method for the platform.

        Returns the process, or None if nothing was started. On None,
        ``last_error`` says why, except when the call was dropped because a
        launch of the same stream was already under way; that is not an error
        and leaves ``last_error`` to the launch in progress.
        """
        if not self.settings.enabled:
            self._fail(
                'Stream playback is disabled ("streamlink.enabled" is off in settings.json).'
            )
            return None

        channel_key = livestream.stream_key
        with self._lock:
            if channel_key in self._launching:
                logger.info("Already launching %s, ignoring the repeat request", channel_key)
                return None
            self._launching.add(channel_key)
        try:
            return self._launch(livestream, quality, channel_key)
        finally:
            with self._lock:
                self._launching.discard(channel_key)

    def _launch(
        self,
        livestream: Livestream,
        quality: StreamQuality | None,
        channel_key: str,
    ) -> subprocess.Popen[Any] | None:
        """Start the player for one stream. The caller holds the launching marker."""
        # Before touching a stream that is already playing: if the new one
        # cannot start, the old one should keep running.
        problem = self.preflight(livestream)
        if problem:
            self._fail(problem)
            return None

        # Stop existing stream for this channel if any (is_playing/stop_stream use lock)
        if self.is_playing(channel_key):
            self.stop_stream(channel_key)

        # Get the launch method for this platform
        launch_method = self._get_launch_method(livestream.channel.platform)

        uses_relay = self._uses_relay(livestream)
        runs_streamlink = not uses_relay and launch_method == LaunchMethod.STREAMLINK
        token_sent = False
        relay_url = ""
        if uses_relay:
            try:
                # Blocks on one or two requests to Chaturbate.
                relay_url = self._relay.open(livestream.channel.channel_id, channel_key)
            except RelayError as e:
                self._fail(str(e))
                return None
            cmd = host_command(self._build_relay_command(livestream, relay_url))
            logger.info(f"Launching via Chaturbate relay: {redact_command(cmd)}")
        elif launch_method == LaunchMethod.YT_DLP:
            cmd = host_command(self._build_ytdlp_command(livestream))
            logger.info(f"Launching via yt-dlp: {redact_command(cmd)}")
        else:
            # LaunchMethod.STREAMLINK
            token_sent = self._twitch_auth_header(livestream) is not None
            cmd = host_command(self.build_command(livestream, quality))
            logger.info(f"Launching via streamlink: {redact_command(cmd)}")

        try:
            # Streamlink writes its messages, errors included, to stdout. When
            # no console window will read them we do, to tell failures apart.
            watch_output = False
            if self.settings.show_console:
                stdout_target = subprocess.PIPE
                stderr_target = subprocess.STDOUT
            elif runs_streamlink:
                stdout_target = subprocess.PIPE
                stderr_target = subprocess.STDOUT
                watch_output = True
            else:
                stdout_target = subprocess.DEVNULL
                stderr_target = subprocess.DEVNULL
            popen_kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                )
            else:
                popen_kwargs["start_new_session"] = True
            process = subprocess.Popen(
                cmd,
                stdout=stdout_target,
                stderr=stderr_target,
                **popen_kwargs,
            )
        except Exception as e:
            if relay_url:
                self._relay.close(relay_url)
            program = cmd[2] if cmd[:2] == ["flatpak-spawn", "--host"] and len(cmd) > 2 else cmd[0]
            self._fail(f'Could not start "{program}": {e}')
            return None

        # Track this stream
        with self._lock:
            self._active_streams[channel_key] = (process, livestream)
            if relay_url:
                self._relay_urls[channel_key] = relay_url
            else:
                self._relay_urls.pop(channel_key, None)
        self.last_error = ""

        # Watch streamlink launches for the failures we can explain. With the
        # console window on there is only something to watch for if a Twitch
        # token went along.
        if runs_streamlink and (watch_output or token_sent):
            threading.Thread(
                target=self._watch_streamlink,
                args=(process, livestream, token_sent, watch_output),
                daemon=True,
                name="streamlink-watch",
            ).start()

        return process

    async def launch_async(
        self,
        livestream: Livestream,
        quality: StreamQuality | None = None,
    ) -> asyncio.subprocess.Process | None:
        """Launch streamlink asynchronously."""
        if not self.settings.enabled:
            logger.warning("Streamlink is disabled")
            return None

        if not self.is_available():
            logger.error("Streamlink is not available")
            return None

        cmd = host_command(self.build_command(livestream, quality))
        logger.info(f"Launching: {redact_command(cmd)}")

        try:
            async_kwargs: dict[str, Any] = {}
            if not IS_WINDOWS:
                async_kwargs["start_new_session"] = True
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                **async_kwargs,
            )
            return process
        except Exception as e:
            logger.error(f"Failed to launch streamlink: {e}")
            return None


def open_in_browser(livestream: Livestream) -> bool:
    """Open the stream URL in the default browser (never blocks the caller)."""
    return open_url(livestream.stream_url)


def open_chat_in_browser(livestream: Livestream) -> bool:
    """Open the chat URL in the default browser (never blocks the caller)."""
    chat_url = livestream.chat_url
    if not chat_url:
        return False
    return open_url(chat_url)
