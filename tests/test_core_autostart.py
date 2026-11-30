"""The "launch on login" entry must actually start the app at login."""

from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path

import pytest

from livestream_list.core import autostart

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="desktop entry (Linux) behaviour")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A scratch home; the real ~/.config/autostart is never touched."""
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(autostart, "IS_FLATPAK", False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home_dir))
    return home_dir


def _script(directory: Path, name: str = "livestream-list-qt") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / name
    script.write_text("#!/bin/sh\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _exec_of(entry: Path) -> str:
    for line in entry.read_text().splitlines():
        if line.startswith("Exec="):
            return line[len("Exec=") :]
    raise AssertionError("no Exec line")


def test_exec_is_an_absolute_path_for_a_virtualenv_install(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """.venv/bin is not on the session PATH, so the bare command started nothing."""
    venv_bin = home / "proj" / ".venv" / "bin"
    script = _script(venv_bin)
    monkeypatch.setattr(sys, "executable", str(venv_bin / "python"))
    monkeypatch.setattr(sys, "argv", ["-c"])
    monkeypatch.setattr(autostart.shutil, "which", lambda name: None)

    assert autostart.enable_autostart() is True

    entry = home / ".config" / "autostart" / autostart.DESKTOP_FILE_NAME
    assert _exec_of(entry) == str(script)
    assert os.path.isabs(_exec_of(entry))
    assert autostart.is_autostart_enabled() is True


def test_exec_prefers_the_script_the_app_was_started_with(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started_with = _script(home / ".local" / "bin")
    monkeypatch.setattr(sys, "argv", [str(started_with)])
    monkeypatch.setattr(sys, "executable", str(home / "elsewhere" / "python"))

    assert autostart._launch_command() == [str(started_with)]


def test_exec_falls_back_to_running_the_module(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["/somewhere/main.py"])
    monkeypatch.setattr(sys, "executable", str(home / "py" / "python3"))
    monkeypatch.setattr(autostart.shutil, "which", lambda name: None)

    assert autostart._launch_command() == [
        str(home / "py" / "python3"),
        "-m",
        "livestream_list.main",
    ]


def test_exec_path_with_spaces_and_specials_is_quoted(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    odd = home / "My Apps $x 100%" / "bin"
    script = _script(odd)
    monkeypatch.setattr(sys, "argv", [str(script)])

    line = autostart._exec_line()

    assert line.startswith('"') and line.endswith('"')
    assert "%%" in line and "\\\\$" in line
    # Undo the layers the spec defines: string escaping, Exec quoting, field codes.
    quoted = line.replace("\\\\", "\\")[1:-1]
    assert re.sub(r'\\(["`$\\])', r"\1", quoted).replace("%%", "%") == str(script)


def test_plain_paths_are_not_quoted(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(home / "bin")
    monkeypatch.setattr(sys, "argv", [str(script)])

    assert autostart._exec_line() == str(script)


def test_xdg_config_home_is_honoured(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_home = tmp_path / "xdg-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    assert autostart.enable_autostart() is True

    assert (config_home / "autostart" / autostart.DESKTOP_FILE_NAME).is_file()
    assert not (home / ".config" / "autostart").exists()
    assert autostart.disable_autostart() is True
    assert autostart.is_autostart_enabled() is False


def test_relative_xdg_config_home_is_ignored(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The spec says a relative value is invalid and must be ignored."""
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/dir")

    assert autostart._get_autostart_dir() == home / ".config" / "autostart"


def test_flatpak_writes_to_the_host_folder_and_runs_flatpak(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inside Flatpak XDG_CONFIG_HOME is the sandbox's own folder; the session never reads it."""
    monkeypatch.setattr(autostart, "IS_FLATPAK", True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "sandbox-config"))

    assert autostart.enable_autostart() is True

    entry = home / ".config" / "autostart" / autostart.DESKTOP_FILE_NAME
    assert _exec_of(entry) == "flatpak run app.livestreamlist.LivestreamListQt"
    assert not (tmp_path / "sandbox-config").exists()
