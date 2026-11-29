"""Startup must survive a bad log directory, and log files must stay private."""

from __future__ import annotations

import logging
import os
import stat
import sys
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from livestream_list import main as main_module
from livestream_list.core import settings as settings_module
from livestream_list.main import configure_file_logging


def _file_handlers() -> list[RotatingFileHandler]:
    return [h for h in logging.getLogger().handlers if isinstance(h, RotatingFileHandler)]


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point the default log location at a temp dir and undo any handler we add."""
    root = logging.getLogger()
    level = root.level
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(settings_module, "get_data_dir", lambda: data)
    yield data
    configure_file_logging(False, "", "INFO")
    root.setLevel(level)


def _uncreatable(tmp_path: Path) -> str:
    """A directory path that can never be created: its parent is a regular file."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    return str(blocker / "logs")


def test_uncreatable_log_directory_falls_back_to_the_default(
    tmp_path: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad = _uncreatable(tmp_path)

    with caplog.at_level(logging.WARNING):
        configure_file_logging(True, bad, "INFO")

    handlers = _file_handlers()
    assert len(handlers) == 1
    assert Path(handlers[0].baseFilename) == data_dir / "logs" / "livestream-list-qt.log"
    assert any(bad in r.getMessage() for r in caplog.records)


def test_no_usable_log_directory_turns_file_logging_off_without_raising(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_data_dir() -> Path:
        raise PermissionError("read-only home")

    monkeypatch.setattr(settings_module, "get_data_dir", no_data_dir)

    configure_file_logging(True, _uncreatable(tmp_path), "DEBUG")

    assert _file_handlers() == []


def test_working_custom_directory_is_still_used(tmp_path: Path, data_dir: Path) -> None:
    custom = tmp_path / "my logs"

    configure_file_logging(True, str(custom), "DEBUG")

    handlers = _file_handlers()
    assert len(handlers) == 1
    assert Path(handlers[0].baseFilename) == custom / "livestream-list-qt.log"
    assert handlers[0].level == logging.DEBUG
    assert logging.getLogger().level == logging.DEBUG


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_log_file_is_readable_only_by_the_user(tmp_path: Path, data_dir: Path) -> None:
    """Logs hold chat text and command lines; other local users have no business there."""
    log_path = data_dir / "logs" / "livestream-list-qt.log"
    log_path.parent.mkdir()
    log_path.write_text("old\n")
    os.chmod(log_path, 0o644)

    configure_file_logging(True, "", "INFO")
    logging.getLogger("test").warning("hello")

    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600


def test_main_survives_a_bad_log_directory_and_reports_settings_problems(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason settings were reset must reach the log file, not just the console."""
    import types

    from livestream_list.core.settings import Settings

    # Stand in for the GUI module, so nothing Qt is imported or started.
    app_module = types.ModuleType("livestream_list.gui.app")
    app_module.run = lambda allow_multiple=False: 0  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "livestream_list.gui.app", app_module)

    bad = _uncreatable(tmp_path)

    def fake_load(path: Path | None = None) -> Settings:
        settings = Settings()
        settings.logging.log_directory = bad
        settings_module.LOAD_PROBLEMS.append("Could not read settings from X")
        return settings

    monkeypatch.setattr(settings_module, "LOAD_PROBLEMS", [])
    monkeypatch.setattr(Settings, "load", staticmethod(fake_load))
    monkeypatch.setattr(sys, "argv", ["livestream-list-qt"])
    monkeypatch.setattr(main_module, "setup_logging", lambda: None)

    assert main_module.main() == 0

    for handler in _file_handlers():
        handler.flush()
    log_text = (data_dir / "logs" / "livestream-list-qt.log").read_text()
    assert "Could not read settings from X" in log_text
