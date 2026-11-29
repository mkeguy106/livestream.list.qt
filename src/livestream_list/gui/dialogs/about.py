"""About dialog with update check functionality."""

from __future__ import annotations

import json
import threading
import urllib.request
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ... import __version__
from ...core.urls import is_web_url
from ..safe_text import escape
from .themed import follow_theme, set_tone, themed_link

if TYPE_CHECKING:
    from ..app import Application

GITHUB_REPO = "mkeguy106/livestream.list.qt"
_UPDATE_CHECK_TIMEOUT = 10


def fetch_latest_release(repo: str = GITHUB_REPO) -> dict[str, Any]:
    """Ask GitHub for the newest release. Blocks on the network: never call on the GUI thread."""
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(url, headers={"User-Agent": "Livestream-List-Qt"})
    with urllib.request.urlopen(req, timeout=_UPDATE_CHECK_TIMEOUT) as response:
        data = json.loads(response.read().decode())
    if not isinstance(data, dict):
        raise ValueError("unexpected reply from GitHub")
    return data


class AboutDialog(QDialog):
    """About dialog with update check functionality."""

    GITHUB_REPO = GITHUB_REPO

    # Carries the release data (a dict) or the exception from the worker
    # thread back to the GUI thread.
    _update_checked = Signal(object)

    def __init__(self, parent: QWidget | None, app: Application) -> None:
        super().__init__(parent)
        self.app = app

        self.setWindowTitle("About Livestream List (Qt)")
        self.setMinimumWidth(350)

        layout = QVBoxLayout(self)

        # App icon and name
        title_label = QLabel("<h2>Livestream List (Qt)</h2>")
        title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title_label)

        # Version
        version_label = QLabel(f"<p>Version {escape(__version__)}</p>")
        version_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(version_label)

        # Description
        desc_label = QLabel(
            "<p>Monitor your favorite livestreams on<br>Twitch, YouTube, Kick, and Chaturbate.</p>"
        )
        desc_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(desc_label)

        # License
        license_label = QLabel("<p>Licensed under GPL-2.0</p>")
        license_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(license_label)

        # GitHub link. The colour is written into the markup, so the text is
        # rebuilt whenever the theme changes.
        github_label = QLabel()
        github_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        github_label.setOpenExternalLinks(True)
        repo_url = f"https://github.com/{self.GITHUB_REPO}"
        follow_theme(
            github_label,
            lambda: github_label.setText(f"<p>{themed_link(repo_url, 'GitHub Repository')}</p>"),
        )
        layout.addWidget(github_label)

        layout.addSpacing(10)

        # Update status label (hidden initially)
        self.update_status = QLabel()
        self.update_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.update_status.setWordWrap(True)
        self.update_status.setOpenExternalLinks(True)
        self.update_status.hide()
        layout.addWidget(self.update_status)

        # Buttons
        button_layout = QHBoxLayout()

        self.check_updates_btn = QPushButton("Check for Updates")
        self.check_updates_btn.clicked.connect(self._check_for_updates)
        button_layout.addWidget(self.check_updates_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        button_layout.addWidget(close_btn)

        layout.addLayout(button_layout)

        self._update_checked.connect(self._on_update_checked)

    def _check_for_updates(self) -> None:
        """Check GitHub for the latest release, without freezing the window."""
        self.check_updates_btn.setEnabled(False)
        self.check_updates_btn.setText("Checking...")
        self.update_status.setTextFormat(Qt.TextFormat.PlainText)
        self.update_status.setText("Checking for updates...")
        set_tone(self.update_status, None)
        self.update_status.show()

        def run() -> None:
            result: object
            try:
                result = fetch_latest_release(self.GITHUB_REPO)
            except Exception as e:
                result = e
            try:
                self._update_checked.emit(result)
            except RuntimeError:
                # The dialog was destroyed while the request was in flight.
                pass

        threading.Thread(target=run, daemon=True, name="update-check").start()

    def _on_update_checked(self, result: object) -> None:
        """Show the outcome of the update check (runs on the GUI thread)."""
        self.check_updates_btn.setEnabled(True)
        self.check_updates_btn.setText("Check for Updates")
        self._show_update_result(result)
        # The result can be several lines longer than "Checking...": make
        # room for it rather than clip it.
        self.adjustSize()

    def _show_update_result(self, result: object) -> None:
        if isinstance(result, Exception) or not isinstance(result, dict):
            reason = str(result) or type(result).__name__
            self.update_status.setTextFormat(Qt.TextFormat.PlainText)
            self.update_status.setText(
                "Could not reach GitHub to check for updates. Check your connection "
                f"and try again later.\n({reason[:200]})"
            )
            set_tone(self.update_status, "error")
            return

        latest_version = str(result.get("tag_name") or "").lstrip("v")
        current_version = __version__

        if latest_version and self._compare_versions(latest_version, current_version) > 0:
            # Everything in the reply is text from the network: escaped, and
            # only an http(s) address becomes the link.
            download_url = result.get("html_url")
            if not is_web_url(download_url):
                download_url = f"https://github.com/{self.GITHUB_REPO}/releases"
            self.update_status.setTextFormat(Qt.TextFormat.RichText)
            self.update_status.setText(
                "<b>Update available!</b><br>"
                f"Current: v{escape(current_version)}<br>"
                f"Latest: v{escape(latest_version)}<br><br>"
                f"{themed_link(str(download_url), 'Download from GitHub')}"
            )
            set_tone(self.update_status, "success")
        else:
            self.update_status.setTextFormat(Qt.TextFormat.PlainText)
            self.update_status.setText("You're running the latest version.")
            set_tone(self.update_status, None)

    def _compare_versions(self, v1: str, v2: str) -> int:
        """Compare two version strings. Returns >0 if v1 > v2, <0 if v1 < v2, 0 if equal."""

        def parse_version(v: str) -> list[int]:
            parts: list[int] = []
            for part in v.split("."):
                try:
                    parts.append(int(part))
                except ValueError:
                    parts.append(0)
            return parts

        p1 = parse_version(v1)
        p2 = parse_version(v2)

        # Pad to same length
        max_len = max(len(p1), len(p2))
        p1.extend([0] * (max_len - len(p1)))
        p2.extend([0] * (max_len - len(p2)))

        for a, b in zip(p1, p2):
            if a > b:
                return 1
            if a < b:
                return -1
        return 0
