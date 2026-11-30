"""YouTube chat widget using embedded QWebEngineView.

Also home to the pieces every embedded web chat shares (the Chaturbate widget
and the sign-in windows import them from here): host matching, the cookie
tracker and the page class that decides where navigations may go.
"""

from __future__ import annotations

import html
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from ...core.models import Livestream
from ...core.settings import get_data_dir
from ...core.urls import open_url
from ..safe_text import plain_tooltip, safe_link
from ..theme import get_theme, is_dark_mode
from .chat_widget import DismissibleBanner

if TYPE_CHECKING:
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile

    from ...core.settings import BuiltinChatSettings

logger = logging.getLogger(__name__)

# Pattern for !commands in stream titles
_COMMAND_RE = re.compile(r"(![a-zA-Z]\w*)")

# QWebEngine imports are deferred to avoid crashing Flatpak builds
# where libgssapi_krb5.so.2 may be missing from the runtime.
_webengine_available: bool | None = None

# Shared persistent profile (singleton)
_shared_profile: QWebEngineProfile | None = None

# The host the app talks to with the profile's cookies (InnerTube requests and
# the chat page itself).
_YOUTUBE_REQUEST_HOST = "www.youtube.com"

# Hosts the chat view's main frame may visit. google.com is here because
# YouTube bounces through accounts.google.com to refresh a session and through
# consent.google.com in the EU; without them a signed-in chat would not load.
_YOUTUBE_CHAT_HOSTS = ("youtube.com", "google.com")


def _ensure_webengine() -> bool:
    """Lazily import QWebEngine modules. Returns True if available."""
    global _webengine_available
    if _webengine_available is not None:
        return _webengine_available
    try:
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile  # noqa: F401
        from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401

        _webengine_available = True
    except ImportError:
        logger.warning("QWebEngine not available — YouTube embedded chat disabled")
        _webengine_available = False
    return _webengine_available


# ---------------------------------------------------------------------------
# Host matching
# ---------------------------------------------------------------------------


def host_matches(host: str, domains: Iterable[str]) -> bool:
    """True when ``host`` is one of ``domains`` or a subdomain of one.

    Always an exact or dot-suffix comparison. A substring test would accept
    ``chaturbate.com.evil.example`` and ``notyoutube.com``.
    """
    host = host.lower().strip(".")
    if not host:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def cookie_applies(cookie_domain: str, request_host: str) -> bool:
    """Would a browser send a cookie stored under ``cookie_domain`` to ``request_host``?

    Chromium and Qt both write a domain cookie with a leading dot
    (``.youtube.com``, sent to every subdomain) and a host-only cookie without
    one (``www.youtube.com``, sent to that host alone).
    """
    cookie_domain = cookie_domain.lower()
    if not cookie_domain.strip("."):
        return False
    if cookie_domain.startswith("."):
        return request_host == cookie_domain[1:] or request_host.endswith(cookie_domain)
    return request_host == cookie_domain


# ---------------------------------------------------------------------------
# Cookie tracking
# ---------------------------------------------------------------------------

# Microseconds between the Chromium epoch (1601-01-01) and the Unix epoch.
_CHROMIUM_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000

CookieKey = tuple[str, str]  # (domain, name)


class CookieTracker:
    """The cookies of one site in a web profile, as the app may replay them.

    Two sources are merged. The profile's SQLite database has what was
    persisted by earlier runs (``loadAllCookies()`` does not replay those
    through ``cookieAdded``), and the ``cookieAdded``/``cookieRemoved`` signals
    carry what changed in this run, which Chromium only writes to the database
    some time later.

    Cookies are keyed by (domain, name), so a cookie of the same name on
    another domain can neither replace nor remove the real one, and only
    cookies whose domain passes ``applies`` are kept at all.

    Readers run on worker threads (the API clients) while the signals arrive
    on the GUI thread, hence the lock.
    """

    # Chromium replaces a cookie by removing the old one and adding the new
    # one, so a removal is only believed once this long has passed with no
    # replacement. Without the delay a reader on another thread can catch the
    # gap and see a logged-in session as logged out.
    REMOVAL_GRACE_SECONDS = 5.0

    def __init__(
        self,
        applies: Callable[[str], bool],
        session_cookie: str,
        db_path: Callable[[], Path],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._applies = applies
        self._session_cookie = session_cookie
        self._db_path = db_path
        self._clock = clock
        self._lock = threading.Lock()
        self._live: dict[CookieKey, str] = {}
        # Removals still inside the grace period: key -> when it was removed.
        self._removed_at: dict[CookieKey, float] = {}
        # Removals that stood. The database row outlives the cookie until
        # Chromium flushes, so these keys are ignored when reading it.
        self._gone: set[CookieKey] = set()
        # Set by an explicit logout. deleteAllCookies() is asynchronous and the
        # database lags further behind; until a new session cookie arrives
        # nothing from either source may be reported.
        self._logged_out = False

    def on_added(self, domain: str, name: str, value: str) -> None:
        """Record a cookie the profile just stored."""
        if not self._applies(domain):
            return
        key = (domain.lower(), name)
        with self._lock:
            self._live[key] = value
            self._removed_at.pop(key, None)
            self._gone.discard(key)
            if name == self._session_cookie and value:
                self._logged_out = False

    def on_removed(self, domain: str, name: str) -> None:
        """Note that the profile dropped a cookie (expiry, logout or rotation)."""
        if not self._applies(domain):
            return
        with self._lock:
            self._removed_at[(domain.lower(), name)] = self._clock()

    def clear(self) -> None:
        """Forget everything: the user logged out."""
        with self._lock:
            self._live.clear()
            self._removed_at.clear()
            self._logged_out = True

    def cookies(self) -> dict[CookieKey, str]:
        """Current cookies of the site, keyed by (domain, name)."""
        stored = self._read_database()
        with self._lock:
            if self._logged_out:
                return {}
            now = self._clock()
            for key, removed_at in list(self._removed_at.items()):
                if now - removed_at >= self.REMOVAL_GRACE_SECONDS:
                    del self._removed_at[key]
                    self._live.pop(key, None)
                    self._gone.add(key)
            merged = {key: value for key, value in stored.items() if key not in self._gone}
            merged.update(self._live)
            return merged

    def cookie_string(self) -> str:
        """The cookies as a ``Cookie`` header value, or "" when there are none."""
        return "; ".join(f"{name}={value}" for (_domain, name), value in self.cookies().items())

    def has_session(self) -> bool:
        """True when the session cookie is present with a value."""
        return any(
            name == self._session_cookie and bool(value)
            for (_domain, name), value in self.cookies().items()
        )

    def _read_database(self) -> dict[CookieKey, str]:
        """Read the site's unexpired cookies from the profile's database."""
        db_path = self._db_path()
        if not db_path.exists():
            return {}
        now_chromium = int(time.time() * 1_000_000) + _CHROMIUM_EPOCH_OFFSET_US
        cookies: dict[CookieKey, str] = {}
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT host_key, name, value FROM cookies "
                    "WHERE expires_utc = 0 OR expires_utc > ?",
                    (now_chromium,),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            logger.warning("Failed to read cookies from %s", db_path.parent.name, exc_info=True)
            return {}
        for host_key, name, value in rows:
            if isinstance(host_key, str) and self._applies(host_key):
                cookies[(host_key.lower(), str(name))] = str(value)
        return cookies


def connect_cookie_tracker(profile: QWebEngineProfile, tracker: CookieTracker) -> None:
    """Feed ``tracker`` from the profile's cookie store."""

    def added(cookie: Any) -> None:
        tracker.on_added(
            cookie.domain(),
            bytes(cookie.name().data()).decode(errors="replace"),
            bytes(cookie.value().data()).decode(errors="replace"),
        )

    def removed(cookie: Any) -> None:
        tracker.on_removed(cookie.domain(), bytes(cookie.name().data()).decode(errors="replace"))

    store = profile.cookieStore()
    store.cookieAdded.connect(added)
    store.cookieRemoved.connect(removed)
    store.loadAllCookies()


def _youtube_cookie_db() -> Path:
    return Path(get_data_dir() / "webengine" / "Cookies")


def _is_youtube_request_cookie(domain: str) -> bool:
    return cookie_applies(domain, _YOUTUBE_REQUEST_HOST)


# Only cookies a browser would send to www.youtube.com. The profile also holds
# the Google account's own cookies (accounts.google.com); those are not
# YouTube's to receive and must never be put on a YouTube request.
_tracker = CookieTracker(_is_youtube_request_cookie, "SID", _youtube_cookie_db)
_tracker_connected: bool = False


def _get_shared_profile() -> QWebEngineProfile | None:
    """Get or create the shared persistent QWebEngineProfile for YouTube chat.

    Returns None if QWebEngine is not available (e.g. Flatpak missing libs).
    """
    global _shared_profile, _tracker_connected
    if not _ensure_webengine():
        return None

    from PySide6.QtWebEngineCore import QWebEngineProfile

    if _shared_profile is None:
        storage_path = str(get_data_dir() / "webengine")
        _shared_profile = QWebEngineProfile("youtube_chat")
        _shared_profile.setCachePath(storage_path)
        _shared_profile.setPersistentStoragePath(storage_path)

    if not _tracker_connected:
        _tracker_connected = True
        connect_cookie_tracker(_shared_profile, _tracker)

    return _shared_profile


def get_youtube_cookie_string() -> str:
    """Extract YouTube cookies from the shared profile as 'name=value; ...' string.

    Empty once the user has logged out.
    """
    return _tracker.cookie_string()


def has_youtube_login() -> bool:
    """Check if the YouTube profile has auth cookies (SID present)."""
    return _tracker.has_session()


def clear_youtube_cookies() -> None:
    """Clear all cookies from the shared YouTube profile."""
    profile = _get_shared_profile()
    if profile is not None:
        profile.cookieStore().deleteAllCookies()
    _tracker.clear()


# ---------------------------------------------------------------------------
# Web page: where an embedded view may navigate
# ---------------------------------------------------------------------------

NAV_ALLOW = "allow"
NAV_EXTERNAL = "external"
NAV_BLOCK = "block"

# Non-web schemes the views load themselves: about:blank on cleanup, data: for
# setHtml(), and Chromium's own error page.
_INTERNAL_SCHEMES = frozenset({"about", "data", "chrome-error"})


def navigation_verdict(
    scheme: str, host: str, is_main_frame: bool, allowed_hosts: Iterable[str] | None
) -> str:
    """Decide what an embedded view does with a navigation request.

    ``allowed_hosts`` is None for the sign-in windows, which must be free to
    follow a login flow wherever it goes. A chat view keeps its main frame on
    the hosts it needs: anything else on the web belongs in the user's browser,
    not inside a view that carries their logged-in session, and anything that
    is not the web at all (``file:``, custom schemes) is dropped.
    """
    if not is_main_frame or allowed_hosts is None:
        return NAV_ALLOW
    scheme = scheme.lower()
    if scheme in ("http", "https"):
        return NAV_ALLOW if host_matches(host, allowed_hosts) else NAV_EXTERNAL
    if scheme in _INTERNAL_SCHEMES:
        return NAV_ALLOW
    return NAV_BLOCK


_web_page_class: type[Any] | None = None


def _get_web_page_class() -> type[Any]:
    """Build the QWebEnginePage subclass on first use (QWebEngine imports are deferred)."""
    global _web_page_class
    if _web_page_class is not None:
        return _web_page_class

    from PySide6.QtWebEngineCore import QWebEngineNewWindowRequest, QWebEnginePage

    class _WebChatPage(QWebEnginePage):
        def __init__(
            self,
            profile: QWebEngineProfile,
            parent: QObject | None,
            allowed_hosts: tuple[str, ...] | None,
            label: str,
        ) -> None:
            super().__init__(profile, parent)
            self._allowed_hosts = allowed_hosts
            self._label = label
            self._rejected_navigation = False
            # One hand-off to the system browser per page load. Chromium
            # reports script navigations as link clicks, so the two cannot be
            # told apart, and a page must not be able to open tab after tab.
            self._external_opens_left = 1
            self.newWindowRequested.connect(self._on_new_window_requested)

        def acceptNavigationRequest(  # noqa: N802
            self,
            url: QUrl | str,
            type: QWebEnginePage.NavigationType,  # noqa: A002
            isMainFrame: bool,  # noqa: N803
        ) -> bool:
            url = QUrl(url)
            verdict = navigation_verdict(url.scheme(), url.host(), isMainFrame, self._allowed_hosts)
            if verdict == NAV_ALLOW:
                if isMainFrame:
                    self._rejected_navigation = False
                    self._external_opens_left = 1
                return True

            self._rejected_navigation = True
            if verdict == NAV_EXTERNAL and self._external_opens_left > 0:
                self._external_opens_left -= 1
                logger.info("%s: opening %s in the system browser", self._label, url.host())
                open_url(url.toString())
            else:
                logger.warning(
                    "%s: blocked navigation to %s://%s",
                    self._label,
                    url.scheme(),
                    url.host(),
                )
            return False

        def take_rejected_navigation(self) -> bool:
            """True once after a main-frame navigation was refused.

            Qt reports a refused navigation as ``loadFinished(False)`` although
            the page on screen is untouched; the views use this to tell that
            apart from a load that really failed.
            """
            rejected = self._rejected_navigation
            self._rejected_navigation = False
            return rejected

        def _on_new_window_requested(self, request: QWebEngineNewWindowRequest) -> None:
            # Every link in YouTube and Chaturbate chat asks for a new window.
            # There are no in-app tabs, so it goes to the system browser, but
            # only for a real click: pages also open windows on their own
            # (pop-unders, ads), and those must not reach the user's browser.
            url = request.requestedUrl()
            if not request.isUserInitiated():
                logger.info("%s: ignored a pop-up to %s", self._label, url.host())
                return
            open_url(url.toString())

    _web_page_class = _WebChatPage
    return _WebChatPage


def create_web_page(
    profile: QWebEngineProfile,
    parent: QObject | None,
    *,
    allowed_hosts: tuple[str, ...] | None,
    label: str,
) -> QWebEnginePage:
    """Create the page for an embedded view.

    Links that ask for a new window open in the system browser. With
    ``allowed_hosts`` set, the main frame is also confined to those hosts (see
    `navigation_verdict`); pass None for a sign-in window.
    """
    page: QWebEnginePage = _get_web_page_class()(profile, parent, allowed_hosts, label)
    return page


# Shown in place of the chat when there is nothing to embed. Each says why
# and, where there is something to do about it, what.
MSG_NO_WEBENGINE = (
    "{platform} chat needs the Qt WebEngine component, which is missing from this install."
)
MSG_NOT_LIVE = (
    "No live stream was found for this channel, so there is no chat to show. "
    "Open the chat again once the channel is live."
)


def make_placeholder(text: str) -> QLabel:
    """A centred, wrapping line of text to show where the chat would be."""
    placeholder = QLabel(text)
    placeholder.setTextFormat(Qt.TextFormat.PlainText)
    placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
    placeholder.setWordWrap(True)
    placeholder.setContentsMargins(16, 16, 16, 16)
    return placeholder


class YouTubeWebChatWidget(QWidget):
    """YouTube chat widget using an embedded web view.

    Loads YouTube's native popout chat URL in a QWebEngineView.
    YouTube handles reading, sending, rendering, and auth.
    Includes title and socials banners matching the native ChatWidget.
    """

    popout_requested = Signal(str)  # channel_key
    settings_clicked = Signal()

    def __init__(
        self,
        channel_key: str,
        livestream: Livestream,
        settings: BuiltinChatSettings,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.channel_key = channel_key
        self.livestream = livestream
        self.settings = settings
        self._is_dm = False
        self._dark_mode = is_dark_mode()
        self._socials: dict[str, str] = {}
        self._title_dismissed = False
        self._socials_dismissed = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Stream title banner
        self._title_banner = DismissibleBanner(clickable_links=True)
        self._title_banner.dismissed.connect(self._on_title_dismissed)
        layout.addWidget(self._title_banner)

        # Socials banner
        self._socials_banner = DismissibleBanner(clickable_links=True)
        self._socials_banner.dismissed.connect(self._on_socials_dismissed)
        self._socials_banner.hide()
        layout.addWidget(self._socials_banner)

        profile = _get_shared_profile()
        if not livestream.video_id or not profile:
            # No active livestream or QWebEngine unavailable — show placeholder
            self._web_view = None
            self._chat_page = None
            if not profile:
                msg = MSG_NO_WEBENGINE.format(platform=livestream.channel.platform.label)
            else:
                msg = MSG_NOT_LIVE
            layout.addWidget(make_placeholder(msg), 1)
        else:
            from PySide6.QtWebEngineWidgets import QWebEngineView

            # Create web view with shared persistent profile. The page keeps
            # the main frame on YouTube/Google and sends chat links (which all
            # ask for a new window) to the system browser.
            # Held on self so the Python side of the page (its navigation
            # policy) lives exactly as long as the widget.
            self._chat_page = create_web_page(
                profile, self, allowed_hosts=_YOUTUBE_CHAT_HOSTS, label="YouTube chat"
            )
            self._web_view = QWebEngineView(self)
            self._web_view.setPage(self._chat_page)
            self._web_view.setUrl(self._build_url())
            self._web_view.loadFinished.connect(self._on_load_finished)
            layout.addWidget(self._web_view, 1)

        # Title refresh timer (viewer count / uptime updates)
        self._title_refresh_timer = QTimer(self)
        self._title_refresh_timer.setInterval(30_000)
        self._title_refresh_timer.timeout.connect(self._update_stream_title)

        # Apply banner styling and initial title
        self._update_banner_style()
        self._update_stream_title()
        self._update_socials_banner()
        if not self.settings.show_stream_title:
            self._title_banner.hide()
        if self.livestream and self.livestream.live:
            self._title_refresh_timer.start()

    def _build_url(self) -> QUrl:
        """Build the YouTube live chat popout URL."""
        url = f"https://www.youtube.com/live_chat?is_popout=1&v={self.livestream.video_id}"
        if self._dark_mode:
            url += "&dark_theme=1"
        return QUrl(url)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        """Intercept Ctrl+scroll on the Chromium render widget to handle zoom."""
        from PySide6.QtGui import QWheelEvent

        if not isinstance(event, QWheelEvent):
            return super().eventFilter(obj, event)
        is_ctrl_scroll = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if is_ctrl_scroll:
            page = self._web_view.page() if self._web_view else None
            if page:
                delta = event.angleDelta().y()
                factor = page.zoomFactor()
                if delta > 0:
                    factor = min(3.0, factor + 0.1)
                elif delta < 0:
                    factor = max(0.25, factor - 0.1)
                page.setZoomFactor(factor)
            return True  # Consume the event
        return super().eventFilter(obj, event)

    def _on_load_finished(self, ok: bool) -> None:
        """Handle page load completion."""
        if not ok:
            # A link the page refused to follow also ends in loadFinished(False),
            # with the chat still on screen: that is not a failed load.
            page: Any = self._chat_page
            if page is not None and page.take_rejected_navigation():
                return
            logger.warning(f"YouTube chat failed to load for {self.channel_key}")
            return
        # Install event filter on the Chromium render widget (exists only after first load)
        if self._web_view:
            render_widget = self._web_view.focusProxy()
            if render_widget:
                render_widget.installEventFilter(self)

    # --- Banner methods ---

    def _update_banner_style(self) -> None:
        """Apply banner colors from theme."""
        theme = get_theme()
        self._title_banner.applyBannerStyle(theme.chat_banner_bg, theme.chat_banner_text)
        self._socials_banner.applyBannerStyle(theme.chat_banner_bg, theme.chat_banner_text)

    def _update_stream_title(self) -> None:
        """Update the stream title banner from the livestream data."""
        title = ""
        if self.livestream and self.livestream.title:
            title = self.livestream.title

        if title and self.settings.show_stream_title and not self._title_dismissed:
            # Escape HTML and highlight !commands
            escaped = html.escape(title)
            html_title = _COMMAND_RE.sub(r"<b>\1</b>", escaped)

            # Append viewer count, uptime, and category
            meta_parts: list[str] = []
            category_html = ""
            if self.livestream and self.livestream.live:
                if self.livestream.viewers:
                    meta_parts.append(f"\U0001f464 {self.livestream.viewers_str}")
                uptime = self.livestream.uptime_str
                if uptime:
                    meta_parts.append(f"\U0001f550 {uptime}")
                if self.livestream.game:
                    cat_url = self.livestream.category_url
                    game_escaped = html.escape(self.livestream.game)
                    if cat_url:
                        category_html = (
                            f" &nbsp;\u00b7&nbsp; \U0001f3ae "
                            f'<a href="{cat_url}" style="font-size: 10px; '
                            f'color: #6db3f2; text-decoration: none;">'
                            f"{game_escaped}</a>"
                        )
                    else:
                        meta_parts.append(f"\U0001f3ae {game_escaped}")
            if meta_parts or category_html:
                meta_html = " &nbsp;\u00b7&nbsp; ".join(meta_parts)
                html_title += (
                    f'<br><span style="font-size: 10px; opacity: 0.7;">'
                    f"{meta_html}</span>{category_html}"
                )

            self._title_banner.setText(html_title)
            self._title_banner.setToolTip(plain_tooltip(title))
            self._title_banner.show()
        else:
            self._title_banner.hide()

    def _on_title_dismissed(self) -> None:
        """Handle title banner dismissal."""
        self._title_dismissed = True
        self._title_refresh_timer.stop()

    def _on_socials_dismissed(self) -> None:
        """Handle socials banner dismissal."""
        self._socials_dismissed = True

    # --- Public interface (called by ChatWindow) ---

    def apply_theme(self) -> None:
        """Reload if dark mode state changed."""
        self._update_banner_style()
        new_dark = is_dark_mode()
        if new_dark != self._dark_mode and self._web_view:
            self._dark_mode = new_dark
            self._web_view.setUrl(self._build_url())

    def update_banner_settings(self) -> None:
        """Update banner visibility after settings change."""
        self._update_banner_style()

        if self.settings.show_stream_title:
            self._title_dismissed = False
            self._update_stream_title()
        else:
            self._title_banner.hide()

        if self.settings.show_socials_banner:
            self._socials_dismissed = False
            self._update_socials_banner()
        else:
            self._socials_banner.hide()

    def update_livestream(self, livestream: Livestream) -> None:
        """Update stored livestream and refresh the title banner."""
        self.livestream = livestream
        self._update_stream_title()
        if livestream and livestream.live:
            self._title_refresh_timer.start()
        else:
            self._title_refresh_timer.stop()

    def set_socials(self, socials: dict[str, str]) -> None:
        """Set channel socials and update the banner."""
        self._socials = socials
        self._update_socials_banner()

    def _update_socials_banner(self) -> None:
        """Update the socials banner with social links and channel globe link."""
        if not self.settings.show_socials_banner or self._socials_dismissed:
            self._socials_banner.hide()
            return

        social_icons = {
            "discord": "\U0001f4ac",
            "instagram": "\U0001f4f7",
            "twitter": "\U0001f426",
            "x": "\U0001f426",
            "tiktok": "\U0001f3b5",
            "youtube": "\U0001f3ac",
            "facebook": "\U0001f465",
            "patreon": "\U0001f49b",
            "merch": "\U0001f455",
        }

        links = []
        for platform, url in self._socials.items():
            icon = social_icons.get(platform.lower(), "\U0001f517")
            label = platform.capitalize()
            # Both come from the channel's profile: only http(s) becomes a link.
            links.append(f"{icon} {safe_link(url, label)}")

        # Globe icon linking to channel page (always present)
        channel_url = self.livestream.channel_url if self.livestream else ""
        if channel_url:
            links.append(f"\U0001f310 {safe_link(channel_url, 'Channel')}")

        if links:
            self._socials_banner.setText("  ".join(links))
            self._socials_banner.show()
        else:
            self._socials_banner.hide()

    def cleanup(self) -> None:
        """Stop the page by navigating to about:blank."""
        self._title_refresh_timer.stop()
        if self._web_view:
            self._web_view.setUrl(QUrl("about:blank"))

    # --- No-op methods (called by ChatWindow signal handlers on all widgets) ---

    def add_messages(self, messages: list[object]) -> None:  # noqa: ARG002
        pass

    def apply_moderation(self, event: object) -> None:  # noqa: ARG002
        pass

    def update_room_state(self, state: object) -> None:  # noqa: ARG002
        pass

    def set_connected(self) -> None:
        pass

    def set_disconnected(self) -> None:
        pass

    def set_reconnecting(self, delay: float = 0) -> None:  # noqa: ARG002
        pass

    def set_reconnect_failed(self) -> None:
        pass

    def set_authenticated(self, authenticated: bool = False) -> None:  # noqa: ARG002
        pass

    def show_error(self, message: str) -> None:  # noqa: ARG002
        pass

    def set_image_store(self, cache: object) -> None:  # noqa: ARG002
        pass

    def set_gif_timer(self, timer: object) -> None:  # noqa: ARG002
        pass

    def set_emote_map(self, *args: object) -> None:  # noqa: ARG002
        pass

    def load_disk_history(self, writer: object) -> None:  # noqa: ARG002
        pass

    def show_raid_banner(self, message: object) -> None:  # noqa: ARG002
        pass

    def get_all_messages(self) -> list[object]:
        return []

    def repaint_messages(self) -> None:
        pass

    def invalidate_message_layout(self) -> None:
        pass

    def update_hype_train(self, event: object) -> None:  # noqa: ARG002
        pass

    def set_animation_enabled(self, enabled: bool) -> None:  # noqa: ARG002
        pass

    def set_spellcheck_enabled(self, enabled: bool) -> None:  # noqa: ARG002
        pass

    def set_autocorrect_enabled(self, enabled: bool) -> None:  # noqa: ARG002
        pass

    def has_animated_emotes(self) -> bool:
        return False
