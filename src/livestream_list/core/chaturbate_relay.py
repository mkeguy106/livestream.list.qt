"""Relay Chaturbate's live video to the player through a browser-like client.

Since 2026-12-11 Chaturbate's video CDN (``*.live.mmcdn.com``) answers
``403 w3: Forbidden`` to every request (master playlist, the per-quality
playlists the player re-reads every couple of seconds, and every segment)
unless the TLS handshake looks like a browser's and ``Referer``/``Origin``
name chaturbate.com. Neither ffmpeg (which mpv uses for HLS) nor yt-dlp's
downloader for live HLS can pass that, and streamlink has no Chaturbate plugin.

So the app fetches on the player's behalf. ``ChaturbateRelay`` runs a small
HTTP server on 127.0.0.1. ``open()`` asks Chaturbate for the room's playlist
URL, fetches that playlist once (its token is single-use) with curl_cffi
impersonating Chrome, and returns a local URL to hand to the player. Every
playlist that passes through is rewritten so its links point back at the
relay; segments are passed through as they are.

The relay is not an open proxy: each stream gets an unguessable session id,
and a session only ever forwards to the one CDN host Chaturbate named for it.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final, NamedTuple
from urllib.parse import urljoin, urlsplit

logger = logging.getLogger(__name__)

CONTEXT_URL = "https://chaturbate.com/api/chatvideocontext/{room}/"
# Which browser curl_cffi imitates. Plain clients (curl, ffmpeg, aiohttp) get 403.
IMPERSONATE: Final = "chrome"
BROWSER_HEADERS = {
    "Referer": "https://chaturbate.com/",
    "Origin": "https://chaturbate.com",
}
FETCH_TIMEOUT = 15.0
# How long a session nobody owns survives without a request. A playing player
# asks every ~2 s. Owned sessions (a player the app launched and still sees
# running) never time out: a paused player stops asking once its cache is full.
RELEASED_IDLE_TIMEOUT = 60.0

_ROOM_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_URI_ATTR_RE = re.compile(r'URI="([^"]*)"')

_ROOM_STATUS_TEXT = {
    "offline": "{room} is offline on Chaturbate.",
    "private": "{room} is in a private show.",
    "hidden": "{room} is in a hidden show.",
    "group": "{room} is in a group show.",
    "away": "{room} is away.",
    "password protected": "{room}'s room is password protected.",
}


class RelayError(Exception):
    """A Chaturbate stream could not be opened; the message is for the user."""


class FetchResult(NamedTuple):
    status: int
    content_type: str
    body: bytes


Fetcher = Callable[[str], FetchResult]


def _now() -> float:
    return time.monotonic()


def _new_browser_session() -> Any:
    try:
        from curl_cffi import requests as curl_requests
    except ImportError as e:
        raise RelayError(
            "Playing Chaturbate needs the curl_cffi package, which is not installed "
            f"({e}). Reinstall Livestream List, or run: pip install curl_cffi"
        ) from e
    # One curl handle per session, not per thread: the pool already hands each
    # session to one thread at a time, and per-thread handles would open a new
    # CDN connection for every player connection.
    return curl_requests.Session(impersonate=IMPERSONATE, use_thread_local_curl=False)


class CurlFetcher:
    """GETs a URL the way Chrome on chaturbate.com would. Thread-safe.

    A curl_cffi session is used by one thread at a time, so idle ones wait in
    a pool and each request borrows one; a session keeps its connection to the
    CDN open, which saves a TLS handshake per segment.
    """

    def __init__(self) -> None:
        self._idle: queue.SimpleQueue[Any] = queue.SimpleQueue()

    def __call__(self, url: str) -> FetchResult:
        try:
            session = self._idle.get_nowait()
        except queue.Empty:
            session = _new_browser_session()
        try:
            resp = session.get(url, headers=dict(BROWSER_HEADERS), timeout=FETCH_TIMEOUT)
            result = FetchResult(
                int(resp.status_code),
                str(resp.headers.get("content-type") or ""),
                bytes(resp.content),
            )
        except Exception:
            # A session that failed mid-request may be in any state; drop it.
            close = getattr(session, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass
            raise
        self._idle.put(session)
        return result


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def rewrite_playlist(text: str, playlist_url: str, prefix: str) -> str:
    """Point every link in an HLS playlist that leads to ``playlist_url``'s host at ``prefix``.

    Links are resolved against ``playlist_url`` first, so relative and
    absolute-path forms both work. Links to any other host are left alone:
    the relay would not fetch them anyway.
    """
    origin = _origin(playlist_url)

    def local(uri: str) -> str:
        resolved = urljoin(playlist_url, uri)
        parts = urlsplit(resolved)
        if _origin(resolved) != origin or parts.scheme != "https":
            return uri
        return prefix + parts.path + (f"?{parts.query}" if parts.query else "")

    lines = []
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        ending = line[len(stripped) :]
        if not stripped:
            lines.append(line)
        elif stripped.startswith("#"):
            lines.append(
                _URI_ATTR_RE.sub(lambda m: f'URI="{local(m.group(1))}"', stripped) + ending
            )
        else:
            lines.append(local(stripped.strip()) + ending)
    return "".join(lines)


def _sid_of(url: str) -> str:
    """The session id in a URL ``open()`` returned."""
    return urlsplit(url).path.lstrip("/").partition("/")[0]


def _is_playlist(url: str, content_type: str, body: bytes) -> bool:
    return (
        "mpegurl" in content_type.lower()
        or urlsplit(url).path.endswith(".m3u8")
        or body[:7] == b"#EXTM3U"
    )


@dataclass
class _Session:
    sid: str
    owner_key: str
    room: str
    edge_origin: str
    master: bytes
    # True while a player the app launched is known to be running.
    owned: bool = True
    last_used: float = field(default_factory=_now)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive: the player fetches a segment every second
    server: _RelayServer

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming
        status, content_type, body = self.server.relay._serve(self.path)
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - signature is fixed
        logger.debug("relay: " + format, *args)


class _RelayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, relay: ChaturbateRelay) -> None:
        self.relay = relay
        super().__init__(("127.0.0.1", 0), _Handler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Log instead of printing a traceback to stderr (socketserver's default)."""
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError)):
            # The player hung up mid-transfer: seeking, switching quality, closing.
            logger.debug("Chaturbate relay: player disconnected (%s)", error)
            return
        logger.warning("Chaturbate relay request failed", exc_info=True)


class ChaturbateRelay:
    """Serves Chaturbate streams to a local player. One instance serves every stream."""

    def __init__(self, fetch: Fetcher | None = None) -> None:
        self._fetch: Fetcher = fetch if fetch is not None else CurlFetcher()
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}
        self._server: _RelayServer | None = None

    # --- streams ---------------------------------------------------------------------------

    def open(self, room: str, owner_key: str, *, owned: bool = True) -> str:
        """Start relaying ``room``; return the URL to give the player.

        Blocks for one or two requests to Chaturbate, so call it off the GUI
        thread. A session already open for ``owner_key`` is replaced. An owned
        session lasts until ``release()`` or ``close()``; an unowned one (a
        preview) ends once nothing has asked for it in ``RELEASED_IDLE_TIMEOUT``.
        Raises ``RelayError`` with a message for the user.
        """
        if not _ROOM_RE.fullmatch(room):
            raise RelayError(f'"{room}" is not a Chaturbate username.')

        master_url = self._playlist_url(room)
        try:
            result = self._fetch(master_url)
        except Exception as e:
            raise RelayError(f"Could not reach Chaturbate's video server: {e}") from e
        if result.status != 200:
            raise RelayError(
                f"Chaturbate's video server refused the stream for {room} "
                f"(HTTP {result.status}). Try again in a moment; if it keeps "
                "happening, Chaturbate may have changed how its player connects."
            )

        sid = secrets.token_urlsafe(16)
        master = rewrite_playlist(result.body.decode("utf-8", "replace"), master_url, f"/{sid}")
        session = _Session(sid, owner_key, room, _origin(master_url), master.encode(), owned)
        with self._lock:
            self._drop_idle()
            for old in [s for s in self._sessions.values() if s.owner_key == owner_key]:
                del self._sessions[old.sid]
            self._sessions[sid] = session
        port = self._ensure_server()
        logger.info("Relaying Chaturbate stream for %s", room)
        return f"http://127.0.0.1:{port}/{sid}/master.m3u8"

    def release(self, url: str) -> None:
        """The launched process behind ``url`` has exited.

        That is not always the player: some players hand the URL to an
        instance already running and exit at once. So the session stays for
        as long as something keeps asking for it, and goes once nothing has
        for ``RELEASED_IDLE_TIMEOUT``.
        """
        with self._lock:
            session = self._sessions.get(_sid_of(url))
            if session is not None:
                session.owned = False
                session.last_used = _now()

    def close(self, url: str) -> None:
        """Stop relaying the session behind ``url`` now (the user stopped the stream)."""
        with self._lock:
            self._sessions.pop(_sid_of(url), None)

    def shutdown(self) -> None:
        """End every session and stop the server."""
        with self._lock:
            self._sessions.clear()
            server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()

    # --- internals -------------------------------------------------------------------------

    def _playlist_url(self, room: str) -> str:
        """Ask Chaturbate's room API for the room's (single-use) playlist URL."""
        try:
            result = self._fetch(CONTEXT_URL.format(room=room))
        except Exception as e:
            raise RelayError(f"Could not reach Chaturbate: {e}") from e
        if result.status != 200:
            raise RelayError(f"Chaturbate did not answer for {room} (HTTP {result.status}).")
        try:
            data = json.loads(result.body)
        except ValueError as e:
            raise RelayError(f"Chaturbate sent something unexpected for {room}.") from e
        if not isinstance(data, dict):
            raise RelayError(f"Chaturbate sent something unexpected for {room}.")

        status = str(data.get("room_status") or "")
        url = data.get("hls_source")
        if status != "public" or not isinstance(url, str) or not url:
            template = _ROOM_STATUS_TEXT.get(
                status, "Chaturbate did not offer a stream for {room} (room status: {status})."
            )
            raise RelayError(template.format(room=room, status=status or "unknown"))
        if urlsplit(url).scheme != "https":
            raise RelayError(f"Chaturbate sent an unexpected stream address for {room}.")
        return url

    def _ensure_server(self) -> int:
        with self._lock:
            if self._server is None:
                self._server = _RelayServer(self)
                threading.Thread(
                    target=self._server.serve_forever,
                    daemon=True,
                    name="chaturbate-relay",
                ).start()
            return int(self._server.server_address[1])

    def _drop_idle(self) -> None:
        """Forget unowned sessions nothing has asked for lately. Caller holds the lock."""
        now = _now()
        for stale in [
            s
            for s in self._sessions.values()
            if not s.owned and now - s.last_used > RELEASED_IDLE_TIMEOUT
        ]:
            logger.info("Chaturbate relay session for %s ended (no longer used)", stale.room)
            del self._sessions[stale.sid]

    def _serve(self, path: str) -> FetchResult:
        """Answer one request from the player."""
        sid, _, rest = path.lstrip("/").partition("/")
        with self._lock:
            self._drop_idle()
            session = self._sessions.get(sid)
            if session is not None:
                session.last_used = _now()
        if session is None:
            return FetchResult(404, "text/plain", b"no such stream")
        if rest == "master.m3u8":
            return FetchResult(200, "application/vnd.apple.mpegurl", session.master)

        upstream = f"{session.edge_origin}/{rest}"
        if _origin(upstream) != session.edge_origin or any(c in rest for c in "\\\r\n"):
            return FetchResult(404, "text/plain", b"not relayed")
        try:
            result = self._fetch(upstream)
        except Exception as e:
            logger.warning("Chaturbate relay fetch failed: %s", e)
            return FetchResult(502, "text/plain", b"upstream fetch failed")
        if result.status != 200:
            logger.debug("Chaturbate relay: upstream answered %d", result.status)
            return result
        if _is_playlist(upstream, result.content_type, result.body):
            text = rewrite_playlist(result.body.decode("utf-8", "replace"), upstream, f"/{sid}")
            return FetchResult(200, "application/vnd.apple.mpegurl", text.encode())
        return result
