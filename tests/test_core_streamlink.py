"""Stream launching: secrets stay out of logs, failures explain themselves, no orphans."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from livestream_list.core import streamlink as sl
from livestream_list.core.chaturbate_relay import ChaturbateRelay, RelayError
from livestream_list.core.models import Channel, LaunchMethod, Livestream, StreamPlatform
from livestream_list.core.settings import StreamlinkSettings
from livestream_list.core.streamlink import StreamlinkLauncher, redact_command

TOKEN = "SECRET_BROWSER_AUTH_TOKEN"


def _stream(
    platform: StreamPlatform = StreamPlatform.TWITCH, cid: str = "somechannel"
) -> Livestream:
    stream = Livestream(channel=Channel(channel_id=cid, platform=platform, display_name="Some One"))
    stream.live = True
    return stream


def _settings(**overrides: Any) -> StreamlinkSettings:
    values: dict[str, Any] = {"player": "", "player_args": "", "additional_args": ""}
    values.update(overrides)
    return StreamlinkSettings(**values)


def _script(code: str) -> list[str]:
    """A command that stands in for streamlink: a Python one-liner."""
    return [sys.executable, "-c", code]


@pytest.fixture
def launchers() -> Iterator[list[StreamlinkLauncher]]:
    """Launchers made by a test; whatever they started is stopped afterwards."""
    made: list[StreamlinkLauncher] = []
    yield made
    for launcher in made:
        launcher.stop_all_streams()


def _launcher(
    made: list[StreamlinkLauncher],
    command: list[str] | None = None,
    token: str = "",
    **settings: Any,
) -> StreamlinkLauncher:
    """A launcher whose "streamlink" is ``command``; preflight is satisfied."""
    launcher = StreamlinkLauncher(_settings(**settings), twitch_auth_token=lambda: token)
    if command is not None:
        real_build = launcher.build_command

        def build(livestream: Livestream, quality: Any = None) -> list[str]:
            # Keep the real argument list (it decides whether a token is sent)
            # but run the stand-in program.
            real_build(livestream, quality)
            return list(command)

        launcher.build_command = build  # type: ignore[method-assign]
        launcher.preflight = lambda livestream: None  # type: ignore[method-assign]
    made.append(launcher)
    return launcher


def _join_watchers(timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in threading.enumerate():
        if thread.name.startswith("streamlink-watch"):
            thread.join(max(0.0, deadline - time.monotonic()))
            assert not thread.is_alive(), "watcher thread did not finish"


# --- redact_command ---------------------------------------------------------------------------


def test_redact_hides_the_twitch_header_value() -> None:
    cmd = ["streamlink", "--twitch-api-header", f"Authorization=OAuth {TOKEN}", "https://t.tv/x"]

    text = redact_command(cmd)

    assert TOKEN not in text
    assert text == "streamlink --twitch-api-header *** https://t.tv/x"


@pytest.mark.parametrize(
    "cmd",
    [
        ["streamlink", f"--twitch-api-header=Authorization=OAuth {TOKEN}", "url", "best"],
        ["streamlink", "--http-header", f"Authorization=Bearer {TOKEN}", "url"],
        ["streamlink", "--http-cookie", f"auth-token={TOKEN}", "url"],
        ["flatpak-spawn", "--host", "streamlink", "--twitch-api-header", f"X=OAuth {TOKEN}", "u"],
        ["mpv", f"--http-header-fields=Authorization: OAuth {TOKEN}", "url"],
        ["mpv", f"https://usher.ttvnw.net/api/channel/hls/x.m3u8?sig={TOKEN}&token={TOKEN}&p=1"],
        ["mpv", f"https://example.com/live?access_token={TOKEN}"],
    ],
)
def test_redact_hides_tokens_wherever_they_ride(cmd: list[str]) -> None:
    assert TOKEN not in redact_command(cmd)


def test_redact_leaves_ordinary_arguments_readable() -> None:
    cmd = [
        "streamlink",
        "--player",
        "mpv",
        "--loglevel",
        "debug",
        "https://youtube.com/watch?v=abc",
    ]

    assert redact_command(cmd) == " ".join(cmd)


def test_redact_keeps_harmless_query_parameters() -> None:
    text = redact_command(["mpv", f"https://h/x.m3u8?p=1&sig={TOKEN}&allow_source=true"])

    assert text == "mpv https://h/x.m3u8?p=1&sig=***&allow_source=true"


# --- the token never reaches a log line -------------------------------------------------------


def test_launch_does_not_log_the_token(
    launchers: list[StreamlinkLauncher], caplog: pytest.LogCaptureFixture
) -> None:
    launcher = StreamlinkLauncher(
        _settings(path=sys.executable, additional_args="-c pass"), twitch_auth_token=lambda: TOKEN
    )
    launchers.append(launcher)

    with caplog.at_level(logging.DEBUG):
        process = launcher.launch(_stream())
        assert process is not None
        process.wait(timeout=10)
        _join_watchers()

    assert any(TOKEN in str(arg) for arg in process.args)  # it was really sent
    assert TOKEN not in caplog.text
    assert "--twitch-api-header ***" in caplog.text


# --- preflight and last_error -----------------------------------------------------------------


def test_preflight_names_missing_streamlink() -> None:
    launcher = StreamlinkLauncher(_settings(path="no-such-streamlink-xyz"))

    message = launcher.preflight(_stream())

    assert message is not None
    assert "no-such-streamlink-xyz" in message
    assert "PATH" in message
    assert "Preferences" in message


def test_preflight_names_missing_player_for_streamlink_launches() -> None:
    launcher = StreamlinkLauncher(_settings(path=sys.executable, player="no-such-player-xyz"))

    message = launcher.preflight(_stream())

    assert message is not None
    assert "no-such-player-xyz" in message
    assert "player" in message.lower()


def test_preflight_checks_only_the_player_for_ytdlp_launches() -> None:
    """The yt-dlp method runs the player directly; streamlink is not involved."""
    settings = _settings(path="no-such-streamlink-xyz", player=sys.executable)
    settings.youtube_launch_method = LaunchMethod.YT_DLP
    launcher = StreamlinkLauncher(settings)

    assert launcher.preflight(_stream(StreamPlatform.YOUTUBE)) is None

    settings.player = "no-such-player-xyz"
    message = launcher.preflight(_stream(StreamPlatform.YOUTUBE))
    assert message is not None
    assert "no-such-player-xyz" in message
    assert "no-such-streamlink-xyz" not in message


def test_preflight_passes_when_everything_is_installed() -> None:
    launcher = StreamlinkLauncher(_settings(path=sys.executable, player=sys.executable))

    assert launcher.preflight(_stream()) is None


def test_preflight_accepts_a_player_setting_that_carries_arguments() -> None:
    """Older streamlink allowed arguments in --player; do not call that "not found"."""
    launcher = StreamlinkLauncher(_settings(path=sys.executable, player=f"{sys.executable} --fs"))

    assert launcher.preflight(_stream()) is None


class _FakeHost:
    """Stands in for ``flatpak-spawn --host``: knows which programs the host has."""

    def __init__(self, installed: set[str]) -> None:
        self.installed = installed
        self.calls: list[list[str]] = []
        self.fail: Exception | None = None

    def run(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if self.fail:
            raise self.fail
        assert cmd[:2] == ["flatpak-spawn", "--host"]
        assert kwargs.get("timeout", 99) <= 5
        names = cmd[cmd.index("sh", 3) + 1 :] if "sh" in cmd[3:] else []
        out = "".join("found\n" if n in self.installed else "missing\n" for n in names)
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")


@pytest.fixture
def flatpak_host(monkeypatch: pytest.MonkeyPatch) -> Callable[[set[str]], _FakeHost]:
    def install(installed: set[str]) -> _FakeHost:
        host = _FakeHost(installed)
        monkeypatch.setattr(sl, "IS_FLATPAK", True)
        monkeypatch.setattr(sl.subprocess, "run", host.run)
        monkeypatch.setattr(sl, "_host_programs_found", {})
        # Nothing inside the sandbox may satisfy a check meant for the host.
        monkeypatch.setattr(sl.shutil, "which", lambda *a, **k: "/app/bin/whatever")
        return host

    return install


def test_preflight_in_flatpak_looks_on_the_host(
    flatpak_host: Callable[[set[str]], _FakeHost],
) -> None:
    host = flatpak_host({"streamlink"})
    launcher = StreamlinkLauncher(_settings(player="mpv"))

    message = launcher.preflight(_stream())

    assert message is not None
    assert '"mpv"' in message
    assert '"streamlink"' not in message
    assert "Flatpak" in message
    assert len(host.calls) == 1  # one host round trip for both programs


def test_preflight_in_flatpak_remembers_what_it_found(
    flatpak_host: Callable[[set[str]], _FakeHost],
) -> None:
    """It is called on the GUI thread, so a repeat must not spawn anything."""
    host = flatpak_host({"streamlink", "mpv"})
    launcher = StreamlinkLauncher(_settings(player="mpv"))

    assert launcher.preflight(_stream()) is None
    assert launcher.preflight(_stream()) is None

    assert len(host.calls) == 1


def test_preflight_in_flatpak_does_not_block_a_launch_it_cannot_check(
    flatpak_host: Callable[[set[str]], _FakeHost],
) -> None:
    host = flatpak_host(set())
    host.fail = subprocess.TimeoutExpired(["flatpak-spawn"], 3)
    launcher = StreamlinkLauncher(_settings(player="mpv"))

    assert launcher.preflight(_stream()) is None


def test_last_error_explains_a_disabled_launcher() -> None:
    launcher = StreamlinkLauncher(_settings(enabled=False))

    assert launcher.launch(_stream()) is None
    assert "disabled" in launcher.last_error


def test_last_error_explains_a_missing_program_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = StreamlinkLauncher(_settings(path="no-such-streamlink-xyz"))
    monkeypatch.setattr(
        sl.subprocess, "Popen", lambda *a, **k: pytest.fail("must not start anything")
    )

    assert launcher.launch(_stream()) is None
    assert "no-such-streamlink-xyz" in launcher.last_error


def test_last_error_reports_a_failed_spawn(launchers: list[StreamlinkLauncher]) -> None:
    launcher = _launcher(launchers, command=["/nonexistent/dir/streamlink"])

    assert launcher.launch(_stream()) is None
    assert "/nonexistent/dir/streamlink" in launcher.last_error


def test_last_error_is_cleared_by_a_launch_that_starts(launchers: list[StreamlinkLauncher]) -> None:
    launcher = _launcher(launchers, command=_script("import time; time.sleep(30)"))
    launcher.last_error = "left over"

    assert launcher.launch(_stream()) is not None
    assert launcher.last_error == ""


def test_failed_preflight_does_not_stop_the_stream_already_playing(
    launchers: list[StreamlinkLauncher],
) -> None:
    launcher = _launcher(launchers, command=_script("import time; time.sleep(30)"))
    first = launcher.launch(_stream())
    assert first is not None

    launcher.preflight = lambda livestream: "Streamlink was not found."  # type: ignore[method-assign]
    assert launcher.launch(_stream()) is None

    assert first.poll() is None
    assert launcher.is_playing(_stream().stream_key)


# --- finding 6: two clicks must not leave an untracked player running --------------------------


def test_two_overlapping_launches_start_one_player(launchers: list[StreamlinkLauncher]) -> None:
    settings = _settings(player=sys.executable)
    settings.youtube_launch_method = LaunchMethod.YT_DLP
    launcher = StreamlinkLauncher(settings)
    launchers.append(launcher)
    stream = _stream(StreamPlatform.YOUTUBE, "@chan")
    resolving = threading.Event()

    def slow_build(livestream: Livestream) -> list[str]:
        resolving.set()
        time.sleep(0.5)  # the real yt-dlp resolve takes 2 to 15 s
        return _script("import time; time.sleep(30)")

    launcher._build_ytdlp_command = slow_build  # type: ignore[method-assign]
    started: list[Any] = []
    first = threading.Thread(target=lambda: started.append(launcher.launch(stream)))
    first.start()
    assert resolving.wait(5)
    started.append(launcher.launch(stream))  # the second click, while the first resolves
    first.join(10)

    processes = [p for p in started if p is not None]
    assert len(processes) == 1
    assert launcher.get_playing_streams() == [stream.stream_key]
    launcher.stop_all_streams()
    assert processes[0].poll() is not None  # quitting the app leaves nothing behind


def test_a_later_launch_still_restarts_the_stream(launchers: list[StreamlinkLauncher]) -> None:
    launcher = _launcher(launchers, command=_script("import time; time.sleep(30)"))

    first = launcher.launch(_stream())
    second = launcher.launch(_stream())

    assert first is not None and second is not None
    assert first is not second
    assert first.poll() is not None
    assert second.poll() is None


# --- finding 7: the "authentication failed" dialog only for authentication failures ------------

AUTH_ERROR = 'error: Unauthorized: The "Authorization" token is invalid.'


def _auth_failures(launcher: StreamlinkLauncher) -> list[str]:
    fired: list[str] = []
    launcher.on_turbo_auth_failed(lambda stream: fired.append(stream.channel.channel_id))
    return fired


def test_quick_exit_without_a_token_is_not_an_auth_failure(
    launchers: list[StreamlinkLauncher],
) -> None:
    """twitch_turbo defaults to on; with no token nothing was authenticated."""
    launcher = _launcher(launchers, command=_script("import sys; sys.exit(1)"), token="")
    fired = _auth_failures(launcher)

    process = launcher.launch(_stream())
    assert process is not None
    _join_watchers()

    assert fired == []


def test_offline_channel_is_not_an_auth_failure(launchers: list[StreamlinkLauncher]) -> None:
    code = "import sys; print('error: No playable streams found on this URL: x'); sys.exit(1)"
    launcher = _launcher(launchers, command=_script(code), token=TOKEN)
    fired = _auth_failures(launcher)

    launcher.launch(_stream())
    _join_watchers()

    assert fired == []


def test_clean_exit_is_not_an_auth_failure(launchers: list[StreamlinkLauncher]) -> None:
    launcher = _launcher(launchers, command=_script("print('Unauthorized')"), token=TOKEN)
    fired = _auth_failures(launcher)

    launcher.launch(_stream())
    _join_watchers()

    assert fired == []


def test_relaunching_is_not_an_auth_failure(launchers: list[StreamlinkLauncher]) -> None:
    """Replacing a stream terminates the old process; that exit is ours, not Twitch's."""
    launcher = _launcher(launchers, command=_script("import time; time.sleep(30)"), token=TOKEN)
    fired = _auth_failures(launcher)

    launcher.launch(_stream())
    launcher.launch(_stream())
    launcher.stop_all_streams()
    _join_watchers()

    assert fired == []


def test_rejected_token_is_reported(launchers: list[StreamlinkLauncher]) -> None:
    code = f"import sys; print({AUTH_ERROR!r}); sys.exit(1)"
    launcher = _launcher(launchers, command=_script(code), token=TOKEN)
    fired = _auth_failures(launcher)

    launcher.launch(_stream())
    _join_watchers()

    assert fired == ["somechannel"]


def test_rejected_token_is_still_reported_when_the_console_owns_the_output(
    launchers: list[StreamlinkLauncher],
) -> None:
    """With the console window on we cannot read the output, so fall back to the exit code."""
    launcher = _launcher(
        launchers, command=_script("import sys; sys.exit(1)"), token=TOKEN, show_console=True
    )
    fired = _auth_failures(launcher)

    process = launcher.launch(_stream())
    assert process is not None and process.stdout is not None
    _join_watchers()

    assert fired == ["somechannel"]


def test_unrecognized_arguments_are_still_reported(launchers: list[StreamlinkLauncher]) -> None:
    code = (
        "import sys; sys.stderr.write('usage: streamlink\\n"
        "streamlink: error: unrecognized arguments: --kick-low-latency\\n'); sys.exit(2)"
    )
    launcher = _launcher(launchers, command=_script(code), token=TOKEN)
    auth = _auth_failures(launcher)
    bad_args: list[str] = []
    launcher.on_unrecognized_args(bad_args.append)

    launcher.launch(_stream())
    _join_watchers()

    assert bad_args == ["--kick-low-latency"]
    assert auth == []


def test_a_chatty_stream_does_not_block_or_grow_without_bound(
    launchers: list[StreamlinkLauncher],
) -> None:
    """Output is drained for the life of the stream but only the start of it is kept."""
    code = "import sys; sys.stdout.write('x' * 2_000_000); sys.exit(3)"
    launcher = _launcher(launchers, command=_script(code))

    process = launcher.launch(_stream())
    assert process is not None
    assert process.wait(timeout=20) == 3
    _join_watchers()


# --- the browser helpers go through the shared opener ------------------------------------------


def test_open_in_browser_uses_the_shared_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    import webbrowser

    from livestream_list.core import urls

    def no_real_browser(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("a test tried to open a real browser")

    # Belt and braces: whatever the code under test does, no tab opens.
    monkeypatch.setattr(webbrowser, "open", no_real_browser)
    monkeypatch.setattr(urls, "_open", no_real_browser)
    opened: list[str] = []
    monkeypatch.setattr(sl, "open_url", lambda url: opened.append(url) or True)

    assert sl.open_in_browser(_stream()) is True
    assert sl.open_chat_in_browser(_stream()) is True

    assert opened == ["https://twitch.tv/somechannel", "https://twitch.tv/popout/somechannel/chat"]


# --- Chaturbate plays through the app's relay ----------------------------------------------------

RELAY_URL = "http://127.0.0.1:9/s1/master.m3u8"  # the first session a FakeRelay opens


class FakeRelay:
    """Stands in for ChaturbateRelay: no server, no network."""

    def __init__(self, error: str = "") -> None:
        self.error = error
        self.opened: list[tuple[str, str, bool]] = []
        self.closed: list[str] = []
        self.released: list[str] = []

    def open(self, room: str, owner_key: str, *, owned: bool = True) -> str:
        if self.error:
            raise RelayError(self.error)
        self.opened.append((room, owner_key, owned))
        return f"http://127.0.0.1:9/s{len(self.opened)}/master.m3u8"

    def release(self, url: str) -> None:
        self.released.append(url)

    def close(self, url: str) -> None:
        self.closed.append(url)


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Commands the launcher started; each runs a harmless sleeper instead."""
    seen: list[list[str]] = []
    real_popen = subprocess.Popen

    def fake_popen(cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        seen.append(list(cmd))
        return real_popen(_script("import time; time.sleep(30)"), **kwargs)

    monkeypatch.setattr(sl.subprocess, "Popen", fake_popen)
    return seen


def _cb_launcher(
    made: list[StreamlinkLauncher], relay: FakeRelay, **settings: Any
) -> StreamlinkLauncher:
    values: dict[str, Any] = {"player": sys.executable, "path": "no-such-streamlink-xyz"}
    values.update(settings)
    launcher = StreamlinkLauncher(_settings(**values), chaturbate_relay=relay)  # type: ignore[arg-type]
    made.append(launcher)
    return launcher


def test_chaturbate_plays_the_relay_url_in_the_player(
    launchers: list[StreamlinkLauncher], spawned: list[list[str]]
) -> None:
    relay = FakeRelay()
    launcher = _cb_launcher(launchers, relay, player="mpv", player_args="--cache=yes")
    launcher.preflight = lambda livestream: None  # type: ignore[method-assign]
    stream = _stream(StreamPlatform.CHATURBATE, "someroom")

    assert launcher.launch(stream) is not None

    assert relay.opened == [("someroom", stream.stream_key, True)]
    (cmd,) = spawned
    assert cmd[0] == "mpv"
    assert "--cache=yes" in cmd
    assert "--force-media-title=Some One" in cmd
    assert cmd[-1] == RELAY_URL
    assert not any("chaturbate.com" in arg for arg in cmd)


@pytest.mark.parametrize("method", [LaunchMethod.STREAMLINK, LaunchMethod.YT_DLP])
def test_chaturbate_uses_the_relay_whatever_the_old_launch_method_says(
    launchers: list[StreamlinkLauncher], spawned: list[list[str]], method: LaunchMethod
) -> None:
    relay = FakeRelay()
    launcher = _cb_launcher(launchers, relay)
    launcher.settings.chaturbate_launch_method = method

    assert launcher.launch(_stream(StreamPlatform.CHATURBATE, "someroom")) is not None
    assert spawned[0][-1] == RELAY_URL


def test_chaturbate_needs_only_the_player(launchers: list[StreamlinkLauncher]) -> None:
    launcher = _cb_launcher(launchers, FakeRelay())  # streamlink is missing

    assert launcher.preflight(_stream(StreamPlatform.CHATURBATE, "someroom")) is None
    launcher.settings.player = "no-such-player-xyz"
    problem = launcher.preflight(_stream(StreamPlatform.CHATURBATE, "someroom"))
    assert problem is not None and "no-such-player-xyz" in problem


def test_a_relay_failure_is_the_launch_error_and_starts_nothing(
    launchers: list[StreamlinkLauncher], spawned: list[list[str]]
) -> None:
    launcher = _cb_launcher(launchers, FakeRelay(error="someroom is in a private show."))

    assert launcher.launch(_stream(StreamPlatform.CHATURBATE, "someroom")) is None

    assert launcher.last_error == "someroom is in a private show."
    assert spawned == []


def test_stopping_a_chaturbate_stream_ends_its_relay_session(
    launchers: list[StreamlinkLauncher], spawned: list[list[str]]
) -> None:
    relay = FakeRelay()
    launcher = _cb_launcher(launchers, relay)
    stream = _stream(StreamPlatform.CHATURBATE, "someroom")
    assert launcher.launch(stream) is not None

    assert launcher.stop_stream(stream.stream_key)

    assert relay.closed == [RELAY_URL]
    assert relay.released == []


def test_a_chaturbate_player_that_exits_releases_its_relay_session(
    launchers: list[StreamlinkLauncher], spawned: list[list[str]]
) -> None:
    relay = FakeRelay()
    launcher = _cb_launcher(launchers, relay)
    stream = _stream(StreamPlatform.CHATURBATE, "someroom")
    process = launcher.launch(stream)
    assert process is not None
    process.kill()
    process.wait(5)

    assert launcher.cleanup_dead_processes() == [stream.stream_key]
    # Released, not closed: the process may have handed the URL to a running player.
    assert relay.released == [RELAY_URL]
    assert relay.closed == []


def test_a_player_that_cannot_start_ends_its_relay_session(
    launchers: list[StreamlinkLauncher],
) -> None:
    relay = FakeRelay()
    launcher = _cb_launcher(launchers, relay)
    launcher.preflight = lambda livestream: None  # type: ignore[method-assign]
    launcher.settings.player = "/nonexistent/dir/mpv"
    stream = _stream(StreamPlatform.CHATURBATE, "someroom")

    assert launcher.launch(stream) is None

    assert "/nonexistent/dir/mpv" in launcher.last_error
    assert relay.closed == [RELAY_URL]


def test_noticing_an_exited_chaturbate_player_releases_its_relay_session(
    launchers: list[StreamlinkLauncher], spawned: list[list[str]]
) -> None:
    """is_playing() also forgets exited players; their relay session must go with them."""
    relay = FakeRelay()
    launcher = _cb_launcher(launchers, relay)
    stream = _stream(StreamPlatform.CHATURBATE, "someroom")
    process = launcher.launch(stream)
    assert process is not None
    process.kill()
    process.wait(5)

    assert not launcher.is_playing(stream.stream_key)
    assert relay.released == [RELAY_URL]


def test_mpv_probes_chaturbate_streams_whatever_its_config_says(
    launchers: list[StreamlinkLauncher], spawned: list[list[str]]
) -> None:
    """mpv's low-latency profile skips stream probing (demuxer-lavf-probe-info=nostreams),
    which cannot open HLS with separate audio and video, as Chaturbate's is."""
    launcher = _cb_launcher(launchers, FakeRelay(), player_args="--cache=yes")
    launcher.settings.player = "mpv"
    launcher.preflight = lambda livestream: None  # type: ignore[method-assign]

    assert launcher.launch(_stream(StreamPlatform.CHATURBATE, "someroom")) is not None

    (cmd,) = spawned
    assert "--demuxer-lavf-probe-info=auto" in cmd
    # Before the user's own arguments, so an explicit choice there still wins.
    assert cmd.index("--demuxer-lavf-probe-info=auto") < cmd.index("--cache=yes")


def test_other_players_get_no_mpv_options(
    launchers: list[StreamlinkLauncher], spawned: list[list[str]]
) -> None:
    launcher = _cb_launcher(launchers, FakeRelay())
    launcher.settings.player = "vlc"
    launcher.preflight = lambda livestream: None  # type: ignore[method-assign]

    assert launcher.launch(_stream(StreamPlatform.CHATURBATE, "someroom")) is not None

    assert spawned[0][1:] == [RELAY_URL]  # mpv's options would make another player refuse


def test_relaunching_a_chaturbate_stream_ends_only_the_old_session(
    launchers: list[StreamlinkLauncher], spawned: list[list[str]]
) -> None:
    relay = FakeRelay()
    launcher = _cb_launcher(launchers, relay)
    stream = _stream(StreamPlatform.CHATURBATE, "someroom")
    assert launcher.launch(stream) is not None

    assert launcher.launch(stream) is not None
    second = "http://127.0.0.1:9/s2/master.m3u8"
    assert spawned[1][-1] == second
    assert relay.closed == [RELAY_URL]

    launcher.stop_stream(stream.stream_key)
    assert relay.closed == [RELAY_URL, second]


def test_the_relay_exists_from_the_start_but_serves_nothing_until_used() -> None:
    """Made up front, so auto-play's parallel launches cannot each build one."""
    launcher = StreamlinkLauncher(_settings())

    assert isinstance(launcher.chaturbate_relay, ChaturbateRelay)
    assert launcher.chaturbate_relay is launcher.chaturbate_relay
    assert launcher.chaturbate_relay._server is None
