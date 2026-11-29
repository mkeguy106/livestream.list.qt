"""Tests for the streamlink console: the output reader and the window."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import subprocess
import sys
import time

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from livestream_list.gui.streamlink_console import (
    MAX_CONSOLE_LINES,
    ProcessOutputReader,
    StreamlinkConsoleWindow,
)


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        app.shutdown()
        app = None
    return app or QApplication([])


def _python(code: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )


def _wait_for_exit(reader: ProcessOutputReader, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while reader.exit_code is None:
        assert time.monotonic() < deadline, "reader never saw the process exit"
        time.sleep(0.01)


class FakeReader:
    """Stands in for ProcessOutputReader: hands out lines, then an exit code."""

    def __init__(self, lines: list[str] | None = None, exit_code: int | None = None):
        self.lines = list(lines or [])
        self.exit_code = exit_code

    def take_lines(self) -> list[str]:
        lines, self.lines = self.lines, []
        return lines


# --- reader -------------------------------------------------------------------


def test_reader_collects_output_and_the_exit_code():
    process = _python("import sys; print('one'); print('two'); sys.exit(3)")
    reader = ProcessOutputReader(process)
    reader.start()

    _wait_for_exit(reader)

    assert reader.exit_code == 3
    assert reader.take_lines() == ["one", "two"]
    assert reader.take_lines() == []


def test_reader_keeps_draining_a_chatty_process_nobody_is_watching():
    # Far more than a pipe holds (~64 KiB). With nobody reading, the process
    # would block on write forever; that is how playback used to stall for
    # streams launched without a console window.
    lines = MAX_CONSOLE_LINES * 4
    process = _python(f"for i in range({lines}): print('x' * 60, i)")
    reader = ProcessOutputReader(process)
    reader.start()

    _wait_for_exit(reader)

    assert reader.exit_code == 0
    kept = reader.take_lines()
    assert len(kept) == MAX_CONSOLE_LINES
    assert kept[-1].endswith(f" {lines - 1}")


def test_reader_decodes_undecodable_bytes_instead_of_dying():
    process = _python("import sys; sys.stdout.buffer.write(b'caf\\xff\\n')")
    reader = ProcessOutputReader(process)
    reader.start()

    _wait_for_exit(reader)

    assert reader.take_lines() == ["caf�"]


# --- window ---------------------------------------------------------------------


def test_closing_the_console_does_not_wait_for_a_running_stream(qapp):
    # closeEvent used to wait two seconds for the reader, which is blocked
    # on the pipe for as long as the stream plays: a two-second freeze of the
    # whole app every time a console was closed.
    process = _python("import time; time.sleep(30)")
    try:
        reader = ProcessOutputReader(process)
        reader.start()
        window = StreamlinkConsoleWindow("chan", reader)
        window.show()
        closed = []
        window.closed.connect(closed.append)

        started = time.monotonic()
        window.close()
        elapsed = time.monotonic() - started

        assert elapsed < 0.5
        assert closed == [window]
        assert reader.exit_code is None  # still reading, and nobody minds
    finally:
        process.kill()
        process.wait()


def test_console_shows_output_then_the_exit_line(qapp):
    reader = FakeReader(["first", "second"])
    window = StreamlinkConsoleWindow("chan", reader)

    window._poll_reader()
    reader.lines = ["last"]
    reader.exit_code = 0
    window._poll_reader()

    text = window._text.toPlainText()
    assert text.index("first") < text.index("second") < text.index("last")
    assert "Playback ended" in text
    assert "error" not in text
    assert not window._poll_timer.isActive()


def test_console_title_does_not_claim_everything_is_streamlink(qapp):
    # YouTube and Chaturbate launch the player directly by default; the same
    # window shows its output.
    window = StreamlinkConsoleWindow("Somebody", FakeReader())

    assert window.windowTitle() == "Player output — Somebody"


def test_auto_close_closes_the_console_after_a_clean_exit(qapp):
    window = StreamlinkConsoleWindow("chan", FakeReader(exit_code=0), auto_close=True)
    window.show()

    window._poll_reader()

    assert not window.isVisible()


def test_auto_close_leaves_a_failed_launch_on_screen(qapp):
    # Auto-close is the default once the console is on. Closing on any exit
    # meant that playing an offline channel flashed the console and took the
    # error message away with it.
    reader = FakeReader(["error: No playable streams found on this URL"], exit_code=1)
    window = StreamlinkConsoleWindow("chan", reader, auto_close=True)
    window.show()

    window._poll_reader()

    assert window.isVisible()
    text = window._text.toPlainText()
    assert "No playable streams" in text
    # ...and a line in plain words says that it failed, and with what code
    assert "Playback stopped with an error (exit code 1)" in text
    assert text.index("No playable streams") < text.index("Playback stopped")
    window.close()


def test_unrecognized_arguments_still_get_their_explanation(qapp):
    reader = FakeReader(["streamlink: error: unrecognized arguments: --nope"], exit_code=2)
    window = StreamlinkConsoleWindow("chan", reader, auto_close=True)
    window.show()

    window._poll_reader()

    assert window.isVisible()
    assert "does not support one or more" in window._text.toPlainText()
    window.close()
