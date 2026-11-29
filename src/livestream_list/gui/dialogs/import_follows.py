"""Dialog for logging in to Twitch and, optionally, importing followed channels."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QLabel,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...core.models import Channel, StreamPlatform
from ..safe_text import set_plain_text
from .themed import set_tone

if TYPE_CHECKING:
    from ..app import Application

logger = logging.getLogger(__name__)

# How long the browser authorization may take before the login is given up.
LOGIN_TIMEOUT_SECONDS = 120

_PAGE_LOGIN, _PAGE_WAITING, _PAGE_READY, _PAGE_IMPORTING = range(4)


def import_summary(added: int, total: int) -> str:
    """Say how an import went: what is new, and what was already there.

    ``total`` is how many channels the site returned and ``added`` how many of
    them were not in the list yet. "Added 0 channels" used to be all there was
    when everything had been imported before.
    """
    existing = total - added
    if added == 0:
        if total == 1:
            return "Nothing new to add: the 1 channel found is already in your list."
        return f"Nothing new to add: all {total} channels found are already in your list."
    text = f"Added {added} new channel{'' if added == 1 else 's'}."
    if existing == 1:
        text += " 1 was already in your list."
    elif existing > 1:
        text += f" {existing} were already in your list."
    return text


def login_failure_message(site: str, *, timed_out: bool, error: str = "") -> str:
    """Why a browser login did not finish, in words for the user.

    ``error`` is exception text; it goes after the plain sentence, never
    instead of it.
    """
    if error:
        return f"{site} login could not be completed. Try again. ({error})"
    if timed_out:
        minutes = LOGIN_TIMEOUT_SECONDS // 60
        return f"{site} login was not completed (timed out after {minutes} minutes). Try again."
    return (
        f"{site} login was not completed: it was denied in the browser, or {site} "
        "did not accept it. Try again."
    )


def grow_to_fit(dialog: QDialog) -> None:
    """Make a dialog tall enough for a message that wraps over several lines.

    A top-level window does not grow by itself when a wrapped label needs
    more lines, so a long result was cut off at the top and bottom.
    """
    layout = dialog.layout()
    if layout is None:
        return
    width = dialog.width()
    needed = (
        layout.totalHeightForWidth(width)
        if layout.hasHeightForWidth()
        else layout.totalSizeHint().height()
    )
    if needed > dialog.height():
        dialog.resize(width, needed)


class ImportFollowsDialog(QDialog):
    """Log in to Twitch; importing the followed channels is an optional second step.

    Opened with ``start_import=True`` (the "Import Follows" buttons) it goes
    straight to the import when already logged in.
    """

    # Signals for thread-safe UI updates. Results travel in the signal, not in
    # attributes written from the worker thread.
    login_complete = Signal(bool, str)  # timed out, exception text
    import_complete = Signal(object)  # list[Channel] or Exception

    def __init__(
        self,
        parent: QWidget | None,
        app: Application,
        platform: StreamPlatform,
        start_import: bool = False,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.platform = platform
        self._start_import = start_import
        self._added_count = 0  # Track imported channels
        site = platform.label

        logged_in = bool(self.app.settings.twitch.access_token)
        if start_import and logged_in:
            self.setWindowTitle(f"Import {site} Follows")
        else:
            self.setWindowTitle(f"Log in to {site}")
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)

        # Stack for different states
        self.stack = QStackedWidget()
        layout.addWidget(self.stack)

        # Login page
        login_page = QWidget()
        login_layout = QVBoxLayout(login_page)
        login_layout.addStretch(1)

        login_label = QLabel(
            "Log in to send chat messages, receive whispers and import the channels you follow."
        )
        login_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        login_label.setWordWrap(True)
        login_layout.addWidget(login_label)

        self.login_btn = QPushButton(f"Log in with {site}")
        self.login_btn.setToolTip(f"Opens {site} in your browser to authorize this app")
        self.login_btn.clicked.connect(self._start_login)
        login_layout.addWidget(self.login_btn, 0, Qt.AlignmentFlag.AlignCenter)

        # Why the last attempt failed. Empty until one does.
        self.login_error_label = QLabel("")
        self.login_error_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.login_error_label.setWordWrap(True)
        set_tone(self.login_error_label, "error")
        login_layout.addWidget(self.login_error_label)

        login_layout.addStretch(1)
        self.stack.addWidget(login_page)

        # Waiting page
        waiting_page = QWidget()
        waiting_layout = QVBoxLayout(waiting_page)
        waiting_layout.addStretch(1)

        waiting_label = QLabel(
            "Waiting for authorization...\nFinish logging in in your browser, then come back here."
        )
        waiting_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        waiting_layout.addWidget(waiting_label)

        waiting_layout.addStretch(1)
        self.stack.addWidget(waiting_page)

        # Ready page: logged in. Importing is offered, not assumed.
        ready_page = QWidget()
        ready_layout = QVBoxLayout(ready_page)
        ready_layout.addStretch(1)

        self.ready_label = QLabel()
        self.ready_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_tone(self.ready_label, "success", "font-weight: bold;")
        ready_layout.addWidget(self.ready_label)

        ready_hint = QLabel(
            "You can close this window now.\n"
            "To also add every channel you follow, click the button below."
        )
        ready_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ready_hint.setWordWrap(True)
        ready_layout.addWidget(ready_hint)

        self.import_btn = QPushButton("Import Followed Channels")
        self.import_btn.setAutoDefault(False)
        self.import_btn.clicked.connect(self._start_import_follows)
        ready_layout.addWidget(self.import_btn, 0, Qt.AlignmentFlag.AlignCenter)

        ready_layout.addStretch(1)
        self.stack.addWidget(ready_page)

        # Importing page
        importing_page = QWidget()
        importing_layout = QVBoxLayout(importing_page)
        importing_layout.addStretch(1)

        self.import_label = QLabel("Fetching followed channels...")
        self.import_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.import_label.setWordWrap(True)
        importing_layout.addWidget(self.import_label)

        self.import_progress = QProgressBar()
        self.import_progress.setMaximumWidth(300)
        importing_layout.addWidget(self.import_progress, 0, Qt.AlignmentFlag.AlignCenter)

        self.import_detail = QLabel("")
        self.import_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_tone(self.import_detail, "hint")
        importing_layout.addWidget(self.import_detail)

        importing_layout.addStretch(1)
        self.stack.addWidget(importing_page)

        # Close button
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.accept)
        layout.addWidget(self.close_btn, 0, Qt.AlignmentFlag.AlignCenter)

        # Connected once: connecting per attempt ran the handler once for
        # every earlier attempt as well.
        self.login_complete.connect(self._on_login_complete)
        self.import_complete.connect(self._on_import_result)

        # Determine initial state
        if logged_in:
            self._show_ready()
            if start_import:
                QTimer.singleShot(100, self._start_import_follows)
        else:
            self.stack.setCurrentIndex(_PAGE_LOGIN)

    def _show_ready(self) -> None:
        login = self.app.settings.twitch.login_name
        # The name comes from Twitch: plain text, never markup.
        set_plain_text(self.ready_label, f"Logged in as {login}." if login else "Logged in.")
        self.stack.setCurrentIndex(_PAGE_READY)
        self.close_btn.setDefault(True)
        grow_to_fit(self)

    def _start_login(self) -> None:
        """Start the OAuth login flow."""
        set_plain_text(self.login_error_label, "")
        self.stack.setCurrentIndex(_PAGE_WAITING)

        def run_login() -> None:
            started = time.monotonic()
            error = ""
            try:
                from ...api.twitch import TwitchApiClient

                client = TwitchApiClient(self.app.settings.twitch)

                async def do_login() -> bool:
                    success = await client.oauth_login(timeout=LOGIN_TIMEOUT_SECONDS)
                    if success:
                        self.app.settings.save()
                    return success

                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(do_login())
                finally:
                    loop.close()
            except Exception as e:
                logger.error(f"Login error: {e}")
                error = str(e) or type(e).__name__
            # oauth_login() only reports success or failure. A failure that
            # used up the whole wait is a timeout; an earlier one means the
            # request was denied or the token was rejected.
            timed_out = time.monotonic() - started >= LOGIN_TIMEOUT_SECONDS
            # Emit signal to update UI on main thread
            self.login_complete.emit(timed_out, error)

        threading.Thread(target=run_login, daemon=True).start()

    def _on_login_complete(self, timed_out: bool, error: str) -> None:
        if self.app.settings.twitch.access_token:
            self._show_ready()
            return
        self.stack.setCurrentIndex(_PAGE_LOGIN)
        set_plain_text(
            self.login_error_label,
            login_failure_message(self.platform.label, timed_out=timed_out, error=error),
        )
        grow_to_fit(self)

    def _start_import_follows(self) -> None:
        """Start importing followed channels."""
        self.setWindowTitle(f"Import {self.platform.label} Follows")
        self.stack.setCurrentIndex(_PAGE_IMPORTING)
        self.close_btn.setEnabled(False)

        def run_import() -> None:
            result: object
            try:
                from ...api.twitch import TwitchApiClient

                async def do_import() -> list[Channel]:
                    client = TwitchApiClient(self.app.settings.twitch)
                    client._session = None
                    try:
                        # Uses the current authenticated user
                        return await client.get_followed_channels()
                    finally:
                        await client.close()

                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    result = loop.run_until_complete(do_import())
                finally:
                    loop.close()
            except Exception as e:
                logger.error(f"Import error: {e}")
                result = e
            self.import_complete.emit(result)

        threading.Thread(target=run_import, daemon=True).start()

    def _on_import_result(self, result: object) -> None:
        """Add the fetched channels, or say why there are none."""
        site = self.platform.label
        if isinstance(result, PermissionError):
            # Raised for an expired or revoked token, and also when the token
            # check itself could not reach Twitch.
            self._finish_import(
                f"{site} did not accept your login, or could not be reached. Check your "
                "connection. If it keeps failing, log out and log in again in "
                "Preferences > Accounts.",
                failed=True,
            )
            return
        if isinstance(result, Exception):
            reason = str(result) or type(result).__name__
            self._finish_import(f"Could not reach {site}: {reason}. Try again.", failed=True)
            return
        channels = result if isinstance(result, list) else []
        if not channels:
            # The client also returns an empty list when a request fails part
            # way, so this cannot claim the account follows nobody.
            self._finish_import(
                f"{site} returned no followed channels. If you do follow channels "
                "there, check your connection and try again."
            )
            return

        self.import_progress.setRange(0, len(channels))
        monitor = self.app.monitor

        added = 0
        for i, ch in enumerate(channels):
            if monitor and monitor.add_channel_direct(ch):
                added += 1
                # Only for channels that really were added; duplicates are skipped.
                set_plain_text(self.import_detail, f"Added: {ch.display_name or ch.channel_id}")

            self.import_progress.setValue(i + 1)
            QApplication.processEvents()

        self.app.save_channels()
        self._added_count = added  # Read by the caller after exec()
        set_plain_text(self.import_detail, "")
        self._finish_import(import_summary(added, len(channels)), imported=True)

    def _finish_import(self, message: str, failed: bool = False, imported: bool = False) -> None:
        self.stack.setCurrentIndex(_PAGE_IMPORTING)
        set_plain_text(self.import_label, message)
        set_tone(self.import_label, "error" if failed else None)
        # No progress to show when nothing was imported.
        self.import_progress.setVisible(imported)
        self.close_btn.setEnabled(True)
        grow_to_fit(self)
