"""The single-instance socket: private to the user, never blocking, never hijacked."""

from __future__ import annotations

import os
import socket
import stat
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtNetwork import QLocalSocket  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from livestream_list.core import single_instance  # noqa: E402
from livestream_list.core.single_instance import (  # noqa: E402
    SOCKET_NAME,
    SingleInstanceGuard,
    socket_name,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Unix socket behaviour")


@pytest.fixture(scope="module")
def app() -> QCoreApplication:
    # A full QApplication, so that widget tests running later in the same
    # process do not find a lesser application object already in place.
    return QApplication.instance() or QApplication([])


@pytest.fixture
def runtime_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private runtime directory; the real one (and a running app) is never touched."""
    # Kept short: a Unix socket path has to fit in about 100 bytes.
    runtime = (
        Path(os.environ.get("TMPDIR", "/tmp")) / f"llqt-test-{os.getpid()}-{tmp_path.name[-6:]}"
    )
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    yield runtime
    for leftover in runtime.rglob("*"):
        if not leftover.is_dir():
            leftover.unlink()
    for directory in sorted((p for p in runtime.rglob("*") if p.is_dir()), reverse=True):
        directory.rmdir()
    runtime.rmdir()


@pytest.fixture
def guards(app: QCoreApplication) -> Iterator[Callable[[], SingleInstanceGuard]]:
    made: list[SingleInstanceGuard] = []

    def make() -> SingleInstanceGuard:
        guard = SingleInstanceGuard()
        made.append(guard)
        return guard

    yield make
    for guard in made:
        guard.cleanup()


def _pump(app: QCoreApplication, until: Callable[[], bool], timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        if until():
            return True
        time.sleep(0.005)
    return until()


# --- where the socket lives --------------------------------------------------------------------


def test_socket_lives_in_the_users_runtime_directory(runtime_dir: Path) -> None:
    assert socket_name() == str(runtime_dir / SOCKET_NAME)


def test_flatpak_uses_the_directory_all_instances_of_the_app_share(
    runtime_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = runtime_dir / "app" / "app.livestreamlist.LivestreamListQt"
    shared.mkdir(parents=True)
    monkeypatch.setenv("FLATPAK_ID", "app.livestreamlist.LivestreamListQt")

    assert socket_name() == str(shared / SOCKET_NAME)


def test_without_a_runtime_directory_the_name_is_at_least_per_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)

    assert socket_name() == f"{SOCKET_NAME}-{os.getuid()}"


@pytest.mark.parametrize("value", ["relative/dir", "/nonexistent/llqt-no-such-dir", ""])
def test_a_bad_runtime_directory_is_not_used(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", value)

    assert socket_name() == f"{SOCKET_NAME}-{os.getuid()}"


def test_a_runtime_directory_others_can_write_to_is_not_trusted(
    runtime_dir: Path,
) -> None:
    runtime_dir.chmod(0o777)

    assert socket_name() == f"{SOCKET_NAME}-{os.getuid()}"


def test_a_path_too_long_for_a_socket_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep = tmp_path / ("d" * 120)
    deep.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(deep))

    assert socket_name() == f"{SOCKET_NAME}-{os.getuid()}"


# --- behaviour over a real socket --------------------------------------------------------------


def test_second_instance_finds_the_first_and_raises_it(
    app: QCoreApplication, runtime_dir: Path, guards: Callable[[], SingleInstanceGuard]
) -> None:
    first = guards()
    assert first.is_already_running() is False
    first.start_listening()
    raised: list[bool] = []
    first.raise_requested.connect(lambda: raised.append(True))

    assert guards().is_already_running() is True

    assert _pump(app, lambda: bool(raised))
    assert raised == [True]


def test_socket_is_only_accessible_to_the_user(
    runtime_dir: Path, guards: Callable[[], SingleInstanceGuard]
) -> None:
    guards().start_listening()

    mode = stat.S_IMODE((runtime_dir / SOCKET_NAME).stat().st_mode)
    assert mode & (stat.S_IRWXG | stat.S_IRWXO) == 0


def test_a_silent_client_does_not_freeze_the_gui_thread(
    app: QCoreApplication, runtime_dir: Path, guards: Callable[[], SingleInstanceGuard]
) -> None:
    guard = guards()
    guard.start_listening()
    raised: list[bool] = []
    guard.raise_requested.connect(lambda: raised.append(True))
    client = QLocalSocket()
    client.connectToServer(socket_name())
    assert client.waitForConnected(1000)

    started = time.monotonic()
    _pump(app, lambda: False, timeout=0.2)  # delivers newConnection; the client says nothing
    assert time.monotonic() - started < 0.6  # the old blocking read sat here for a full second

    # ...and the connection is still served once it does speak.
    client.write(b"raise")
    client.flush()
    assert _pump(app, lambda: bool(raised))
    client.disconnectFromServer()


def test_client_sockets_are_released(
    app: QCoreApplication, runtime_dir: Path, guards: Callable[[], SingleInstanceGuard]
) -> None:
    guard = guards()
    guard.start_listening()
    raised: list[bool] = []
    guard.raise_requested.connect(lambda: raised.append(True))

    for _ in range(3):
        assert guards().is_already_running() is True
    assert _pump(app, lambda: len(raised) == 3)

    server = guard._server
    assert server is not None
    assert _pump(app, lambda: not server.findChildren(QLocalSocket))


def test_a_client_that_never_speaks_is_dropped(
    app: QCoreApplication,
    runtime_dir: Path,
    guards: Callable[[], SingleInstanceGuard],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(single_instance, "_CLIENT_TIMEOUT_MS", 50)
    guard = guards()
    guard.start_listening()
    client = QLocalSocket()
    client.connectToServer(socket_name())
    assert client.waitForConnected(1000)

    server = guard._server
    assert server is not None
    assert _pump(app, lambda: bool(server.findChildren(QLocalSocket)))
    assert _pump(app, lambda: not server.findChildren(QLocalSocket))


def test_stale_socket_from_a_crash_is_recovered(
    app: QCoreApplication, runtime_dir: Path, guards: Callable[[], SingleInstanceGuard]
) -> None:
    # What a crashed instance leaves behind: a socket file nobody listens on.
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(runtime_dir / SOCKET_NAME))
    stale.close()
    assert (runtime_dir / SOCKET_NAME).exists()

    guard = guards()
    assert guard.is_already_running() is False
    guard.start_listening()

    assert guard._server is not None and guard._server.isListening()
    assert guards().is_already_running() is True


def test_a_live_instance_is_never_pushed_off_its_socket(
    app: QCoreApplication, runtime_dir: Path, guards: Callable[[], SingleInstanceGuard]
) -> None:
    """Two launches racing: the loser must not delete the winner's socket."""
    first = guards()
    first.start_listening()
    raised: list[bool] = []
    first.raise_requested.connect(lambda: raised.append(True))

    second = guards()
    second.start_listening()  # as if its own check had run just before `first` listened

    assert second._server is None or not second._server.isListening()
    assert first._server is not None and first._server.isListening()
    assert guards().is_already_running() is True
    assert _pump(app, lambda: bool(raised))  # and it is `first` that hears it
