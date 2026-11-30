"""Dialog for importing YouTube subscriptions using cookie auth."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QLabel,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..safe_text import set_plain_text
from .import_follows import grow_to_fit, import_summary
from .themed import set_tone

if TYPE_CHECKING:
    from ..app import Application

logger = logging.getLogger(__name__)

_NOT_LOGGED_IN = (
    "You are not logged in to YouTube. Log in under Preferences > Accounts, then try again."
)


class YouTubeImportDialog(QDialog):
    """Dialog for importing YouTube subscriptions using cookie auth."""

    import_complete = Signal(object)  # list[Channel] or Exception
    filter_progress = Signal(int, int, str)  # checked, total, channel_name

    def __init__(self, parent: QWidget | None, app: Application) -> None:
        super().__init__(parent)
        self.app = app
        self._added_count = 0
        # How many subscriptions YouTube returned before the livestream filter.
        self._fetched_count = 0

        self.setWindowTitle("Import YouTube Subscriptions")
        self.setMinimumWidth(400)
        self.setMinimumHeight(250)

        layout = QVBoxLayout(self)

        # Stack for different states
        self.stack = QStackedWidget()
        layout.addWidget(self.stack)

        # Ready page (0)
        ready_page = QWidget()
        ready_layout = QVBoxLayout(ready_page)
        ready_layout.addStretch(1)

        ready_label = QLabel(
            "Import your YouTube subscriptions as channels.\n"
            "This uses your YouTube login to fetch your subscription list."
        )
        ready_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ready_label.setWordWrap(True)
        ready_layout.addWidget(ready_label)

        # Filter checkbox
        self.filter_checkbox = QCheckBox("Only import channels that do livestreams")
        self.filter_checkbox.setChecked(True)
        self.filter_checkbox.setToolTip(
            "Check each channel's /live tab to see if they stream.\n"
            "This takes longer but avoids importing channels that never go live."
        )
        ready_layout.addWidget(self.filter_checkbox, 0, Qt.AlignmentFlag.AlignCenter)

        import_btn = QPushButton("Import Subscriptions")
        import_btn.clicked.connect(self._start_import)
        ready_layout.addWidget(import_btn, 0, Qt.AlignmentFlag.AlignCenter)

        ready_layout.addStretch(1)
        self.stack.addWidget(ready_page)

        # Importing page (1)
        importing_page = QWidget()
        importing_layout = QVBoxLayout(importing_page)
        importing_layout.addStretch(1)

        self.import_label = QLabel("Fetching subscriptions...")
        self.import_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        importing_layout.addWidget(self.import_label)

        self.import_progress = QProgressBar()
        self.import_progress.setMaximumWidth(300)
        self.import_progress.setRange(0, 0)  # Indeterminate
        importing_layout.addWidget(self.import_progress, 0, Qt.AlignmentFlag.AlignCenter)

        importing_layout.addStretch(1)
        self.stack.addWidget(importing_page)

        # Done page (2)
        done_page = QWidget()
        done_layout = QVBoxLayout(done_page)
        done_layout.addStretch(1)

        self.done_label = QLabel("")
        self.done_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.done_label.setWordWrap(True)
        done_layout.addWidget(self.done_label)

        done_layout.addStretch(1)
        self.stack.addWidget(done_page)

        # Close button
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.accept)
        layout.addWidget(self.close_btn, 0, Qt.AlignmentFlag.AlignCenter)

        self.import_complete.connect(self._on_import_complete)
        self.filter_progress.connect(self._on_filter_progress)

    def _start_import(self) -> None:
        """Start fetching YouTube subscriptions in a background thread."""
        self.stack.setCurrentIndex(1)
        self.close_btn.setEnabled(False)
        self._filter_livestreams = self.filter_checkbox.isChecked()

        from ..chat.youtube_web_chat import get_youtube_cookie_string

        cookies = get_youtube_cookie_string()
        if not cookies:
            self._show_done(_NOT_LOGGED_IN, failed=True)
            return

        import threading

        def run() -> None:
            try:
                from ...api.youtube import YouTubeApiClient

                client = YouTubeApiClient(
                    self.app.settings.youtube,
                    concurrency=self.app.settings.performance.youtube_concurrency,
                )

                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    channels = loop.run_until_complete(client.get_subscriptions(cookies))
                    self._fetched_count = len(channels)

                    if self._filter_livestreams and channels:
                        # Filter to only channels that do livestreams
                        def progress_callback(checked: int, total: int, name: str) -> None:
                            self.filter_progress.emit(checked, total, name)

                        channels = loop.run_until_complete(
                            client.filter_channels_by_livestream(channels, progress_callback)
                        )

                    self.import_complete.emit(channels)
                finally:
                    loop.close()
            except Exception as e:
                logger.error(f"YouTube import error: {e}")
                self.import_complete.emit(e)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

    def _on_filter_progress(self, checked: int, total: int, channel_name: str) -> None:
        """Update UI with filter progress."""
        self.import_label.setText(f"Checking livestream capability...\n{channel_name}")
        self.import_progress.setRange(0, total)
        self.import_progress.setValue(checked)

    def _show_done(self, message: str, failed: bool = False) -> None:
        # Failure text can carry a reply from the network: plain text only.
        set_plain_text(self.done_label, message)
        set_tone(self.done_label, "error" if failed else None)
        self.stack.setCurrentIndex(2)
        self.close_btn.setEnabled(True)
        grow_to_fit(self)

    def _on_import_complete(self, result: object) -> None:
        """Handle import completion on the main thread."""
        if isinstance(result, Exception):
            reason = str(result) or type(result).__name__
            self._show_done(
                "Could not get your subscriptions from YouTube. Check your connection and "
                "that you are still logged in (Preferences > Accounts), then try again.\n\n"
                f"Details: {reason[:300]}",
                failed=True,
            )
            return

        channels = result
        if not channels or not isinstance(channels, list):
            if self._fetched_count:
                # The filter removed everything; that is not "no subscriptions".
                self._show_done(
                    f"None of your {self._fetched_count} subscriptions has livestreams, so "
                    "nothing was imported. To import them anyway, close this window and "
                    'try again with "Only import channels that do livestreams" unticked.'
                )
            else:
                self._show_done(
                    "YouTube returned no subscriptions for this account. If you do have "
                    "subscriptions, log out and log in again in Preferences > Accounts."
                )
            return

        # Add channels
        self.import_progress.setRange(0, len(channels))
        monitor = self.app.monitor
        added = 0
        for i, ch in enumerate(channels):
            if monitor and monitor.add_channel_direct(ch):
                added += 1
            self.import_progress.setValue(i + 1)
            QApplication.processEvents()

        self.app.save_channels()
        self._added_count = added
        message = import_summary(added, len(channels))
        filtered_out = self._fetched_count - len(channels)
        if filtered_out > 0:
            message += f"\n{filtered_out} subscriptions without livestreams were left out."
        self._show_done(message)
