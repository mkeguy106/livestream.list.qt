"""Link tooltip previews, and the background-call plumbing the chat widget uses.

Two things live here.

`BackgroundCalls` runs a callable off the GUI thread for one owner widget. It
exists because a ``QThread`` parented to a chat widget is destroyed with it:
closing a tab while a preview or user-card fetch was still running aborted the
whole process ("QThread: Destroyed while thread is still running").

`LinkPreviewCache` fetches the ``<title>`` of a link a chatter posted, when the
user hovers it. That URL is chosen by a stranger and fetched from the user's
machine, so `fetch_title` refuses anything that is not a public web address,
on the first request and on every redirect.
"""

from __future__ import annotations

import asyncio
import html
import inspect
import ipaddress
import itertools
import logging
import re
import socket
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from PySide6.QtCore import QObject, Signal

from ...core.urls import is_web_url

logger = logging.getLogger(__name__)

MAX_CACHE_SIZE = 200
FETCH_BYTES = 16384  # Read first 16KB to find <title>
FETCH_TIMEOUT = 5  # seconds, for any single connect or read
FETCH_DEADLINE = 8.0  # seconds, for the whole fetch including redirects
MAX_REDIRECTS = 5
MAX_TITLE_LENGTH = 100

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_USER_AGENT = "Mozilla/5.0 (compatible; LinkPreview/1.0)"

# Regex to extract <title> from HTML
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

# NAT64 maps an IPv4 address into the low 32 bits of this prefix (RFC 6052).
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

# A host-name label that is a decimal, octal or hex number.
_NUMERIC_LABEL_RE = re.compile(r"^(?:\d+|0x[0-9a-f]*)$", re.IGNORECASE)


# --- running work off the GUI thread ----------------------------------------


class _ResultBridge(QObject):
    """Carries results from worker threads to the GUI thread.

    One instance serves the whole process and is never deleted, so a thread
    that finishes late always has a live object to emit on. Delivery to the
    interested `BackgroundCalls` is a queued connection that Qt drops by
    itself when that receiver is destroyed.
    """

    finished = Signal(int, bool, object)  # call id, succeeded, result


_bridge: _ResultBridge | None = None
_call_ids = itertools.count(1)


def _result_bridge() -> _ResultBridge:
    global _bridge
    if _bridge is None:
        _bridge = _ResultBridge()
    return _bridge


def _run_call(
    bridge: _ResultBridge, call_id: int, task: Callable[[], Any], error_log_level: int
) -> None:
    succeeded = True
    result: Any = None
    try:
        if inspect.iscoroutinefunction(task):
            loop = asyncio.new_event_loop()
            try:
                result = loop.run_until_complete(task())
            finally:
                loop.close()
        else:
            result = task()
    except Exception as e:
        succeeded = False
        logger.log(error_log_level, f"Background call failed: {e}", exc_info=True)
    try:
        bridge.finished.emit(call_id, succeeded, result)
    except RuntimeError:
        # The application is shutting down and took the bridge with it.
        pass


class BackgroundCalls(QObject):
    """Runs callables off the GUI thread on behalf of one owner.

    The work runs on daemon threads that no QObject owns, so destroying the
    owner while a call is in flight is harmless: nothing waits for the thread,
    and nothing is torn down under it. The result comes back on the GUI thread
    through a signal. Once this object is destroyed (it is a child of the
    owner) or `cancel_all` is called, late results are dropped instead of
    reaching callbacks that would touch deleted widgets.
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._callbacks: dict[int, Callable[[Any], None]] = {}
        _result_bridge().finished.connect(self._on_finished)

    def start(
        self,
        task: Callable[[], Any],
        on_result: Callable[[Any], None],
        *,
        error_log_level: int = logging.DEBUG,
    ) -> None:
        """Run ``task`` (sync or ``async def``) and pass its result to ``on_result``.

        ``on_result`` runs on the GUI thread. It is not called if the task
        raises, or if the call was cancelled first.
        """
        call_id = next(_call_ids)
        self._callbacks[call_id] = on_result
        threading.Thread(
            target=_run_call,
            args=(_result_bridge(), call_id, task, error_log_level),
            daemon=True,
            name="chat-background-call",
        ).start()

    def cancel_all(self) -> None:
        """Forget every pending callback. The threads finish on their own."""
        self._callbacks.clear()

    def pending_count(self) -> int:
        return len(self._callbacks)

    def _on_finished(self, call_id: int, succeeded: bool, result: object) -> None:
        callback = self._callbacks.pop(call_id, None)
        if callback is not None and succeeded:
            callback(result)


# --- fetching a page title safely -------------------------------------------


class _RefusedError(Exception):
    """The URL points somewhere a link preview must not go."""


def _is_public_address(address: str) -> bool:
    """True when ``address`` is an IP address on the public internet.

    Loopback, private (RFC 1918, unique-local), link-local, carrier-grade NAT,
    multicast, unspecified and reserved ranges are all refused, so a link in
    chat cannot make the app send requests to the user's own machine, router
    or other LAN devices.
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop any IPv6 zone
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        # Judge an IPv4 address wrapped in IPv6 by the address it really is.
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return embedded.is_global and not embedded.is_multicast
    return ip.is_global and not ip.is_multicast


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    return True


class _PublicOnlyResolver(AbstractResolver):
    """Resolves host names, refusing any that lead to a non-public address.

    aiohttp connects to the addresses a resolver returns, so the address that
    was checked is the address that is used; a name cannot be re-resolved to
    something else between the check and the connection.
    """

    def __init__(self, inner: AbstractResolver | None = None) -> None:
        self._inner = inner or aiohttp.ThreadedResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[Any]:
        results = await self._inner.resolve(host, port, family)
        if not results or not all(_is_public_address(str(r["host"])) for r in results):
            raise OSError(f"Link preview refused: {host} is not a public address")
        return list(results)

    async def close(self) -> None:
        await self._inner.close()


def _check_target(url: str) -> None:
    """Raise `_RefusedError` unless ``url`` may be requested at all.

    Host names are vetted by `_PublicOnlyResolver` when they are resolved.
    aiohttp does not ask the resolver about IP literals, so those are checked
    here.
    """
    if not is_web_url(url):
        raise _RefusedError(url)
    host = (urlsplit(url).hostname or "").rstrip(".")
    if _is_ip_literal(host):
        if not _is_public_address(host):
            raise _RefusedError(url)
    elif _NUMERIC_LABEL_RE.match(host.rpartition(".")[2]):
        # 127.1, 0x7f.0.0.1, 2130706433, 127.000.000.001: not addresses by the
        # strict rules above, but resolvers and HTTP libraries further down
        # read them as IPv4 and would never consult the resolver about them.
        # No real host name ends in a numeric label, so refuse them outright.
        raise _RefusedError(url)


def _extract_title(document: str) -> str:
    match = _TITLE_RE.search(document)
    if not match:
        return ""
    # The result is plain text: whatever markup or entities the page put in
    # its title, the tooltip shows it literally (see safe_text.plain_tooltip).
    title = " ".join(html.unescape(match.group(1)).split())
    if len(title) > MAX_TITLE_LENGTH:
        title = title[: MAX_TITLE_LENGTH - 3] + "..."
    return title


async def _fetch_title(url: str) -> str:
    timeout = aiohttp.ClientTimeout(
        total=FETCH_DEADLINE, sock_connect=FETCH_TIMEOUT, sock_read=FETCH_TIMEOUT
    )
    connector = aiohttp.TCPConnector(resolver=_PublicOnlyResolver(), force_close=True)
    async with aiohttp.ClientSession(
        connector=connector,
        timeout=timeout,
        cookie_jar=aiohttp.DummyCookieJar(),
        headers={"User-Agent": _USER_AGENT, "Accept": "text/html"},
    ) as session:
        # Redirects are followed by hand so each hop is vetted like the first.
        for _hop in range(MAX_REDIRECTS + 1):
            _check_target(url)
            async with session.get(url, allow_redirects=False) as resp:
                if resp.status in _REDIRECT_STATUSES:
                    location = resp.headers.get("Location", "")
                    if not location:
                        return ""
                    url = urljoin(str(resp.url), location)
                    continue
                if resp.status != 200 or resp.content_type != "text/html":
                    return ""
                data = b""
                while len(data) < FETCH_BYTES:
                    chunk = await resp.content.read(FETCH_BYTES - len(data))
                    if not chunk:
                        break
                    data += chunk
                try:
                    document = data.decode(resp.charset or "utf-8", errors="replace")
                except LookupError:  # the page named a charset Python does not know
                    document = data.decode("utf-8", errors="replace")
                return _extract_title(document)
    return ""


def fetch_title(url: str) -> str:
    """Return the page title behind ``url``, or ``""`` if there is none to show.

    Blocking; call it off the GUI thread. Never raises. Only ``text/html``
    responses from public addresses are read, and the whole exchange, slow
    servers and redirects included, is cut off after `FETCH_DEADLINE` seconds.
    """
    loop = asyncio.new_event_loop()
    try:
        # wait_for is the hard stop: ClientTimeout.total restarts per request,
        # so a chain of redirects could otherwise run for several times as long.
        return loop.run_until_complete(asyncio.wait_for(_fetch_title(url), FETCH_DEADLINE))
    except _RefusedError:
        logger.debug("Link preview refused for a non-public or non-web URL")
        return ""
    except Exception as e:
        logger.debug(f"Link preview failed: {type(e).__name__}: {e}")
        return ""
    finally:
        loop.close()


class LinkPreviewCache(QObject):
    """Cache for link preview titles with async background fetching."""

    # Emitted with the URL when a fetch started by `get_or_fetch` completes.
    preview_ready = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._cache: OrderedDict[str, str] = OrderedDict()
        self._pending: set[str] = set()
        self._calls = BackgroundCalls(self)

    def get_or_fetch(self, url: str) -> str | None:
        """Get cached title or start a background fetch.

        Returns:
            The cached title string if available, None if fetch is pending.
            Empty string means the fetch completed but no title was found.
        """
        if url in self._cache:
            return self._cache[url]
        if url in self._pending:
            return None
        # Start background fetch
        self._pending.add(url)
        self._calls.start(
            lambda: fetch_title(url), lambda title: self._on_preview_ready(url, title)
        )
        return None

    def cancel(self) -> None:
        """Drop interest in every fetch that is still running."""
        self._calls.cancel_all()
        self._pending.clear()

    def _on_preview_ready(self, url: str, title: object) -> None:
        """Handle a completed preview fetch."""
        self._pending.discard(url)
        self._cache[url] = title if isinstance(title, str) else ""
        # Evict oldest entries if cache is too large
        while len(self._cache) > MAX_CACHE_SIZE:
            self._cache.popitem(last=False)
        self.preview_ready.emit(url)
