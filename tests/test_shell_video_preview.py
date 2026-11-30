"""Tests for the hover preview's URL resolver.

The resolver runs streamlink or yt-dlp; here `host_command` is replaced so it
runs a small Python script instead, with the real arguments still on its
command line.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import logging
import sys
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtWidgets import QApplication, QWidget

# QtMultimedia is not usable everywhere the tests run: the module can be
# absent, or present but missing a system library (libpulse on a bare CI
# runner), which is an ImportError rather than a missing module.
video_preview = pytest.importorskip(
    "livestream_list.gui.stream_list.video_preview", exc_type=ImportError
)

from livestream_list.core.models import Channel, Livestream, StreamPlatform  # noqa: E402
from livestream_list.core.settings import Settings  # noqa: E402

TOKEN = "FAKE_SESSION_TOKEN_abc123"
SLEEP = "import time; time.sleep(30)"


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        app.shutdown()
        app = None
    return app or QApplication([])


def _run_instead(monkeypatch, streamlink: str, ytdlp: str = "raise SystemExit(1)") -> None:
    """Make the resolver run these Python snippets in place of the two tools."""

    def fake_host_command(args: list[str]) -> list[str]:
        code = streamlink if args[0] == "streamlink" else ytdlp
        return [sys.executable, "-c", code, *args[1:]]

    monkeypatch.setattr(video_preview, "host_command", fake_host_command)


def _pump_until(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never became true"
        QApplication.processEvents()
        time.sleep(0.01)


def test_twitch_token_is_never_logged_when_the_resolver_times_out(qapp, monkeypatch, caplog):
    # The timeout used to be logged with the exception text, which quotes the
    # whole command line: "--twitch-api-header Authorization=OAuth <token>".
    # That token is a full twitch.tv web session, and users paste logs into
    # bug reports.
    _run_instead(monkeypatch, streamlink=SLEEP)
    monkeypatch.setattr(video_preview, "RESOLVE_TIMEOUT_S", 0.3, raising=False)
    resolver = video_preview.PreviewUrlResolver(
        "twitch:chan", "https://twitch.tv/chan", twitch_token=TOKEN
    )

    with caplog.at_level(logging.DEBUG):
        assert resolver._try_streamlink() is None

    assert "streamlink" in caplog.text  # the failure is still reported
    assert TOKEN not in caplog.text


def test_twitch_token_is_never_logged_when_the_tool_is_missing(qapp, monkeypatch, caplog):
    monkeypatch.setattr(
        video_preview, "host_command", lambda args: ["/nonexistent/streamlink", *args[1:]]
    )
    resolver = video_preview.PreviewUrlResolver(
        "twitch:chan", "https://twitch.tv/chan", twitch_token=TOKEN
    )

    with caplog.at_level(logging.DEBUG):
        assert resolver._try_streamlink() is None

    assert TOKEN not in caplog.text


def test_resolver_reports_the_first_line_of_output(qapp, monkeypatch):
    _run_instead(monkeypatch, streamlink="print('https://cdn.example/a.m3u8'); print('junk')")
    results = []
    resolver = video_preview.PreviewUrlResolver(
        "twitch:chan",
        "https://twitch.tv/chan",
        request_id=7,
        on_done=lambda *args: results.append(args),
    )

    resolver.start()
    _pump_until(lambda: results)

    assert results == [(7, "twitch:chan", "https://cdn.example/a.m3u8")]


def test_resolver_falls_back_to_ytdlp_and_reports_failure_as_empty(qapp, monkeypatch):
    _run_instead(monkeypatch, streamlink="raise SystemExit(1)", ytdlp="raise SystemExit(1)")
    results = []
    resolver = video_preview.PreviewUrlResolver(
        "kick:chan", "https://kick.com/chan", request_id=1, on_done=lambda *a: results.append(a)
    )

    resolver.start()
    _pump_until(lambda: results)

    assert results == [(1, "kick:chan", "")]


def test_cancel_returns_at_once_kills_the_tool_and_reports_nothing(qapp, monkeypatch):
    # The GUI thread used to wait up to a second for a resolver it had just
    # replaced, and two on quit, after which the still-running QThread was
    # destroyed and the process aborted.
    _run_instead(monkeypatch, streamlink=SLEEP, ytdlp=SLEEP)
    results = []
    resolver = video_preview.PreviewUrlResolver(
        "twitch:chan", "https://twitch.tv/chan", on_done=lambda *a: results.append(a)
    )
    resolver.start()
    _pump_until(lambda: resolver._process is not None)

    started = time.monotonic()
    resolver.cancel()
    elapsed = time.monotonic() - started

    assert elapsed < 0.2
    _pump_until(lambda: not resolver.is_alive(), timeout=3.0)
    assert results == []


def _controller(qapp) -> tuple[object, QWidget]:
    settings = Settings()
    settings.streamlink.preview_on_hover = True
    launcher = SimpleNamespace(is_playing=lambda key: False)
    owner = QWidget()
    return video_preview.VideoPreviewController(settings, launcher, owner, parent=owner), owner


def _live(name: str) -> Livestream:
    channel = Channel(channel_id=name, platform=StreamPlatform.KICK, display_name=name)
    return Livestream(channel=channel, live=True)


def test_replacing_and_cleaning_up_a_resolver_never_blocks(qapp, monkeypatch):
    _run_instead(monkeypatch, streamlink=SLEEP, ytdlp=SLEEP)
    controller, _owner = _controller(qapp)

    started = time.monotonic()
    controller._start_resolver("kick:a", _live("a"))
    first = controller._resolver
    controller._start_resolver("kick:b", _live("b"))
    second = controller._resolver
    controller.cleanup()
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert controller._resolver is None
    _pump_until(lambda: not first.is_alive() and not second.is_alive(), timeout=3.0)


def test_result_from_a_replaced_resolver_is_ignored(qapp, monkeypatch):
    controller, _owner = _controller(qapp)
    seen = []
    monkeypatch.setattr(controller, "_on_url_resolved", lambda key, url: seen.append((key, url)))
    monkeypatch.setattr(controller, "_on_url_failed", lambda key: seen.append((key, None)))
    controller._request_id = 5

    controller._on_resolution_done(4, "kick:old", "https://cdn.example/old.m3u8")
    controller._on_resolution_done(4, "kick:old", "")
    assert seen == []

    controller._on_resolution_done(5, "kick:new", "https://cdn.example/new.m3u8")
    assert seen == [("kick:new", "https://cdn.example/new.m3u8")]


def test_dismiss_hides_the_preview_and_drops_the_pending_hover(qapp):
    controller, _owner = _controller(qapp)
    controller._current_key = "kick:a"
    controller._pending_livestream = _live("a")
    controller._hover_timer.start()

    controller.dismiss()

    assert controller._current_key is None
    assert controller._pending_livestream is None
    assert not controller._hover_timer.isActive()


def test_loading_label_shows_the_channel_name_literally(qapp):
    owner = QWidget()
    popup = video_preview.VideoPreviewPopup(owner)
    stream = _live("a")
    stream.channel.display_name = "<b>bold</b>"

    popup.show_for_stream(stream, muted=True)
    popup.hide_preview()

    assert popup._loading_label.textFormat() == Qt.TextFormat.PlainText
    assert popup._loading_label.text() == "Loading <b>bold</b>..."
