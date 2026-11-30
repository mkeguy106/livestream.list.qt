"""Notifications: shown exactly once, never silently dropped, never trusting stream text."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable
from typing import Any

import pytest

from livestream_list.core.models import Channel, Livestream, StreamPlatform
from livestream_list.core.settings import NotificationSettings
from livestream_list.notifications import notifier as notifier_module
from livestream_list.notifications.notifier import Notifier

REAL_SPAWN = asyncio.create_subprocess_exec


class FakeDesktopNotifier:
    """Stands in for desktop_notifier.DesktopNotifier; nothing reaches the desktop."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.error: Exception | None = None
        self.block: threading.Event | None = None

    async def send(self, **kwargs: Any) -> str:
        if self.block is not None:
            while not self.block.is_set():
                await asyncio.sleep(0.01)
        if self.error:
            raise self.error
        self.sent.append(kwargs)
        return "id"


class FakeNotifySend:
    """Stands in for running notify-send; records the command lines."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.returncode = 0
        self.hang = False

    async def spawn(self, *cmd: str, **kwargs: Any) -> Any:
        self.commands.append(list(cmd))
        outer = self

        class Process:
            returncode = outer.returncode

            async def communicate(self) -> tuple[bytes, bytes]:
                if outer.hang:
                    await asyncio.sleep(3600)
                return b"", b"some error" if outer.returncode else b""

        return Process()


class Rig:
    def __init__(self, notifier: Notifier, send: FakeNotifySend, dbus: FakeDesktopNotifier) -> None:
        self.notifier = notifier
        self.notify_send = send
        self.dbus = dbus
        self.sounds: list[str | None] = []
        self.mention_sounds = 0

    def wait(self) -> bool | None:
        """Wait for the last notification handed over; None if nothing was."""
        future = self.notifier._last_delivery
        return None if future is None else future.result(timeout=10)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Rig]:
    """Build a Notifier wired to fakes. No real notification, process or sound."""

    def make(
        *,
        notify_send: bool = True,
        dbus: bool = True,
        flatpak: bool = False,
        on_open_stream: Callable[[Livestream], None] | None = None,
        **settings: Any,
    ) -> Rig:
        send = FakeNotifySend()
        fake_dbus = FakeDesktopNotifier()
        monkeypatch.setattr(notifier_module, "IS_FLATPAK", flatpak)
        monkeypatch.setattr(notifier_module, "IS_WINDOWS", False)
        monkeypatch.setattr(
            notifier_module,
            "host_command",
            lambda cmd: ["flatpak-spawn", "--host", *cmd] if flatpak else cmd,
        )
        monkeypatch.setattr(
            notifier_module.shutil,
            "which",
            lambda name, *a, **k: (
                f"/usr/bin/{name}" if notify_send and name == "notify-send" else None
            ),
        )
        monkeypatch.setattr(notifier_module.asyncio, "create_subprocess_exec", send.spawn)

        def no_real_process(cmd: Any, **kwargs: Any) -> None:
            raise AssertionError(f"a test tried to run {cmd!r}")

        # Belt and braces: the notifier module cannot start any process
        # directly (a real notify-send or sound player), whatever it tries.
        monkeypatch.setattr(
            notifier_module,
            "subprocess",
            types.SimpleNamespace(
                Popen=no_real_process,
                run=no_real_process,
                DEVNULL=subprocess.DEVNULL,
                PIPE=subprocess.PIPE,
            ),
        )
        notifier = Notifier(NotificationSettings(**settings), on_open_stream=on_open_stream)
        notifier._notifier = fake_dbus if dbus else None
        built = Rig(notifier, send, fake_dbus)
        monkeypatch.setattr(notifier, "_play_sound", lambda path=None: built.sounds.append(path))

        def mention_sound() -> None:
            built.mention_sounds += 1

        monkeypatch.setattr(notifier, "_play_mention_sound", mention_sound)
        return built

    return make


def _stream(name: str = "Streamer", title: str = "Hello", game: str | None = "Chess") -> Livestream:
    stream = Livestream(
        channel=Channel(channel_id="streamer", platform=StreamPlatform.TWITCH, display_name=name)
    )
    stream.live = True
    stream.title = title
    stream.game = game
    return stream


# --- finding 11 / security 12: the notify-send command line ----------------------------------


def test_title_and_body_follow_a_double_dash(rig: Callable[..., Rig]) -> None:
    r = rig(urgency="critical", timeout_seconds=5)

    cmd = r.notifier._notify_send_command("-Foo- is live!", "--- CHILL STREAM ---")

    assert cmd[0] == "notify-send"
    separator = cmd.index("--")
    assert cmd[separator + 1 :] == ["-Foo- is live!", "--- CHILL STREAM ---"]
    options = cmd[1:separator]
    assert "--app-name=Livestream List (Qt)" in options
    assert options[options.index("--urgency") + 1] == "critical"
    assert options[options.index("--expire-time") + 1] == "5000"
    assert all(option.startswith("--") or option in ("critical", "5000") for option in options)


def test_body_markup_is_escaped_and_the_title_is_left_alone(rig: Callable[..., Rig]) -> None:
    r = rig()

    cmd = r.notifier._notify_send_command("Tom & Jerry <live>", '<a href="http://evil">x</a> & <b>')

    assert cmd[-2] == "Tom & Jerry <live>"  # the summary is plain text by specification
    assert cmd[-1] == '&lt;a href="http://evil"&gt;x&lt;/a&gt; &amp; &lt;b&gt;'


def test_flatpak_runs_notify_send_on_the_host(rig: Callable[..., Rig]) -> None:
    r = rig(flatpak=True)

    cmd = r.notifier._notify_send_command("t", "b")

    assert cmd[:3] == ["flatpak-spawn", "--host", "notify-send"]
    assert cmd[-3:] == ["--", "t", "b"]


def test_a_mention_cannot_inject_a_link(rig: Callable[..., Rig]) -> None:
    r = rig()

    r.notifier.send_mention_notification_sync(
        "Chan", "evil", '@you <a href="https://phish.example">click</a>'
    )

    assert r.wait() is True
    (cmd,) = r.notify_send.commands
    assert "<a" not in cmd[-1]
    assert cmd[-1].startswith("evil: @you &lt;a href=")


def test_a_dash_leading_stream_is_still_announced(rig: Callable[..., Rig]) -> None:
    r = rig()

    r.notifier.send_notification_sync(_stream(name="-Foo-", title="--- CHILL ---", game=None))

    assert r.wait() is True
    (cmd,) = r.notify_send.commands
    assert cmd[-3:] == ["--", "-Foo- is live!", "--- CHILL ---"]


# --- finding 5: which backend shows it, and never twice ----------------------------------------


def test_notify_send_is_used_alone_when_it_works(rig: Callable[..., Rig]) -> None:
    r = rig()

    r.notifier.send_notification_sync(_stream())

    assert r.wait() is True
    assert len(r.notify_send.commands) == 1
    assert r.dbus.sent == []


def test_without_notify_send_the_library_backend_shows_it(rig: Callable[..., Rig]) -> None:
    """This is every Windows install, and Linux hosts without libnotify's tool."""
    r = rig(notify_send=False, sound_enabled=True)

    r.notifier.send_notification_sync(_stream(title="a <b> & c"))

    assert r.wait() is True
    assert r.notify_send.commands == []
    (sent,) = r.dbus.sent
    assert sent["title"] == "Streamer is live!"
    if sys.platform.startswith("linux"):
        assert sent["message"] == "Playing: Chess\na &lt;b&gt; &amp; c"
    assert r.sounds == [None]
    assert len(r.notifier.notification_log) == 1


def test_no_backend_at_all_is_logged_and_sound_and_log_still_happen(
    rig: Callable[..., Rig], caplog: pytest.LogCaptureFixture
) -> None:
    r = rig(notify_send=False, dbus=False, sound_enabled=True)

    with caplog.at_level(logging.WARNING):
        r.notifier.send_notification_sync(_stream())

    assert r.wait() is None
    assert any("Streamer is live!" in rec.getMessage() for rec in caplog.records)
    assert r.sounds == [None]
    assert len(r.notifier.notification_log) == 1
    assert r.notifier.backend_name == "None"


def test_a_failing_notify_send_falls_back_once_and_is_then_skipped(
    rig: Callable[..., Rig],
) -> None:
    """In Flatpak notify-send may simply not exist on the host."""
    r = rig(flatpak=True)
    r.notify_send.returncode = 127

    r.notifier.send_notification_sync(_stream())
    assert r.wait() is True
    assert len(r.notify_send.commands) == 1
    assert len(r.dbus.sent) == 1

    r.notifier.send_raid_notification_sync("Chan", "Raider", 1234)
    assert r.wait() is True
    assert len(r.notify_send.commands) == 1  # not tried again
    assert len(r.dbus.sent) == 2
    assert r.dbus.sent[1]["message"] == "Raider raided with 1,234 viewers"


def test_a_notify_send_that_hangs_is_not_followed_by_a_second_notification(
    rig: Callable[..., Rig], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """It may still appear; showing it another way too would notify twice."""
    monkeypatch.setattr(notifier_module, "_TRANSPORT_TIMEOUT", 0.05)
    r = rig()
    r.notify_send.hang = True

    with caplog.at_level(logging.WARNING):
        r.notifier.send_notification_sync(_stream())
        assert r.wait() is False

    assert r.dbus.sent == []
    assert any("timed out" in rec.getMessage() for rec in caplog.records)


def test_a_backend_error_is_logged_not_raised(
    rig: Callable[..., Rig], caplog: pytest.LogCaptureFixture
) -> None:
    r = rig(notify_send=False)
    r.dbus.error = RuntimeError("no notification daemon")

    with caplog.at_level(logging.WARNING):
        r.notifier.send_notification_sync(_stream())
        assert r.wait() is False

    assert any("could not be shown" in rec.getMessage() for rec in caplog.records)


def test_sending_does_not_wait_for_the_notification(rig: Callable[..., Rig]) -> None:
    """Notifications are sent from the GUI thread."""
    r = rig(notify_send=False)
    r.dbus.block = threading.Event()

    started = time.monotonic()
    r.notifier.send_notification_sync(_stream())
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert r.dbus.sent == []
    r.dbus.block.set()
    assert r.wait() is True
    assert len(r.dbus.sent) == 1


def test_the_backend_preference_is_honoured(rig: Callable[..., Rig]) -> None:
    r = rig(backend="dbus")
    r.notifier.send_notification_sync(_stream())
    assert r.wait() is True
    assert r.notify_send.commands == []
    assert len(r.dbus.sent) == 1
    assert r.notifier.backend_name == "D-Bus (desktop-notifier)"

    r = rig(backend="notify-send")
    r.notify_send.returncode = 1
    r.notifier.send_notification_sync(_stream())
    assert r.wait() is False  # the user chose notify-send; nothing else is tried
    assert len(r.notify_send.commands) == 1
    assert r.dbus.sent == []


def test_changing_the_preference_takes_effect_without_a_restart(rig: Callable[..., Rig]) -> None:
    """Preferences assigns settings.backend directly; nothing tells the notifier."""
    r = rig()
    assert r.notifier.backend_name == "notify-send"

    r.notifier.settings.backend = "dbus"
    r.notifier.send_notification_sync(_stream())

    assert r.wait() is True
    assert r.notify_send.commands == []
    assert len(r.dbus.sent) == 1


def test_the_watch_button_opens_the_stream(rig: Callable[..., Rig]) -> None:
    opened: list[Livestream] = []
    r = rig(notify_send=False, on_open_stream=opened.append)
    stream = _stream()

    r.notifier.send_notification_sync(stream)
    assert r.wait() is True
    (button,) = r.dbus.sent[0]["buttons"]
    button.on_pressed()

    assert opened == [stream]


def test_filters_still_apply(rig: Callable[..., Rig]) -> None:
    r = rig(enabled=False)
    r.notifier.send_notification_sync(_stream())
    assert r.wait() is None

    r = rig(excluded_channels=["twitch:streamer"])
    r.notifier.send_notification_sync(_stream())
    assert r.wait() is None

    r = rig(platform_filter=["kick"])
    r.notifier.send_notification_sync(_stream())
    assert r.wait() is None

    r = rig(enabled=False, platform_filter=[])
    r.notifier.send_notification_sync(_stream(), is_test=True)
    assert r.wait() is True
    assert r.sounds == [None]  # a test always makes its sound
    assert r.notifier.notification_log == []


def test_mention_notifications_play_their_own_sound(rig: Callable[..., Rig]) -> None:
    r = rig(notify_send=False, dbus=False)

    r.notifier.send_mention_notification_sync("Chan", "someone", "hi @you")
    r.notifier.test_mention_notification_sync()

    assert r.mention_sounds == 2


def test_notify_send_exit_status_is_what_counts(
    rig: Callable[..., Rig], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run a real process in place of notify-send, to cover the subprocess plumbing."""
    r = rig(dbus=False)
    # The real spawner again, but only ever handed this harmless command.
    monkeypatch.setattr(notifier_module.asyncio, "create_subprocess_exec", REAL_SPAWN)
    for code, expected in ((0, True), (1, False)):
        monkeypatch.setattr(
            r.notifier,
            "_notify_send_command",
            lambda title, body, code=code: [sys.executable, "-c", f"import sys; sys.exit({code})"],
        )
        r.notifier.send_notification_sync(_stream(), is_test=True)
        assert r.wait() is expected
