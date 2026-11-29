"""Single-instance guard using Qt local sockets.

Ensures only one instance of the application runs at a time.
The first instance creates a QLocalServer. Subsequent instances
detect it via QLocalSocket, send a "raise" command, and exit.
"""

from __future__ import annotations

import logging
import os
import stat
import sys

from PySide6.QtCore import QByteArray, QObject, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

logger = logging.getLogger(__name__)

SOCKET_NAME = "livestream-list-qt"

# sockaddr_un holds about 104 bytes of path on the BSDs and 108 on Linux.
_MAX_SOCKET_PATH = 100
# How long a connected client may stay silent before it is dropped.
_CLIENT_TIMEOUT_MS = 5000


def _private_runtime_dir() -> str | None:
    """The user's own runtime directory, if there is a trustworthy one.

    ``XDG_RUNTIME_DIR`` is per user and mode 0700, so only this user can
    create a socket in it. Inside Flatpak each instance has a private one
    except for ``app/<app id>``, which every instance of the app shares.
    """
    if sys.platform == "win32":
        return None
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not os.path.isabs(runtime):
        return None
    flatpak_id = os.environ.get("FLATPAK_ID", "")
    candidates = [os.path.join(runtime, "app", flatpak_id)] if flatpak_id else []
    candidates.append(runtime)
    for candidate in candidates:
        try:
            info = os.stat(candidate)
        except OSError:
            continue
        if (
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            return candidate
    return None


def socket_name() -> str:
    """The name both the server and its clients use for the local socket.

    A bare name puts the socket in the shared temp directory, where another
    local user can create it first (and every launch then reports "already
    running"), where a second user of the same machine collides with the
    first, and which moves whenever ``TMPDIR`` differs between two launches.
    So the socket goes in the user's runtime directory when there is one.
    Windows keeps the bare name: it is a named pipe there, not a file.
    """
    if sys.platform == "win32":
        return SOCKET_NAME
    runtime = _private_runtime_dir()
    if runtime:
        path = os.path.join(runtime, SOCKET_NAME)
        if len(os.fsencode(path)) <= _MAX_SOCKET_PATH:
            return path
    # No usable runtime directory: still the shared temp directory, but at
    # least a name of our own.
    return f"{SOCKET_NAME}-{os.getuid()}"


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
        socket.connectToServer(socket_name())
        if socket.waitForConnected(1000):
            # Another instance is running — tell it to raise its window
            logger.info("Another instance is already running, sending raise command")
            socket.write(QByteArray(b"raise"))
            socket.waitForBytesWritten(1000)
            socket.disconnectFromServer()
            return True
        return False

    @staticmethod
    def _answers(name: str) -> bool:
        """Whether a live server is accepting connections on ``name``."""
        probe = QLocalSocket()
        probe.connectToServer(name)
        alive = probe.waitForConnected(500)
        if alive:
            probe.disconnectFromServer()
        return bool(alive)

    def start_listening(self) -> None:
        """Start the local server to listen for new instance connections."""
        name = socket_name()
        # Never take the name from an instance that is alive. With access
        # options set Qt puts the socket in place by renaming over whatever is
        # there, so listen() itself would silently cut a running instance off.
        if self._answers(name):
            logger.warning("Another instance is already listening; not taking over its socket")
            return

        self._server = QLocalServer(self)
        # Only this user may connect.
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._on_new_connection)
        if not self._server.listen(name):
            # Stale socket from a crash — remove and retry once
            logger.warning("Local server listen failed, removing stale socket and retrying")
            QLocalServer.removeServer(name)
            if not self._server.listen(name):
                logger.error(
                    "Failed to start single-instance server: %s",
                    self._server.errorString(),
                )

    def _on_new_connection(self) -> None:
        """Handle incoming connection from a new instance."""
        if self._server is None:
            return
        client = self._server.nextPendingConnection()
        if client is None:
            return
        if self._read_command(client):
            return
        # Nothing has arrived yet. Wait for it through the event loop: a
        # blocking read here would freeze the window for as long as a client
        # chose to stay silent.
        client.readyRead.connect(lambda: self._read_command(client))
        client.disconnected.connect(client.deleteLater)
        timeout = QTimer(client)
        timeout.setSingleShot(True)
        timeout.timeout.connect(client.abort)
        timeout.start(_CLIENT_TIMEOUT_MS)

    def _read_command(self, client: QLocalSocket) -> bool:
        """Act on what a client has sent. False if it has sent nothing yet."""
        raw = client.readAll().data()
        data = bytes(raw).decode("utf-8", errors="replace")
        if not data:
            return False
        client.close()
        client.deleteLater()
        if data.strip() == "raise":
            logger.info("Received raise request from another instance")
            self.raise_requested.emit()
        return True

    def cleanup(self) -> None:
        """Close the server."""
        if self._server:
            self._server.close()
            self._server = None
