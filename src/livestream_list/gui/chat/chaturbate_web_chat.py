"""Chaturbate chat widget using embedded QWebEngineView."""

from __future__ import annotations

import html
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from ...core.models import Livestream
from ...core.settings import get_data_dir
from ..safe_text import plain_tooltip, safe_link
from ..theme import get_theme, is_dark_mode
from .chat_widget import DismissibleBanner
from .youtube_web_chat import (
    CookieTracker,
    connect_cookie_tracker,
    create_web_page,
    host_matches,
    route_banner_links,
)

if TYPE_CHECKING:
    from PySide6.QtWebEngineCore import (
        QWebEngineProfile,
        QWebEngineUrlRequestInfo,
        QWebEngineUrlRequestInterceptor,
    )

    from ...core.settings import BuiltinChatSettings

logger = logging.getLogger(__name__)

# Pattern for !commands in stream titles
_COMMAND_RE = re.compile(r"(![a-zA-Z]\w*)")

# QWebEngine imports are deferred to avoid crashing Flatpak builds
_chaturbate_webengine_available: bool | None = None

# Shared persistent profile (singleton) — separate from YouTube's
_chaturbate_profile: QWebEngineProfile | None = None

# The site's hosts, matched exactly or by dot-suffix (never by substring).
_CHATURBATE_HOSTS = ("chaturbate.com",)


def _is_chaturbate_cookie(domain: str) -> bool:
    return host_matches(domain, _CHATURBATE_HOSTS)


def _chaturbate_cookie_db() -> Path:
    return Path(get_data_dir() / "webengine_chaturbate" / "Cookies")


# Cookie rotation (cookieRemoved, then cookieAdded) must not lose the session;
# CookieTracker's removal grace period is what guarantees that.
_tracker = CookieTracker(_is_chaturbate_cookie, "sessionid", _chaturbate_cookie_db)
_tracker_connected: bool = False


def _ensure_webengine() -> bool:
    """Lazily import QWebEngine modules. Returns True if available."""
    global _chaturbate_webengine_available
    if _chaturbate_webengine_available is not None:
        return _chaturbate_webengine_available
    try:
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile  # noqa: F401
        from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401

        _chaturbate_webengine_available = True
    except ImportError:
        logger.warning("QWebEngine not available — Chaturbate embedded chat disabled")
        _chaturbate_webengine_available = False
    return _chaturbate_webengine_available


def _get_shared_profile() -> QWebEngineProfile | None:
    """Get or create the shared persistent QWebEngineProfile for Chaturbate.

    Returns None if QWebEngine is not available.
    """
    global _chaturbate_profile, _tracker_connected
    if not _ensure_webengine():
        return None

    from PySide6.QtWebEngineCore import QWebEngineProfile

    if _chaturbate_profile is None:
        storage_path = str(get_data_dir() / "webengine_chaturbate")
        _chaturbate_profile = QWebEngineProfile("chaturbate_chat")
        _chaturbate_profile.setCachePath(storage_path)
        _chaturbate_profile.setPersistentStoragePath(storage_path)

    if not _tracker_connected:
        _tracker_connected = True
        connect_cookie_tracker(_chaturbate_profile, _tracker)

    return _chaturbate_profile


def get_chaturbate_cookie_string() -> str:
    """Extract Chaturbate cookies as 'name=value; ...' string.

    Empty once the user has logged out.
    """
    return _tracker.cookie_string()


def has_chaturbate_login() -> bool:
    """Check if the Chaturbate profile has auth cookies (sessionid present)."""
    return _tracker.has_session()


def clear_chaturbate_cookies() -> None:
    """Clear all cookies from the shared Chaturbate profile."""
    profile = _get_shared_profile()
    if profile is not None:
        profile.cookieStore().deleteAllCookies()
    _tracker.clear()


# ---------------------------------------------------------------------------
# The hidden video player
# ---------------------------------------------------------------------------

# HLS playlists and segments. The room page is loaded for its chat panel only;
# without this its player, hidden by CSS but still running, streams the video a
# second time next to the real player.
_STREAM_MEDIA_SUFFIXES = (".m3u8", ".ts", ".m4s")


def is_stream_media_request(is_media_resource: bool, path: str) -> bool:
    """True for a request that only the room page's video player needs.

    ``is_media_resource`` is Chromium's own classification (the source of a
    ``<video>`` or ``<audio>`` element). HLS players fetch through script
    instead, so playlists and segments are recognised by their extension.
    """
    return is_media_resource or path.lower().endswith(_STREAM_MEDIA_SUFFIXES)


_media_blocker_class: type[Any] | None = None


def _create_media_blocker(parent: QObject) -> QWebEngineUrlRequestInterceptor:
    """Create the request interceptor that keeps a chat page from downloading video."""
    global _media_blocker_class
    if _media_blocker_class is None:
        from PySide6.QtWebEngineCore import QWebEngineUrlRequestInfo as RequestInfo
        from PySide6.QtWebEngineCore import QWebEngineUrlRequestInterceptor

        class _MediaBlocker(QWebEngineUrlRequestInterceptor):
            def interceptRequest(self, info: QWebEngineUrlRequestInfo) -> None:  # noqa: N802
                is_media = info.resourceType() == RequestInfo.ResourceType.ResourceTypeMedia
                if is_stream_media_request(is_media, info.requestUrl().path()):
                    info.block(True)

        _media_blocker_class = _MediaBlocker
    blocker: QWebEngineUrlRequestInterceptor = _media_blocker_class(parent)
    return blocker


# Dismiss Chaturbate's age verification overlay
_DISMISS_AGE_GATE_JS = """
(function() {
    var btn = document.getElementById('close_entrance_terms');
    if (btn) { btn.click(); return 'clicked'; }
    var overlay = document.getElementById('entrance_terms_overlay');
    if (overlay && overlay.style.display !== 'none') {
        overlay.style.display = 'none';
        overlay.style.visibility = 'hidden';
        return 'force_hidden';
    }
    return 'no_gate';
})();
"""

# Find and isolate the chat panel, hiding everything else on the page.
# The chat container (#ChatTabContainer or #DraggableChatTabContainer)
# includes CHAT, PM, USERS, and SETTINGS tabs natively.
_ISOLATE_CHAT_JS = """
(function() {
    try {
    var oldStyle = document.getElementById('llqt-chat-iso');
    if (oldStyle) oldStyle.remove();

    // Priority: sidebar chat (always-visible, not the video-hover overlay).
    // These may be hidden in theater/split mode — we force them visible.
    var prioritySelectors = ['#ChatTabContainer', '#defchat'];
    var fallbackSelectors = ['.chat-holder', '#chat-box', '.chat-container'];

    var chatEl = null;
    var matchedSelector = '';

    // Try priority selectors first — use even if hidden (zero height)
    for (var i = 0; i < prioritySelectors.length; i++) {
        chatEl = document.querySelector(prioritySelectors[i]);
        if (chatEl) {
            matchedSelector = prioritySelectors[i];
            break;
        }
        chatEl = null;
    }

    // Fallback selectors (require minimum height)
    if (!chatEl) {
        for (var i = 0; i < fallbackSelectors.length; i++) {
            chatEl = document.querySelector(fallbackSelectors[i]);
            if (chatEl && chatEl.offsetHeight > 50) {
                matchedSelector = fallbackSelectors[i];
                break;
            }
            chatEl = null;
        }
    }

    if (!chatEl) {
        var info = [];
        document.querySelectorAll('*').forEach(function(el) {
            var cls = (el.className || '').toString().toLowerCase();
            var elId = (el.id || '').toLowerCase();
            if ((cls.indexOf('chat') >= 0 || elId.indexOf('chat') >= 0)
                && el.offsetHeight > 10) {
                info.push(el.tagName + (el.id ? '#'+el.id : '')
                    + ' [' + el.offsetWidth + 'x' + el.offsetHeight + ']');
            }
        });
        return JSON.stringify({status:'not_found', candidates:info.slice(0,20)});
    }

    var ancestor = chatEl.parentElement;
    while (ancestor && ancestor !== document.documentElement) {
        ancestor.setAttribute('data-llqt-path', '');
        ancestor = ancestor.parentElement;
    }
    chatEl.setAttribute('data-llqt-chat', '');

    var style = document.createElement('style');
    style.id = 'llqt-chat-iso';
    var css = 'html,body{margin:0!important;padding:0!important;'
        + 'overflow:hidden!important;background:#1a1a2e!important}'
        + 'body>*:not([data-llqt-path]):not([data-llqt-chat])'
        + ':not([data-llqt-popup]){display:none!important}'
        + '[data-llqt-path]>*:not([data-llqt-path])'
        + ':not([data-llqt-chat]):not([data-llqt-popup])'
        + '{display:none!important}'
        + '[data-llqt-path]{display:block!important;'
        + 'position:static!important;margin:0!important;'
        + 'padding:0!important;width:100%!important;'
        + 'height:100%!important;max-width:none!important;'
        + 'max-height:none!important;'
        + 'overflow:visible!important;'
        + 'float:none!important;flex:1 1 100%!important}'
        + '[data-llqt-chat]{display:flex!important;'
        + 'flex-direction:column!important;'
        + 'position:fixed!important;top:0!important;'
        + 'left:0!important;width:100vw!important;'
        + 'height:100vh!important;max-width:none!important;'
        + 'max-height:none!important;'
        + 'z-index:999999!important}';
    style.textContent = css;
    document.head.appendChild(style);

    // Watch for dynamically added popups/overlays (settings panels, modals)
    // that Chaturbate renders at body level outside the chat container.
    new MutationObserver(function(mutations) {
        mutations.forEach(function(m) {
            m.addedNodes.forEach(function(n) {
                if (n.nodeType === 1 && n.id !== 'llqt-chat-iso'
                    && n.id !== 'llqt-cover') {
                    n.setAttribute('data-llqt-popup', '');
                }
            });
        });
    }).observe(document.body, {childList: true});

    // Dynamically fix the chat content area to fill remaining space.
    var kids = chatEl.children;
    var childInfo = [];
    for (var c = 0; c < kids.length; c++) {
        var kid = kids[c];
        childInfo.push({
            tag: kid.tagName, id: kid.id || '',
            cls: (kid.className||'').toString().substring(0,60),
            w: kid.offsetWidth, h: kid.offsetHeight
        });
        if (kid.id !== 'tab-row' && kid.offsetHeight > 50) {
            kid.style.setProperty('flex', '1 1 0');
            kid.style.setProperty('overflow-y', 'auto');
            kid.style.setProperty('min-height', '0');
        } else {
            kid.style.setProperty('flex', '0 0 auto');
        }
    }

    // Force browser to recalculate layout
    void chatEl.offsetHeight;
    setTimeout(function() { window.dispatchEvent(new Event('resize')); }, 50);
    setTimeout(function() { window.dispatchEvent(new Event('resize')); }, 500);

    // Tab-switching helper: Chaturbate's JS shows the target panel but may
    // not hide the other .window children, causing them to stack/overlap.
    // We add listeners that ensure only one child is visible at a time.
    var win = chatEl.querySelector('.window');
    if (win) {
        var tabIds = ['chat-tab-default', 'pm-tab-default',
                      'users-tab-default', 'settings-tab-default'];
        tabIds.forEach(function(tabId, tabIndex) {
            var tab = document.getElementById(tabId);
            if (!tab) return;
            tab.addEventListener('click', function() {
                setTimeout(function() {
                    for (var j = 0; j < win.children.length; j++) {
                        var child = win.children[j];
                        var show = false;
                        if (tabId === 'chat-tab-default') show = (j === 0);
                        else if (tabId === 'pm-tab-default') show = (j === 1);
                        else if (tabId === 'users-tab-default')
                            show = (child.id === 'UserListTab');
                        else if (tabId === 'settings-tab-default')
                            show = (child.id === 'SettingsTab'
                                || (child.className||'').toString().indexOf('settings') >= 0
                                || j === win.children.length - 1);
                        child.style.display = show ? 'block' : 'none';
                    }
                }, 150);
            });
        });
    }

    // Remove the loading cover div now that isolation is complete
    var cover = document.getElementById('llqt-cover');
    if (cover) cover.remove();

    // Chaturbate's JS intercepts keyboard events globally (keydown/keypress
    // listeners on document/window) which prevents typing in the contenteditable.
    // We add capture-phase listeners on both document AND window that stop
    // propagation when the chat input has focus, plus beforeinput to prevent
    // Chaturbate from blocking text insertion.
    var chatInputSelector = '.ChatTabContents [contenteditable="true"]';
    function isChatInputFocused() {
        var activeEl = document.activeElement;
        var chatInput = chatEl.querySelector(chatInputSelector);
        return chatInput && (activeEl === chatInput || chatInput.contains(activeEl));
    }
    var evtTypes = ['keydown', 'keypress', 'keyup', 'beforeinput', 'textInput'];
    [document, window].forEach(function(target) {
        evtTypes.forEach(function(evtType) {
            target.addEventListener(evtType, function(e) {
                if (isChatInputFocused()) {
                    // Let Enter through — Chaturbate's JS needs it to send messages
                    if (e.key === 'Enter') return;
                    e.stopImmediatePropagation();
                }
            }, true);  // capture phase
        });
    });

    return JSON.stringify({status:'isolated', selector:matchedSelector,
        id:chatEl.id||'', cls:(chatEl.className||'').toString().substring(0,80),
        children:childInfo});
    } catch(e) {
        return JSON.stringify({status:'error', message:e.toString()});
    }
})();
"""


class ChaturbateWebChatWidget(QWidget):
    """Chaturbate chat widget using an embedded web view.

    Loads the Chaturbate room page in a QWebEngineView and injects CSS/JS
    to isolate just the chat panel, hiding the video player and other content.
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
        self._isolation_attempts = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Stream title banner
        self._title_banner = DismissibleBanner(clickable_links=True)
        self._title_banner.dismissed.connect(self._on_title_dismissed)
        route_banner_links(self._title_banner)
        layout.addWidget(self._title_banner)

        # Socials banner
        self._socials_banner = DismissibleBanner(clickable_links=True)
        self._socials_banner.dismissed.connect(self._on_socials_dismissed)
        route_banner_links(self._socials_banner)
        self._socials_banner.hide()
        layout.addWidget(self._socials_banner)

        profile = _get_shared_profile()
        if not profile:
            self._web_view = None
            self._chat_page = None
            self._loading_overlay = None
            placeholder = QLabel("Chaturbate embedded chat unavailable")
            placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(placeholder, 1)
        else:
            from PySide6.QtGui import QColor
            from PySide6.QtWebEngineCore import QWebEngineScript
            from PySide6.QtWebEngineWidgets import QWebEngineView

            # The page keeps the main frame on chaturbate.com and sends chat
            # links (which all ask for a new window) to the system browser.
            # Held on self so the Python side of the page (its navigation
            # policy) lives exactly as long as the widget.
            page = self._chat_page = create_web_page(
                profile, self, allowed_hosts=_CHATURBATE_HOSTS, label="Chaturbate chat"
            )
            page.setBackgroundColor(QColor("#1a1a2e"))
            # Only the chat panel of the room page is shown. Its video player
            # is hidden by CSS, not stopped: keep it silent and keep it from
            # fetching the stream.
            page.setAudioMuted(True)
            # Held on self: Qt does not keep the Python object alive, and a
            # collected interceptor silently stops intercepting.
            self._media_blocker = _create_media_blocker(page)
            page.setUrlRequestInterceptor(self._media_blocker)

            # Inject early-hide script as secondary fallback: hides page content
            # at DocumentCreation in case the overlay removal is slow.
            hide_script = QWebEngineScript()
            hide_script.setName("chaturbate-pre-isolate")
            hide_script.setWorldId(0)
            hide_script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
            hide_script.setSourceCode(
                "var h=location.hostname;"
                "if(h==='chaturbate.com'||h.endsWith('.chaturbate.com')){"
                "var c=document.createElement('div');c.id='llqt-cover';"
                "c.style.cssText='position:fixed;top:0;left:0;width:100vw;height:100vh;"
                "background:#1a1a2e;z-index:2147483647;display:flex;align-items:center;"
                "justify-content:center;color:#888;font-size:13px;font-family:sans-serif';"
                "c.textContent='Loading chat...';"
                "document.documentElement.appendChild(c);"
                "}"
            )
            page.scripts().insert(hide_script)

            self._web_view = QWebEngineView(self)
            self._web_view.setPage(page)
            self._web_view.loadFinished.connect(self._on_load_finished)
            layout.addWidget(self._web_view, 1)

            # Native Qt overlay on top of the web view — prevents the full-page
            # flash while keeping the web view visible (Chromium needs visibility
            # to render the DOM properly for isolation JS).
            theme = get_theme()
            self._loading_overlay = QLabel("Loading chat...", self)
            self._loading_overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._loading_overlay.setAutoFillBackground(True)
            self._loading_overlay.setStyleSheet(
                f"background:{theme.chat_bg};color:{theme.text_muted};"
                "font-size:13px;font-family:sans-serif;"
            )
            self._loading_overlay.raise_()

            # Safety timeout: force-remove overlay after 30s
            self._isolation_timeout = QTimer(self)
            self._isolation_timeout.setSingleShot(True)
            self._isolation_timeout.setInterval(30_000)
            self._isolation_timeout.timeout.connect(self._on_isolation_timeout)

            # Navigate to real URL after layout is established
            QTimer.singleShot(200, self._navigate_to_chat)

        # Title refresh timer
        self._title_refresh_timer = QTimer(self)
        self._title_refresh_timer.setInterval(30_000)
        self._title_refresh_timer.timeout.connect(self._update_stream_title)

        self._update_banner_style()
        self._update_stream_title()
        self._update_socials_banner()
        if not self.settings.show_stream_title:
            self._title_banner.hide()
        if self.livestream and self.livestream.live:
            self._title_refresh_timer.start()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        """Reposition the loading overlay to cover the web view area."""
        super().resizeEvent(event)
        if self._loading_overlay and self._web_view:
            self._loading_overlay.setGeometry(self._web_view.geometry())

    def _remove_loading_overlay(self) -> None:
        """Remove the loading overlay and stop the safety timeout."""
        if self._loading_overlay:
            self._loading_overlay.deleteLater()
            self._loading_overlay = None
        if hasattr(self, "_isolation_timeout"):
            self._isolation_timeout.stop()

    def _build_url(self) -> QUrl:
        """Build the Chaturbate room URL."""
        return QUrl(f"https://chaturbate.com/{self.livestream.channel.channel_id}")

    def _navigate_to_chat(self) -> None:
        """Navigate to the real Chaturbate URL after the widget is laid out."""
        if self._web_view:
            self._web_view.setUrl(self._build_url())
            if hasattr(self, "_isolation_timeout"):
                self._isolation_timeout.start()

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
            return True
        return super().eventFilter(obj, event)

    def _on_load_finished(self, ok: bool) -> None:
        """Handle page load completion."""
        if not self._web_view:
            return
        page: Any = self._chat_page
        if not ok and page.take_rejected_navigation():
            # A link the page refused to follow also ends in loadFinished(False),
            # with the chat still on screen: that is not a failed load.
            return
        if not host_matches(self._web_view.url().host(), _CHATURBATE_HOSTS):
            return  # Ignore loads of placeholder / error pages
        if not ok:
            logger.warning(f"Chaturbate page failed to load for {self.channel_key}")
            return
        # Install event filter for Ctrl+scroll zoom on the Chromium render widget
        render_widget = self._web_view.focusProxy()
        if render_widget:
            render_widget.installEventFilter(self)
        # Start isolation: dismiss age gate first
        self._isolation_attempts = 0
        self._web_view.page().runJavaScript(_DISMISS_AGE_GATE_JS, 0, self._on_age_gate_result)

    def _on_age_gate_result(self, result: object) -> None:
        """Handle age gate dismissal, then isolate chat."""
        logger.debug(f"Chaturbate age gate: {result}")
        # Wait for page to settle after age gate dismissal
        delay = 3000 if result in ("clicked", "force_hidden") else 1500
        QTimer.singleShot(delay, self._try_isolate_chat)

    def _on_isolation_timeout(self) -> None:
        """Safety timeout: remove the loading overlay if isolation hasn't completed."""
        if self._loading_overlay:
            logger.warning("Chaturbate isolation timeout — removing loading overlay")
            self._remove_loading_overlay()

    def _try_isolate_chat(self) -> None:
        """Inject JS to find and isolate the chat panel."""
        if not self._web_view:
            return
        self._web_view.page().runJavaScript(_ISOLATE_CHAT_JS, 0, self._on_isolation_result)

    def _on_isolation_result(self, result: object) -> None:
        """Handle chat isolation result."""
        if result is None:
            logger.warning("Chat isolation: JS returned None (script error?)")
            self._isolation_attempts += 1
            if self._isolation_attempts < 5:
                QTimer.singleShot(2000, self._try_isolate_chat)
            return

        if not isinstance(result, str):
            logger.warning(f"Chat isolation: unexpected result type: {type(result)}")
            return

        try:
            data = json.loads(result)
        except json.JSONDecodeError:
            logger.warning(f"Chat isolation: invalid JSON: {result[:200]}")
            return

        if data.get("status") == "error":
            logger.warning(f"Chat isolation JS error: {data.get('message')}")
            return

        if data.get("status") == "isolated":
            children = data.get("children", [])
            logger.info(
                f"Chaturbate chat isolated via '{data.get('selector')}' "
                f"(#{data.get('id')}.{data.get('cls', '')}) "
                f"children={children}"
            )
            self._remove_loading_overlay()
            return

        if data.get("status") == "not_found":
            candidates = data.get("candidates", [])
            self._isolation_attempts += 1
            logger.debug(
                f"Chat not found (attempt {self._isolation_attempts}), candidates: {candidates}"
            )
            if self._isolation_attempts < 5:
                QTimer.singleShot(2000, self._try_isolate_chat)
            else:
                logger.warning(
                    f"Failed to isolate Chaturbate chat after "
                    f"{self._isolation_attempts} attempts. "
                    f"Last candidates: {candidates}"
                )
                if self._web_view:
                    self._web_view.page().setHtml(
                        '<html><body style="background:#1a1a2e;color:#888;'
                        "display:flex;align-items:center;justify-content:center;"
                        "height:100vh;margin:0;font-family:sans-serif;"
                        'font-size:13px;text-align:center">'
                        "Chat not available<br>(room may be offline)"
                        "</body></html>"
                    )
                self._remove_loading_overlay()

    # --- Banner methods ---

    def _update_banner_style(self) -> None:
        theme = get_theme()
        self._title_banner.applyBannerStyle(theme.chat_banner_bg, theme.chat_banner_text)
        self._socials_banner.applyBannerStyle(theme.chat_banner_bg, theme.chat_banner_text)

    def _update_stream_title(self) -> None:
        title = ""
        if self.livestream and self.livestream.title:
            title = self.livestream.title

        if title and self.settings.show_stream_title and not self._title_dismissed:
            escaped = html.escape(title)
            html_title = _COMMAND_RE.sub(r"<b>\1</b>", escaped)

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
        self._title_dismissed = True
        self._title_refresh_timer.stop()

    def _on_socials_dismissed(self) -> None:
        self._socials_dismissed = True

    # --- Public interface (called by ChatWindow) ---

    def apply_theme(self) -> None:
        self._update_banner_style()

    def update_banner_settings(self) -> None:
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
        self.livestream = livestream
        self._update_stream_title()
        if livestream and livestream.live:
            self._title_refresh_timer.start()
        else:
            self._title_refresh_timer.stop()

    def set_socials(self, socials: dict[str, str]) -> None:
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
        self._title_refresh_timer.stop()
        self._remove_loading_overlay()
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
