#!/usr/bin/env python3
"""Main entry point for Livestream List."""

import argparse
import faulthandler
import io
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Print Python traceback on SIGSEGV/SIGFPE/SIGABRT instead of silently crashing
# sys.stderr is None in PyInstaller --windowed builds (no console)
if sys.stderr is not None:
    faulthandler.enable()


def setup_logging() -> None:
    """Set up logging configuration."""
    handlers: list[logging.Handler] = []
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=handlers if handlers else [logging.NullHandler()],
    )

    # Suppress noisy third-party loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("pytchat").setLevel(logging.WARNING)


def configure_file_logging(enabled: bool, log_directory: str, log_level: str) -> None:
    """Configure or remove the rotating file handler on the root logger.

    Can be called at startup and again at runtime when settings change.
    """
    root = logging.getLogger()

    # Remove any existing RotatingFileHandler
    for handler in root.handlers[:]:
        if isinstance(handler, RotatingFileHandler):
            handler.close()
            root.removeHandler(handler)

    if not enabled:
        root.setLevel(logging.INFO)
        return

    level = getattr(logging, str(log_level).upper(), logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO

    # A custom directory can stop existing (an unmounted drive, a path that
    # came from another machine). That must cost the log file, not the app:
    # fall back to the default location, then to no file logging at all.
    file_handler: RotatingFileHandler | None = None
    failures: list[str] = []
    for log_dir in _log_directory_candidates(log_directory, failures):
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            file_handler = _PrivateRotatingFileHandler(
                log_dir / "livestream-list-qt.log",
                maxBytes=10 * 1024 * 1024,  # 10 MB
                backupCount=2,
                encoding="utf-8",
            )
            break
        except OSError as e:
            failures.append(f"{log_dir} ({e})")

    if file_handler is None:
        root.setLevel(logging.INFO)
        logging.warning("File logging is off: could not write to %s", "; ".join(failures))
        return

    file_handler.setLevel(level)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    root.addHandler(file_handler)

    # Set root level to minimum of INFO (console) and file level
    root.setLevel(min(level, logging.INFO))

    if failures:
        logging.warning(
            "Could not write the log to %s; using %s instead",
            "; ".join(failures),
            file_handler.baseFilename,
        )


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """A rotating log file only its owner can read.

    The log holds chat text, channel names and the commands the app runs, and
    users are asked to attach it to bug reports; other local accounts should
    not be able to read it. Rotated copies keep the mode of the file they
    were renamed from.
    """

    def _open(self) -> io.TextIOWrapper:
        stream = super()._open()
        from livestream_list.core.credential_store import secure_file_permissions

        secure_file_permissions(self.baseFilename)
        return stream


def _log_directory_candidates(log_directory: str, failures: list[str]) -> list[Path]:
    """The directories to try for the log file, in order: the custom one, then the default."""
    candidates: list[Path] = []
    if log_directory:
        candidates.append(Path(log_directory))
    try:
        from livestream_list.core import settings

        candidates.append(settings.get_data_dir() / "logs")
    except OSError as e:
        failures.append(f"the default log directory ({e})")
    return candidates


def _log_settings_problems_to_file() -> None:
    """Repeat what went wrong loading settings into the log file.

    Settings are loaded before file logging exists (they say where the log
    goes), so the original message only reached the console.
    """
    from livestream_list.core.settings import LOAD_PROBLEMS

    for problem in LOAD_PROBLEMS:
        record = logging.makeLogRecord(
            {
                "name": "livestream_list.core.settings",
                "levelno": logging.ERROR,
                "levelname": "ERROR",
                "msg": problem,
            }
        )
        for handler in logging.getLogger().handlers:
            if isinstance(handler, RotatingFileHandler):
                handler.handle(record)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="livestream-list-qt",
        description="Monitor livestreams on Twitch, YouTube, Kick, and Chaturbate",
    )
    parser.add_argument(
        "-m",
        "--allow-multiple",
        action="store_true",
        default=False,
        help="Allow multiple instances of the application to run simultaneously",
    )
    return parser.parse_args(argv)


def main() -> int:
    """Main entry point."""
    setup_logging()
    args = parse_args()

    try:
        from livestream_list.core.settings import Settings

        settings = Settings.load()
        configure_file_logging(
            enabled=settings.logging.enabled,
            log_directory=settings.logging.log_directory,
            log_level=settings.logging.log_level,
        )
        _log_settings_problems_to_file()

        from livestream_list.gui.app import run

        return run(allow_multiple=args.allow_multiple)
    except ImportError as e:
        logging.error(f"Failed to import GUI: {e}")
        logging.error("Make sure PySide6 is installed:")
        logging.error("  pip install PySide6")
        return 1


if __name__ == "__main__":
    sys.exit(main())
