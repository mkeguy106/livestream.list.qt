"""Autostart management for Livestream List.

Linux: .desktop file in $XDG_CONFIG_HOME/autostart/ (~/.config/autostart/)
Windows: Registry key in HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run
"""

import logging
import os
import shutil
import sys
from pathlib import Path

from .platform import IS_FLATPAK

logger = logging.getLogger(__name__)

APP_NAME = "LivestreamListQt"

# --- Linux ---

DESKTOP_FILE_NAME = "app.livestreamlist.LivestreamListQt.desktop"

_SCRIPT_NAME = "livestream-list-qt"

# Characters that force an Exec argument to be quoted (Desktop Entry spec).
_EXEC_RESERVED = set(" \t\n\"'\\><~|&;$*?#()`")


def _launch_command() -> list[str]:
    """The command that starts this installation of the app at login.

    The session that runs autostart entries has the system PATH, not the
    shell's, so a bare ``livestream-list-qt`` only works for a system-wide
    install. From a virtualenv or ``~/.local/bin`` the entry was written and
    the checkbox showed enabled, but nothing started. Use absolute paths.
    """
    if IS_FLATPAK:
        return ["flatpak", "run", "app.livestreamlist.LivestreamListQt"]
    if getattr(sys, "frozen", False):
        return [sys.executable]

    candidates = []
    # How this process was started, if that was the launcher script.
    argv0 = sys.argv[0] if sys.argv else ""
    if os.path.basename(argv0).startswith(_SCRIPT_NAME):
        candidates.append(os.path.abspath(argv0))
    # The launcher script pip installed beside this interpreter.
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), _SCRIPT_NAME))
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return [candidate]
    found = shutil.which(_SCRIPT_NAME)
    if found:
        return [os.path.abspath(found)]
    return [os.path.abspath(sys.executable), "-m", "livestream_list.main"]


def _quote_exec_arg(arg: str) -> str:
    """Quote one argument for a desktop entry's Exec key."""
    # A literal percent sign is written %%; a bare % starts a field code.
    arg = arg.replace("%", "%%")
    if not any(ch in _EXEC_RESERVED for ch in arg):
        return arg
    for ch in ("\\", '"', "`", "$"):
        arg = arg.replace(ch, "\\" + ch)
    return f'"{arg}"'


def _exec_line() -> str:
    """The value of the Exec key."""
    command = " ".join(_quote_exec_arg(arg) for arg in _launch_command())
    # Exec is a "string" value, in which a backslash is itself escaped.
    return command.replace("\\", "\\\\")


def _desktop_file_content() -> str:
    return f"""[Desktop Entry]
Name=Livestream List Qt
Comment=Monitor your favorite livestreams (Qt version)
Exec={_exec_line()}
Icon=app.livestreamlist.LivestreamListQt
Terminal=false
Type=Application
Categories=AudioVideo;Video;Network;
Keywords=twitch;stream;live;monitor;
StartupNotify=true
X-GNOME-Autostart-enabled=true
"""


def _get_autostart_dir() -> Path:
    """Get the XDG autostart directory."""
    # Inside Flatpak XDG_CONFIG_HOME points into the sandbox's own folder,
    # which the desktop session never reads; the host's ~/.config/autostart
    # is the one the manifest grants.
    if not IS_FLATPAK:
        config_home = os.environ.get("XDG_CONFIG_HOME", "")
        if os.path.isabs(config_home):
            return Path(config_home) / "autostart"
    return Path.home() / ".config" / "autostart"


def _get_autostart_file() -> Path:
    """Get the path to our autostart desktop file."""
    return _get_autostart_dir() / DESKTOP_FILE_NAME


# --- Windows ---

_WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _get_windows_exe_path() -> str:
    """Get the path to the executable for Windows autostart."""
    return sys.executable


# --- Public API ---


def is_autostart_enabled() -> bool:
    """Check if autostart is currently enabled."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY, 0, winreg.KEY_READ) as key:
                winreg.QueryValueEx(key, APP_NAME)
                return True
        except FileNotFoundError:
            return False
        except OSError:
            return False
    return _get_autostart_file().exists()


def enable_autostart() -> bool:
    """Enable autostart. Returns True if successful."""
    if sys.platform == "win32":
        try:
            import winreg

            exe_path = _get_windows_exe_path()
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY, 0, winreg.KEY_WRITE) as key:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, f'"{exe_path}"')
            return True
        except OSError as e:
            logger.error(f"Failed to enable Windows autostart: {e}")
            return False

    try:
        autostart_dir = _get_autostart_dir()
        autostart_dir.mkdir(parents=True, exist_ok=True)
        _get_autostart_file().write_text(_desktop_file_content(), encoding="utf-8")
        return True
    except OSError:
        return False


def disable_autostart() -> bool:
    """Disable autostart. Returns True if successful (or already disabled)."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY, 0, winreg.KEY_WRITE) as key:
                winreg.DeleteValue(key, APP_NAME)
            return True
        except FileNotFoundError:
            return True  # Already not set
        except OSError as e:
            logger.error(f"Failed to disable Windows autostart: {e}")
            return False

    try:
        autostart_file = _get_autostart_file()
        if autostart_file.exists():
            autostart_file.unlink()
        return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    """Set autostart state. Returns True if successful."""
    if enabled:
        return enable_autostart()
    else:
        return disable_autostart()
