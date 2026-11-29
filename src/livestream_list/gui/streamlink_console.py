"""Console window for displaying streamlink/yt-dlp output."""

import subprocess
import threading
from collections import deque
from typing import Any

from PySide6.QtCore import QTimer, Signal
from PySide6.QtGui import QCloseEvent, QFont
from PySide6.QtWidgets import QMainWindow, QPlainTextEdit, QWidget

# Lines kept by the console, and by a reader nobody is showing.
MAX_CONSOLE_LINES = 5000

# How often an open console window collects new output from its reader.
POLL_INTERVAL_MS = 100


class ProcessOutputReader:
    """Reads a process's piped output on a daemon thread until it exits.

    The read blocks for as long as the stream plays, so nothing may ever wait
    for this thread: a console window that waited froze the app for seconds
    when closed, and one that owned the thread as a QThread aborted the whole
    process on quit ("QThread: Destroyed while thread is still running"). A
    plain daemon thread has no owner to destroy it and never holds up exit.

    It touches no Qt object. Lines pile up in a bounded buffer that a console
    window on the GUI thread empties with `take_lines`; with no window the
    oldest lines fall off the end. Either way the pipe keeps being drained,
    which matters as much as showing it: once a pipe nobody reads fills up,
    streamlink blocks on write and playback stalls.
    """

    def __init__(self, process: subprocess.Popen[Any]) -> None:
        self._process = process
        self._lines: deque[str] = deque(maxlen=MAX_CONSOLE_LINES)
        self._exit_code: int | None = None
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="streamlink-console-reader"
        )

    def start(self) -> None:
        self._thread.start()

    @property
    def exit_code(self) -> int | None:
        """The process's exit code, or None while output may still arrive."""
        return self._exit_code

    def take_lines(self) -> list[str]:
        """Remove and return the lines read since the last call."""
        lines = []
        while True:
            try:
                lines.append(self._lines.popleft())
            except IndexError:
                return lines

    def _run(self) -> None:
        try:
            if self._process.stdout is not None:
                for line in self._process.stdout:
                    if isinstance(line, bytes):
                        line = line.decode("utf-8", errors="replace")
                    self._lines.append(line.rstrip("\n\r"))
        except (ValueError, OSError):
            pass  # Pipe closed
        # Set last: a reader that sees an exit code has seen every line.
        self._exit_code = self._process.wait()


class StreamlinkConsoleWindow(QMainWindow):
    """Window displaying streamlink/yt-dlp console output for a stream."""

    closed = Signal(object)  # this window, once it has accepted a close

    def __init__(
        self,
        channel_name: str,
        reader: ProcessOutputReader,
        auto_close: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        # Not "Streamlink": for YouTube and Chaturbate the default is to run
        # the player directly, and this window shows its output just the same.
        self.setWindowTitle(f"Player output — {channel_name}")
        self.resize(600, 400)
        self._auto_close = auto_close
        self._has_unrecognized_args = False
        self._reader = reader

        self._text = QPlainTextEdit()
        self._text.setReadOnly(True)
        self._text.setFont(QFont("monospace", 9))
        self._text.setMaximumBlockCount(MAX_CONSOLE_LINES)
        self.setCentralWidget(self._text)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll_reader)
        self._poll_timer.start()

    def _poll_reader(self) -> None:
        """Show what the reader has collected, and notice the process ending."""
        # Read the exit code before the lines: the reader sets it only after
        # the last line, so lines taken afterwards are guaranteed complete.
        exit_code = self._reader.exit_code
        for line in self._reader.take_lines():
            self._append_line(line)
        if exit_code is not None:
            self._poll_timer.stop()
            self._on_exit(exit_code)

    def _append_line(self, line: str) -> None:
        self._text.appendPlainText(line)
        if "error: unrecognized arguments:" in line:
            self._has_unrecognized_args = True

    def _on_exit(self, exit_code: int) -> None:
        if exit_code == 0:
            self._text.appendPlainText("\n--- Playback ended ---")
        else:
            # Say it in words: this line is what tells the user that the
            # messages above are worth reading, and why the window is still here.
            self._text.appendPlainText(
                f"\n--- Playback stopped with an error (exit code {exit_code}) ---\n"
                "The messages above say what went wrong. "
                "This window stays open until you close it."
            )
        if self._has_unrecognized_args and exit_code == 2:
            self._text.appendPlainText(
                "\n⚠ Your version of streamlink does not support one or more of the "
                "arguments above. Please update streamlink to the latest version, or "
                "remove the unsupported argument(s) from Preferences > Playback > "
                "Streamlink Arguments."
            )
            self._auto_close = False
            self.show()
            self.raise_()
            return
        # Only a clean exit closes the console by itself. After a failure
        # (offline channel, bad URL, player missing) the output is the only
        # explanation the user gets, so it stays up until they close it.
        if self._auto_close and exit_code == 0:
            self.close()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        # Never wait for the reader here: it is blocked on the pipe for as
        # long as the stream plays. It carries on draining without a window.
        self._poll_timer.stop()
        super().closeEvent(event)
        self.closed.emit(self)
