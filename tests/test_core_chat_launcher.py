"""Opening chat and channel pages in a browser never blocks the caller."""

from __future__ import annotations

import threading
import webbrowser
from typing import Any

import pytest

from livestream_list.core import chat as chat_module
from livestream_list.core import urls as urls_module
from livestream_list.core.chat import ChatLauncher
from livestream_list.core.models import StreamPlatform
from livestream_list.core.settings import ChatSettings


class Recorder:
    def __init__(self) -> None:
        self.opened: list[str] = []
        self.spawned: list[list[str]] = []
        self.host_lookups: list[list[str]] = []

    def open_url(self, url: str) -> bool:
        self.opened.append(url)
        return True

    def popen(self, cmd: list[str], **kwargs: Any) -> object:
        self.spawned.append(list(cmd))
        return object()


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    """Nothing here may start a real browser or process."""
    recorder = Recorder()

    def no_real_browser(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("a test tried to open a real browser")

    # Belt and braces: whatever the code under test does, no tab opens.
    monkeypatch.setattr(webbrowser, "open", no_real_browser)
    monkeypatch.setattr(webbrowser, "open_new", no_real_browser)
    monkeypatch.setattr(urls_module, "_open", no_real_browser)
    monkeypatch.setattr(chat_module, "open_url", recorder.open_url)
    monkeypatch.setattr(chat_module.subprocess, "Popen", recorder.popen)
    monkeypatch.setattr(chat_module, "IS_FLATPAK", False)
    monkeypatch.setattr(chat_module, "host_command", lambda cmd: cmd)
    monkeypatch.setattr(chat_module.shutil, "which", lambda name: None)
    return recorder


def _flatpak(monkeypatch: pytest.MonkeyPatch, rec: Recorder, installed: set[str]) -> None:
    monkeypatch.setattr(chat_module, "IS_FLATPAK", True)
    monkeypatch.setattr(chat_module, "host_command", lambda cmd: ["flatpak-spawn", "--host", *cmd])

    def run(cmd: list[str], **kwargs: Any) -> Any:
        rec.host_lookups.append(cmd)

        class Result:
            returncode = 0 if cmd[-1] in installed else 1
            stdout = f"/usr/bin/{cmd[-1]}\n" if cmd[-1] in installed else ""

        return Result()

    monkeypatch.setattr(chat_module.subprocess, "run", run)


def _join_browser_threads() -> None:
    for thread in threading.enumerate():
        if thread.name == "open-browser":
            thread.join(5)


@pytest.mark.parametrize("new_window", [True, False])
def test_default_browser_goes_through_the_shared_opener(rec: Recorder, new_window: bool) -> None:
    launcher = ChatLauncher(ChatSettings(browser="default", new_window=new_window))

    assert launcher.open_chat("SomeOne", StreamPlatform.TWITCH) is True
    assert launcher.open_channel("SomeOne", StreamPlatform.KICK) is True

    assert rec.opened == ["https://www.twitch.tv/popout/someone/chat", "https://kick.com/someone"]
    assert rec.spawned == []


def test_flatpak_default_browser_is_the_system_default(
    rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It used to hunt for Firefox or Chrome on the host and ignore the user's default."""
    _flatpak(monkeypatch, rec, installed={"firefox", "google-chrome"})
    launcher = ChatLauncher(ChatSettings(browser="default", new_window=True))

    assert launcher.open_channel("someone", StreamPlatform.TWITCH) is True
    _join_browser_threads()

    assert rec.opened == ["https://twitch.tv/someone"]
    assert rec.spawned == []
    assert rec.host_lookups == []


def test_named_browser_is_launched_directly(rec: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        chat_module.shutil, "which", lambda name: "/usr/bin/firefox" if name == "firefox" else None
    )
    launcher = ChatLauncher(ChatSettings(browser="firefox", new_window=True))

    assert launcher.open_channel("someone", StreamPlatform.TWITCH) is True

    assert rec.spawned == [["/usr/bin/firefox", "--new-window", "https://twitch.tv/someone"]]
    assert rec.opened == []


def test_named_browser_that_is_not_installed_falls_back_to_the_default(rec: Recorder) -> None:
    launcher = ChatLauncher(ChatSettings(browser="chrome", new_window=False))

    assert launcher.open_channel("someone", StreamPlatform.TWITCH) is True

    assert rec.spawned == []
    assert rec.opened == ["https://twitch.tv/someone"]


def test_flatpak_named_browser_lookup_does_not_block_the_caller(
    rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each lookup is a flatpak-spawn round trip with a 5 s timeout."""
    _flatpak(monkeypatch, rec, installed={"chromium-browser"})
    release = threading.Event()
    real_find = ChatLauncher._find_browser_executable

    def slow_find(self: ChatLauncher, browser: str) -> str | None:
        assert release.wait(5)
        return real_find(self, browser)

    monkeypatch.setattr(ChatLauncher, "_find_browser_executable", slow_find)
    launcher = ChatLauncher(ChatSettings(browser="chromium", new_window=False))

    assert launcher.open_channel("someone", StreamPlatform.TWITCH) is True
    assert rec.spawned == []  # returned while the lookup is still pending

    release.set()
    _join_browser_threads()
    assert rec.spawned == [
        ["flatpak-spawn", "--host", "chromium-browser", "https://twitch.tv/someone"]
    ]


@pytest.mark.parametrize("channel", ["some one", "a\nb", "x --incognito"])
def test_a_channel_name_cannot_smuggle_browser_arguments(
    rec: Recorder, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    monkeypatch.setattr(chat_module.shutil, "which", lambda name: f"/usr/bin/{name}")
    launcher = ChatLauncher(ChatSettings(browser="firefox"))

    assert launcher.open_channel(channel, StreamPlatform.TWITCH) is False

    assert rec.spawned == []
    assert rec.opened == []


def test_disabled_chat_opens_nothing(rec: Recorder) -> None:
    launcher = ChatLauncher(ChatSettings(enabled=False))

    assert launcher.open_chat("someone", StreamPlatform.TWITCH) is False
    assert rec.opened == []
