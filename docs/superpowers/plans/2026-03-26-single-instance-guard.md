# Single Instance Guard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Prevent multiple instances of the app from running simultaneously, with a `--allow-multiple` flag to override.

**Architecture:** A `SingleInstanceGuard` class uses Qt's `QLocalServer`/`QLocalSocket` for cross-platform IPC. The first instance listens on a named local socket. A second instance detects the first via socket connection, sends a "raise" command, shows a warning dialog, and exits. The `--allow-multiple` flag skips the guard entirely.

**Tech Stack:** PySide6 (`QLocalServer`, `QLocalSocket`, `QMessageBox`), argparse

---

### Task 1: Create SingleInstanceGuard core module

**Files:**
- Create: `src/livestream_list/core/single_instance.py`
- Test: `tests/test_single_instance.py`

- [ ] **Step 1: Write the failing test for SingleInstanceGuard**

```python
# tests/test_single_instance.py
"""Tests for single-instance guard."""

from unittest.mock import MagicMock, patch

import pytest

from livestream_list.core.single_instance import SOCKET_NAME, SingleInstanceGuard


@pytest.fixture
def _no_qapp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure QLocalServer/QLocalSocket don't need a real QApplication."""
    # Tests that create real Qt objects will need a QApplication;
    # for unit tests we mock the Qt classes entirely.


class TestSingleInstanceGuard:
    """Tests for SingleInstanceGuard."""

    @patch("livestream_list.core.single_instance.QLocalSocket")
    def test_not_running_when_connection_fails(self, mock_socket_cls: MagicMock) -> None:
        """First instance: no existing server, is_already_running returns False."""
        mock_socket = MagicMock()
        mock_socket_cls.return_value = mock_socket
        mock_socket.waitForConnected.return_value = False

        guard = SingleInstanceGuard()
        assert guard.is_already_running() is False
        mock_socket.connectToServer.assert_called_once_with(SOCKET_NAME)

    @patch("livestream_list.core.single_instance.QLocalSocket")
    def test_already_running_when_connection_succeeds(
        self, mock_socket_cls: MagicMock
    ) -> None:
        """Second instance: server exists, is_already_running returns True."""
        mock_socket = MagicMock()
        mock_socket_cls.return_value = mock_socket
        mock_socket.waitForConnected.return_value = True
        mock_socket.waitForBytesWritten.return_value = True

        guard = SingleInstanceGuard()
        assert guard.is_already_running() is True
        # Should have sent "raise" command
        mock_socket.write.assert_called_once()
        written = mock_socket.write.call_args[0][0]
        assert b"raise" in (written if isinstance(written, bytes) else written.data())

    @patch("livestream_list.core.single_instance.QLocalSocket")
    def test_socket_disconnected_after_sending_raise(
        self, mock_socket_cls: MagicMock
    ) -> None:
        """Second instance cleans up socket after sending raise."""
        mock_socket = MagicMock()
        mock_socket_cls.return_value = mock_socket
        mock_socket.waitForConnected.return_value = True
        mock_socket.waitForBytesWritten.return_value = True

        guard = SingleInstanceGuard()
        guard.is_already_running()
        mock_socket.disconnectFromServer.assert_called_once()


def test_socket_name_is_stable() -> None:
    """Socket name should be a fixed, known value."""
    assert SOCKET_NAME == "livestream-list-qt"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /home/joely/livestream.list.qt && python -m pytest tests/test_single_instance.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'livestream_list.core.single_instance'`

- [ ] **Step 3: Write SingleInstanceGuard implementation**

```python
# src/livestream_list/core/single_instance.py
"""Single-instance guard using Qt local sockets.

Ensures only one instance of the application runs at a time.
The first instance creates a QLocalServer. Subsequent instances
detect it via QLocalSocket, send a "raise" command, and exit.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QByteArray, QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

logger = logging.getLogger(__name__)

SOCKET_NAME = "livestream-list-qt"


class SingleInstanceGuard(QObject):
    """Guards against multiple application instances.

    Usage:
        guard = SingleInstanceGuard()
        if guard.is_already_running():
            # Show warning, exit
            ...
        guard.start_listening()
        # Connect guard.raise_requested to window raise logic
    """

    raise_requested = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._server: QLocalServer | None = None

    def is_already_running(self) -> bool:
        """Check if another instance is already running.

        If one is, sends a 'raise' command to it and returns True.
        """
        socket = QLocalSocket()
        socket.connectToServer(SOCKET_NAME)
        if socket.waitForConnected(1000):
            # Another instance is running — tell it to raise its window
            logger.info("Another instance is already running, sending raise command")
            socket.write(QByteArray(b"raise"))
            socket.waitForBytesWritten(1000)
            socket.disconnectFromServer()
            return True
        return False

    def start_listening(self) -> None:
        """Start the local server to listen for new instance connections."""
        self._server = QLocalServer(self)
        self._server.newConnection.connect(self._on_new_connection)
        if not self._server.listen(SOCKET_NAME):
            # Stale socket from a crash — remove and retry once
            logger.warning("Local server listen failed, removing stale socket and retrying")
            QLocalServer.removeServer(SOCKET_NAME)
            if not self._server.listen(SOCKET_NAME):
                logger.error(
                    f"Failed to start single-instance server: {self._server.errorString()}"
                )

    def _on_new_connection(self) -> None:
        """Handle incoming connection from a new instance."""
        if self._server is None:
            return
        client = self._server.nextPendingConnection()
        if client is None:
            return
        client.waitForReadyRead(1000)
        data = client.readAll().data().decode("utf-8", errors="replace")
        client.close()
        if data.strip() == "raise":
            logger.info("Received raise request from another instance")
            self.raise_requested.emit()

    def cleanup(self) -> None:
        """Close the server."""
        if self._server:
            self._server.close()
            self._server = None
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /home/joely/livestream.list.qt && python -m pytest tests/test_single_instance.py -v`
Expected: All 4 tests PASS

- [ ] **Step 5: Lint and type-check**

Run: `cd /home/joely/livestream.list.qt && ruff check src/livestream_list/core/single_instance.py && mypy src/livestream_list/core/single_instance.py`
Expected: No errors

- [ ] **Step 6: Commit**

```bash
git add src/livestream_list/core/single_instance.py tests/test_single_instance.py
git commit -m "Add SingleInstanceGuard using QLocalServer/QLocalSocket"
```

---

### Task 2: Add --allow-multiple argument parsing to main.py

**Files:**
- Modify: `src/livestream_list/main.py`
- Modify: `src/livestream_list/gui/app.py` (update `run()` signature)

- [ ] **Step 1: Write the failing test for argument parsing**

Add to `tests/test_single_instance.py`:

```python
from livestream_list.main import parse_args


class TestParseArgs:
    """Tests for CLI argument parsing."""

    def test_default_no_allow_multiple(self) -> None:
        """Default: allow_multiple is False."""
        args = parse_args([])
        assert args.allow_multiple is False

    def test_long_flag(self) -> None:
        """--allow-multiple sets the flag."""
        args = parse_args(["--allow-multiple"])
        assert args.allow_multiple is True

    def test_short_flag(self) -> None:
        """-m sets the flag."""
        args = parse_args(["-m"])
        assert args.allow_multiple is True
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /home/joely/livestream.list.qt && python -m pytest tests/test_single_instance.py::TestParseArgs -v`
Expected: FAIL — `ImportError: cannot import name 'parse_args'`

- [ ] **Step 3: Add parse_args to main.py and pass allow_multiple to run()**

In `src/livestream_list/main.py`, replace the entire file with:

```python
#!/usr/bin/env python3
"""Main entry point for Livestream List."""

import argparse
import faulthandler
import logging
import sys

# Print Python traceback on SIGSEGV/SIGFPE/SIGABRT instead of silently crashing
# sys.stderr is None in PyInstaller --windowed builds (no console)
if sys.stderr is not None:
    faulthandler.enable()


def setup_logging() -> None:
    """Set up logging configuration."""
    handlers: list[logging.Handler] = []
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=handlers if handlers else [logging.NullHandler()],
    )

    # Suppress noisy third-party loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("pytchat").setLevel(logging.WARNING)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="livestream-list-qt",
        description="Monitor livestreams on Twitch, YouTube, Kick, and Chaturbate",
    )
    parser.add_argument(
        "-m",
        "--allow-multiple",
        action="store_true",
        default=False,
        help="Allow multiple instances of the application to run simultaneously",
    )
    return parser.parse_args(argv)


def main() -> int:
    """Main entry point."""
    setup_logging()
    args = parse_args()

    try:
        from livestream_list.gui.app import run

        return run(allow_multiple=args.allow_multiple)
    except ImportError as e:
        logging.error(f"Failed to import GUI: {e}")
        logging.error("Make sure PySide6 is installed:")
        logging.error("  pip install PySide6")
        return 1


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Update run() in app.py to accept allow_multiple parameter**

In `src/livestream_list/gui/app.py`, change the `run()` function signature from:

```python
def run() -> int:
    """Run the application."""
```

to:

```python
def run(*, allow_multiple: bool = False) -> int:
    """Run the application."""
```

No other changes to `run()` yet — the guard integration comes in Task 3.

- [ ] **Step 5: Run tests to verify they pass**

Run: `cd /home/joely/livestream.list.qt && python -m pytest tests/test_single_instance.py -v`
Expected: All 7 tests PASS

- [ ] **Step 6: Lint and type-check**

Run: `cd /home/joely/livestream.list.qt && ruff check src/livestream_list/main.py && mypy src/livestream_list/main.py`
Expected: No errors

- [ ] **Step 7: Commit**

```bash
git add src/livestream_list/main.py src/livestream_list/gui/app.py
git commit -m "Add --allow-multiple CLI flag and pass to run()"
```

---

### Task 3: Integrate guard into app startup and connect window raising

**Files:**
- Modify: `src/livestream_list/gui/app.py` — add guard logic to `run()`, cleanup in `Application.cleanup()`

- [ ] **Step 1: Integrate SingleInstanceGuard into run()**

In `src/livestream_list/gui/app.py`, update the `run()` function. Add the import at the top of the function (alongside the existing lazy imports) and add the guard logic after `Application.setAttribute` but before `Application()`:

```python
def run(*, allow_multiple: bool = False) -> int:
    """Run the application."""
    # Import here to avoid circular imports
    from .main_window import MainWindow
    from .tray import TrayIcon, create_app_icon, is_tray_available

    # Must be set before QApplication is created — QWebEngineView requires
    # shared OpenGL contexts. Without this, Qt recreates window surfaces when
    # the first web view is shown, causing a Wayland unmap/remap that triggers
    # KDE's close animation.
    Application.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)

    app = Application()

    # Single-instance guard (after QApplication exists for QLocalServer/QMessageBox)
    guard: SingleInstanceGuard | None = None
    if not allow_multiple:
        from ..core.single_instance import SingleInstanceGuard

        guard = SingleInstanceGuard(parent=app)
        if guard.is_already_running():
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.warning(
                None,
                "Already Running",
                "Livestream List is already running.\n\n"
                "The existing window has been brought to the foreground.\n\n"
                "Use --allow-multiple to run multiple instances.",
            )
            return 0
        guard.start_listening()

    app.initialize()

    # Set application icon (used for taskbar/window icon)
    app.setWindowIcon(create_app_icon(64))

    # Create main window
    main_window = MainWindow(app)
    app.main_window = main_window

    # Connect single-instance raise signal to window focus
    if guard is not None:

        def _raise_window() -> None:
            main_window.showNormal()
            main_window.raise_()
            main_window.activateWindow()

        guard.raise_requested.connect(_raise_window)

    # Create tray icon if available
    if is_tray_available():

        def restore_window() -> None:
            """Restore and focus the main window.

            Uses showNormal() to restore from minimized state. This preserves
            window position on Wayland where hidden windows lose their geometry
            but minimized windows retain it.
            """
            main_window.showNormal()
            main_window.raise_()
            main_window.activateWindow()

        def _set_notif_enabled(enabled: bool) -> None:
            app.settings.notifications.enabled = enabled
            app.save_settings()

        tray = TrayIcon(
            main_window,
            on_open=restore_window,
            on_quit=main_window._quit_app,
            get_notifications_enabled=lambda: app.settings.notifications.enabled,
            set_notifications_enabled=_set_notif_enabled,
            on_show_notification_log=app.show_notification_log,
        )
        tray.show()
        app.tray_icon = tray

    # Show window
    main_window.show()

    # Connect cleanup
    app.aboutToQuit.connect(app.cleanup)

    # Clean up guard on quit
    if guard is not None:
        app.aboutToQuit.connect(guard.cleanup)

    # Start async initialization
    def on_channels_loaded(count: int) -> None:
        main_window.set_loading_complete()
        if count > 0:
            main_window.set_status("Updating stream status...")

    def on_init_complete() -> None:
        main_window._initial_check_complete = True
        main_window.refresh_stream_list()
        main_window.set_status("Ready")
        app.start_refresh_timer()
        # Mark initial load complete for notifications
        assert app.monitor is not None
        app.monitor.set_initial_load_complete()

    app.start_async_init(
        on_channels_loaded=on_channels_loaded,
        on_init_complete=on_init_complete,
    )

    return app.exec()
```

- [ ] **Step 2: Run the full test suite**

Run: `cd /home/joely/livestream.list.qt && python -m pytest tests/ -v`
Expected: All tests PASS

- [ ] **Step 3: Lint and type-check the modified files**

Run: `cd /home/joely/livestream.list.qt && ruff check src/livestream_list/gui/app.py src/livestream_list/main.py && mypy src/livestream_list/gui/app.py src/livestream_list/main.py`
Expected: No errors

- [ ] **Step 4: Manual smoke test**

```bash
# Launch app
pkill -9 -f livestream-list-qt 2>/dev/null; sleep 0.5
.venv/bin/livestream-list-qt &

# Wait for it to start, then try launching a second instance
sleep 3
.venv/bin/livestream-list-qt
# Expected: QMessageBox "Already Running" appears, existing window raises, second instance exits with code 0

# Test --allow-multiple override
.venv/bin/livestream-list-qt --allow-multiple &
# Expected: Second instance starts normally

# Clean up
pkill -9 -f livestream-list-qt 2>/dev/null
```

- [ ] **Step 5: Commit**

```bash
git add src/livestream_list/gui/app.py
git commit -m "Integrate single-instance guard into app startup with window raising"
```
