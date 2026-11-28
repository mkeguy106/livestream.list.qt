"""Validating and opening URLs that came from the network.

Chat messages, stream titles, profile bios and social links are all written by
strangers. Anything that hands one of their URLs to the desktop goes through
here, so a ``file:``, ``javascript:`` or custom-scheme link can never be opened,
and so the browser launch never blocks the GUI thread.
"""

from __future__ import annotations

import logging
import threading
import webbrowser
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_WEB_SCHEMES = frozenset({"http", "https"})


def is_web_url(url: object) -> bool:
    """True when ``url`` is an absolute http(s) URL with a host.

    Control characters and whitespace are rejected: they have no place in a
    URL and are how a crafted value smuggles a second argument or a newline
    into whatever consumes it.
    """
    if not isinstance(url, str) or not url:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in _WEB_SCHEMES and bool(parts.hostname)


def open_url(url: object) -> bool:
    """Open ``url`` in the default browser without blocking the caller.

    Returns False, and opens nothing, unless ``url`` passes `is_web_url`.

    ``webbrowser.open`` waits on the launched process for several seconds, so
    it always runs on a daemon thread; calling it on the GUI thread freezes
    the window.
    """
    if not is_web_url(url):
        logger.warning("Refusing to open a non-web URL: %r", str(url)[:200])
        return False
    assert isinstance(url, str)
    threading.Thread(target=_open, args=(url,), daemon=True, name="open-url").start()
    return True


def _open(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        logger.warning("Could not open %s in a browser", url, exc_info=True)
