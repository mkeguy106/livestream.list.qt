"""Dialog for adding channels by name or link, or importing Twitch follows."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...core.models import StreamPlatform, is_youtube_channel_id
from ..safe_text import set_plain_text
from .themed import set_tone

if TYPE_CHECKING:
    from ..app import Application


@dataclass(frozen=True)
class ChannelLink:
    """What a pasted link points at.

    ``channel`` is set for a channel page. For a link to one of the four
    sites that is not a channel page (a video, a directory, a settings page)
    it is empty and ``problem`` says so in words the dialog can show.
    """

    platform: StreamPlatform
    channel: str = ""
    problem: str = ""


_HOST_PREFIX = r"(?:https?://)?(?:www\.|m\.)?"

# First path segments that are pages of the site, not a channel's name. Without
# these, "youtube.com/watch?v=..." was "detected" as a channel called @watch
# and "twitch.tv/directory/following" as one called directory.
_VIDEO_PAGES = {
    StreamPlatform.YOUTUBE: {"watch", "live", "shorts", "embed", "v", "clip"},
    StreamPlatform.TWITCH: {"videos"},
    StreamPlatform.KICK: {"video"},
    StreamPlatform.CHATURBATE: set(),
}
_OTHER_PAGES = {
    StreamPlatform.YOUTUBE: {
        "playlist",
        "results",
        "feed",
        "hashtag",
        "gaming",
        "premium",
        "account",
        "post",
        "channels",
        "trending",
    },
    StreamPlatform.TWITCH: {
        "directory",
        "settings",
        "subscriptions",
        "inventory",
        "drops",
        "wallet",
        "friends",
        "search",
        "downloads",
        "turbo",
        "p",
    },
    StreamPlatform.KICK: {"browse", "categories", "category", "following", "search", "settings"},
    StreamPlatform.CHATURBATE: {"tag", "tags", "auth", "accounts", "followed-cams", "tipping"},
}
_EXAMPLE_LINKS = {
    StreamPlatform.YOUTUBE: "youtube.com/@name",
    StreamPlatform.TWITCH: "twitch.tv/name",
    StreamPlatform.KICK: "kick.com/name",
    StreamPlatform.CHATURBATE: "chaturbate.com/name",
}

_TWITCH_RE = re.compile(_HOST_PREFIX + r"twitch\.tv/([a-zA-Z0-9_]+)", re.IGNORECASE)
_YOUTUBE_SHORT_RE = re.compile(r"(?:https?://)?(?:www\.)?youtu\.be/", re.IGNORECASE)
# A handle may contain dots; the other forms may not.
_YOUTUBE_HANDLE_RE = re.compile(_HOST_PREFIX + r"youtube\.com/@([\w.-]+)", re.IGNORECASE)
_YOUTUBE_PREFIXED_RE = re.compile(
    _HOST_PREFIX + r"youtube\.com/(?:c|channel|user)/([a-zA-Z0-9_-]+)", re.IGNORECASE
)
_YOUTUBE_BARE_RE = re.compile(_HOST_PREFIX + r"youtube\.com/([a-zA-Z0-9_-]+)", re.IGNORECASE)
_KICK_RE = re.compile(_HOST_PREFIX + r"kick\.com/([a-zA-Z0-9_-]+)", re.IGNORECASE)
_CHATURBATE_RE = re.compile(_HOST_PREFIX + r"chaturbate\.com/([a-zA-Z0-9_-]+)", re.IGNORECASE)


def _not_a_channel(platform: StreamPlatform, is_video: bool) -> ChannelLink:
    what = "That is a video link." if is_video else "That link is not a channel page."
    return ChannelLink(
        platform,
        problem=f"{what} Paste the channel's page instead, e.g. {_EXAMPLE_LINKS[platform]}",
    )


def _site_page(platform: StreamPlatform, segment: str) -> ChannelLink | None:
    """A ChannelLink with a problem if ``segment`` is one of the site's own pages."""
    name = segment.lower()
    if name in _VIDEO_PAGES[platform]:
        return _not_a_channel(platform, is_video=True)
    if name in _OTHER_PAGES[platform]:
        return _not_a_channel(platform, is_video=False)
    return None


def parse_channel_link(text: str) -> ChannelLink | None:
    """Work out which channel a pasted link names.

    Returns None when ``text`` is not a link to one of the four sites (it is
    then taken to be a channel name). Qt-free, so it unit-tests on its own.
    """
    text = text.strip()

    match = _TWITCH_RE.match(text)
    if match:
        name = match.group(1)
        return _site_page(StreamPlatform.TWITCH, name) or ChannelLink(StreamPlatform.TWITCH, name)

    if _YOUTUBE_SHORT_RE.match(text):
        # youtu.be only ever links to videos.
        return _not_a_channel(StreamPlatform.YOUTUBE, is_video=True)

    match = _YOUTUBE_HANDLE_RE.match(text)
    if match:
        return ChannelLink(StreamPlatform.YOUTUBE, "@" + match.group(1))

    match = _YOUTUBE_PREFIXED_RE.match(text) or _YOUTUBE_BARE_RE.match(text)
    if match:
        name = match.group(1)
        if match.re is _YOUTUBE_BARE_RE:
            page = _site_page(StreamPlatform.YOUTUBE, name)
            if page:
                return page
        # A real channel id is used as it is; anything else is a handle.
        # A "UC" prefix alone does not make an id (@UCLA is a handle).
        if not is_youtube_channel_id(name):
            name = "@" + name
        return ChannelLink(StreamPlatform.YOUTUBE, name)

    match = _KICK_RE.match(text)
    if match:
        name = match.group(1)
        return _site_page(StreamPlatform.KICK, name) or ChannelLink(StreamPlatform.KICK, name)

    match = _CHATURBATE_RE.match(text)
    if match:
        name = match.group(1)
        return _site_page(StreamPlatform.CHATURBATE, name) or ChannelLink(
            StreamPlatform.CHATURBATE, name
        )

    return None


def not_found_message(platform: StreamPlatform, name: str) -> str:
    """What to say when a lookup comes back empty.

    The API clients answer "not found" for a name that does not exist and
    also when the site could not be reached, so the message covers both.
    """
    site = platform.label
    return (
        f"No {site} channel named '{name}' was found. Check the spelling or paste the "
        f"channel's link. If the name is right, {site} may be unreachable: check your "
        "connection and try again."
    )


class AddChannelDialog(QDialog):
    """Dialog for adding channels by name or link, or importing Twitch follows."""

    def __init__(self, parent: QWidget | None, app: Application) -> None:
        super().__init__(parent)
        self.app = app
        self._link: ChannelLink | None = None
        self._added_count = 0
        self._checking = False

        self.setWindowTitle("Add Channel")
        self.setMinimumWidth(450)
        self.setMinimumHeight(350)

        layout = QVBoxLayout(self)

        # Tab widget
        tabs = QTabWidget()
        layout.addWidget(tabs)

        # "Add by name or link" tab
        manual_tab = QWidget()
        manual_layout = QVBoxLayout(manual_tab)

        # Channel input
        form_layout = QFormLayout()

        self.channel_edit = QLineEdit()
        self.channel_edit.setPlaceholderText("Channel link or name (YouTube: @handle)")
        self.channel_edit.textChanged.connect(self._on_text_changed)
        # Only typing clears the last result; clearing the box after an add must not.
        self.channel_edit.textEdited.connect(lambda _text: self._show_result("", None))
        self.channel_edit.installEventFilter(self)
        self._has_auto_pasted = False
        form_layout.addRow("Channel:", self.channel_edit)

        self.platform_combo = QComboBox()
        for platform in (
            StreamPlatform.TWITCH,
            StreamPlatform.YOUTUBE,
            StreamPlatform.KICK,
            StreamPlatform.CHATURBATE,
        ):
            self.platform_combo.addItem(platform.label, platform)
        form_layout.addRow("Platform:", self.platform_combo)

        manual_layout.addLayout(form_layout)

        # Detection hint: what a pasted link was understood as
        self.hint_label = QLabel("")
        self.hint_label.setWordWrap(True)
        manual_layout.addWidget(self.hint_label)

        # Add button
        self.add_btn = QPushButton("Add Channel")
        self.add_btn.clicked.connect(self._on_add)
        manual_layout.addWidget(self.add_btn)

        # Outcome of the last add. The dialog stays open, so this is where
        # "Added <name>" and every failure are reported.
        self.result_label = QLabel("")
        self.result_label.setWordWrap(True)
        manual_layout.addWidget(self.result_label)

        manual_layout.addStretch()

        tabs.addTab(manual_tab, "Add by name or link")

        # "Import follows" tab
        import_tab = QWidget()
        import_layout = QVBoxLayout(import_tab)

        import_layout.addWidget(QLabel("<b>Twitch</b>"))

        self.twitch_status_label = QLabel()
        import_layout.addWidget(self.twitch_status_label)

        twitch_btn_layout = QHBoxLayout()
        self.twitch_login_btn = QPushButton("Log in to Twitch")
        self.twitch_login_btn.setAutoDefault(False)
        self.twitch_login_btn.clicked.connect(self._on_twitch_login)
        twitch_btn_layout.addWidget(self.twitch_login_btn)

        self.twitch_import_btn = QPushButton("Import Follows")
        self.twitch_import_btn.setAutoDefault(False)
        self.twitch_import_btn.clicked.connect(self._on_import_follows)
        twitch_btn_layout.addWidget(self.twitch_import_btn)

        self.twitch_logout_btn = QPushButton("Log out")
        self.twitch_logout_btn.setAutoDefault(False)
        self.twitch_logout_btn.clicked.connect(self._on_twitch_logout)
        twitch_btn_layout.addWidget(self.twitch_logout_btn)
        twitch_btn_layout.addStretch()

        import_layout.addLayout(twitch_btn_layout)

        import_info = QLabel(
            "Log in to Twitch, then click Import Follows to add every channel you follow."
        )
        import_info.setWordWrap(True)
        import_layout.addWidget(import_info)

        import_layout.addSpacing(12)
        import_layout.addWidget(QLabel("<b>YouTube and Chaturbate</b>"))
        other_info = QLabel(
            "Log in under Preferences > Accounts, then use the Import button there."
        )
        other_info.setWordWrap(True)
        import_layout.addWidget(other_info)

        import_layout.addSpacing(12)
        import_layout.addWidget(QLabel("<b>Kick</b>"))
        kick_info = QLabel(
            'Kick has no follow import. Add Kick channels on the "Add by name or link" tab.'
        )
        kick_info.setWordWrap(True)
        import_layout.addWidget(kick_info)

        import_layout.addStretch()

        tabs.addTab(import_tab, "Import follows")

        # Close button
        close_btn = QPushButton("Close")
        close_btn.setAutoDefault(False)
        close_btn.clicked.connect(self._on_close)
        layout.addWidget(close_btn)

        # Enter adds. Set now that the button is inside the dialog: a button
        # made the default before that is not the dialog's default.
        self._update_add_button()

        # Update Twitch status
        self._update_twitch_status()

        # Auto-paste from clipboard on dialog open
        self._try_paste_clipboard()

        # Typing starts in the field; focus used to open on the tab bar.
        self.channel_edit.setFocus()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        """Handle focus events for auto-paste."""
        if obj == self.channel_edit and event.type() == QEvent.Type.FocusIn:
            if not self._has_auto_pasted and not self.channel_edit.text():
                self._try_paste_clipboard()
        return super().eventFilter(obj, event)

    def _try_paste_clipboard(self) -> None:
        """Try to paste URL from clipboard."""
        clipboard = QApplication.clipboard()
        text = clipboard.text()
        if text and self._looks_like_url(text):
            self.channel_edit.setText(text)
            self._has_auto_pasted = True

    def _looks_like_url(self, text: str) -> bool:
        """Check if text looks like a streaming URL."""
        patterns = ["twitch.tv", "youtube.com", "youtu.be", "kick.com", "chaturbate.com"]
        return any(p in text.lower() for p in patterns)

    def _on_text_changed(self, text: str) -> None:
        """Show what a pasted link was understood as, or why it cannot be added."""
        self._link = parse_channel_link(text)
        link = self._link
        if link is None:
            set_plain_text(self.hint_label, "")
        else:
            # Update platform dropdown
            for i in range(self.platform_combo.count()):
                if self.platform_combo.itemData(i) == link.platform:
                    self.platform_combo.setCurrentIndex(i)
                    break
            if link.problem:
                set_plain_text(self.hint_label, link.problem)
                set_tone(self.hint_label, "error")
            else:
                set_plain_text(self.hint_label, f"Detected: {link.platform.label} / {link.channel}")
                set_tone(self.hint_label, "hint", "font-style: italic;")
        self._update_add_button()

    def _update_add_button(self) -> None:
        """A link that is not a channel page cannot be added; say "Checking..." while busy."""
        blocked = self._link is not None and bool(self._link.problem)
        usable = not self._checking and not blocked
        self.add_btn.setEnabled(usable)
        self.add_btn.setText("Checking..." if self._checking else "Add Channel")
        if usable:
            # A dialog forgets its default button once that button has been
            # disabled, and Enter then did nothing after the first add.
            self.add_btn.setDefault(True)

    def _set_checking(self, checking: bool) -> None:
        self._checking = checking
        self.channel_edit.setEnabled(not checking)
        self.platform_combo.setEnabled(not checking)
        self._update_add_button()
        if not checking:
            # Disabling the field moved the focus on to the Close button.
            # Whatever the outcome, the next thing typed belongs in the field.
            self.channel_edit.setFocus()

    def _show_result(self, text: str, tone: str | None) -> None:
        # Channel names and error text come from the network: never as markup.
        set_plain_text(self.result_label, text)
        set_tone(self.result_label, tone)

    def _on_add(self) -> None:
        """Look the channel up and add it; the dialog stays open for the next one."""
        if self._checking:
            return
        link = self._link
        if link is not None and link.problem:
            # The button is disabled for these; Enter must not get around it.
            return

        text = self.channel_edit.text().strip()
        channel_id = link.channel if link else text
        # Qt hands the combo's data back as a plain string, not the enum.
        platform = link.platform if link else StreamPlatform(self.platform_combo.currentData())
        monitor = self.app.monitor

        if not channel_id:
            self._show_result("Enter a channel link or name first.", "error")
            return
        if not monitor:
            self._show_result("The channel list is still loading. Try again in a moment.", "error")
            return

        # add_channel() hands back the existing entry for a channel that is
        # already followed, so remember what was there to tell the two apart.
        known = {channel.unique_key for channel in monitor.channels}

        self._set_checking(True)
        self._show_result(f"Checking {platform.label}...", "hint")

        async def add_channel() -> object:
            return await monitor.add_channel(channel_id, platform)

        def on_complete(result: object) -> None:
            self._set_checking(False)
            if not result:
                self._show_result(not_found_message(platform, channel_id), "error")
                return
            name = getattr(result, "display_name", "") or getattr(result, "channel_id", "")
            if getattr(result, "unique_key", None) in known:
                self._show_result(f"{name} is already in your list.", "hint")
                return
            self._added_count += 1
            self.channel_edit.clear()
            self._show_result(f"Added {name}. You can add another channel or close.", "success")
            if self.app.main_window:
                self.app.main_window.refresh_stream_list()

        def on_error(error: str) -> None:
            self._set_checking(False)
            self._show_result(
                f"Could not add the channel because the {platform.label} lookup failed. "
                f"Check your connection and try again. ({error})",
                "error",
            )

        from ..app import AsyncWorker

        worker = AsyncWorker(add_channel, self.app.monitor, parent=self)
        worker.finished.connect(on_complete)
        worker.error.connect(on_error)
        worker.start()

    def _on_close(self) -> None:
        """Close; report "accepted" if anything was added so the caller refreshes."""
        if self._added_count:
            self.accept()
        else:
            self.reject()

    def _update_twitch_status(self) -> None:
        """Update Twitch login status display."""
        if self.app.settings.twitch.access_token:
            login = self.app.settings.twitch.login_name
            # The name comes from Twitch: plain text, never markup.
            set_plain_text(
                self.twitch_status_label, f"Logged in as {login}" if login else "Logged in"
            )
            set_tone(self.twitch_status_label, "success", "font-weight: bold;")
            self.twitch_login_btn.hide()
            self.twitch_import_btn.show()
            self.twitch_logout_btn.show()
        else:
            set_plain_text(self.twitch_status_label, "Not logged in")
            set_tone(self.twitch_status_label, "hint")
            self.twitch_login_btn.show()
            self.twitch_import_btn.hide()
            self.twitch_logout_btn.hide()

    def _on_twitch_login(self) -> None:
        """Handle Twitch login."""
        from .import_follows import ImportFollowsDialog

        dialog = ImportFollowsDialog(self, self.app, StreamPlatform.TWITCH)
        dialog.exec()
        self._update_twitch_status()

        # Reconnect chat with new token/scopes
        if self.app.settings.twitch.access_token and self.app.chat_manager:
            self.app.chat_manager.reconnect_twitch()

        self._refresh_after_import(dialog)

    def _on_import_follows(self) -> None:
        """Handle import follows."""
        from .import_follows import ImportFollowsDialog

        dialog = ImportFollowsDialog(self, self.app, StreamPlatform.TWITCH, start_import=True)
        dialog.exec()
        self._refresh_after_import(dialog)

    def _refresh_after_import(self, dialog: QDialog) -> None:
        """Fetch live status for imported channels without a burst of notifications."""
        added = getattr(dialog, "_added_count", 0)
        monitor = self.app.monitor
        if added > 0 and monitor:
            monitor.suppress_notifications()

            def on_refresh_complete() -> None:
                monitor.resume_notifications()
                if self.app.main_window:
                    self.app.main_window.refresh_stream_list()

            if self.app.main_window:
                self.app.main_window.refresh_stream_list()

            self.app.refresh(on_complete=on_refresh_complete)

    def _on_twitch_logout(self) -> None:
        """Log out of Twitch, the same way Preferences > Accounts does."""
        from .preferences.accounts_tab import log_out_of_twitch

        log_out_of_twitch(self.app)
        self._update_twitch_status()
