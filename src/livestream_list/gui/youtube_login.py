"""YouTube cookie import from installed browsers.

Uses yt-dlp for cookie extraction (handles Firefox encryption and Chromium decryption).
Falls back to direct SQLite reading if yt-dlp extraction fails.

In Flatpak, runs the extraction on the host via flatpak-spawn.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from ..core.platform import IS_FLATPAK

logger = logging.getLogger(__name__)

# Required cookies for InnerTube authentication
REQUIRED_COOKIE_KEYS = {"SID", "HSID", "SSID", "APISID", "SAPISID"}

# Additional cookies needed for YouTube InnerTube API
_YOUTUBE_COOKIE_NAMES = {
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "SIDCC",
    "LOGIN_INFO",
    "PREF",
    "YSC",
    "NID",
    "AEC",
    "VISITOR_INFO1_LIVE",
    "VISITOR_PRIVACY_METADATA",
    "GPS",
    "LSID",
    "DV",
    "OTZ",
    "SMSV",
    "ACCOUNT_CHOOSER",
}

# Prefixes for secure auth cookies that YouTube uses
_YOUTUBE_COOKIE_PREFIXES = ("__Secure-", "__Host-")

# Domains to match
COOKIE_DOMAINS = {".youtube.com", ".google.com", "youtube.com", "google.com"}

# Browser definitions: (id, display_name, type, cookie_paths, keyring_label)
# type is "chromium" or "firefox"
if sys.platform == "win32":
    _LOCAL = os.environ.get("LOCALAPPDATA", "")
    _BROWSERS = [
        (
            "chrome",
            "Google Chrome",
            "chromium",
            [
                os.path.join(_LOCAL, r"Google\Chrome\User Data\Default\Cookies"),
                os.path.join(_LOCAL, r"Google\Chrome\User Data\Profile 1\Cookies"),
            ],
            "",
        ),
        (
            "edge",
            "Microsoft Edge",
            "chromium",
            [os.path.join(_LOCAL, r"Microsoft\Edge\User Data\Default\Cookies")],
            "",
        ),
        (
            "brave",
            "Brave",
            "chromium",
            [os.path.join(_LOCAL, r"BraveSoftware\Brave-Browser\User Data\Default\Cookies")],
            "",
        ),
        (
            "vivaldi",
            "Vivaldi",
            "chromium",
            [os.path.join(_LOCAL, r"Vivaldi\User Data\Default\Cookies")],
            "",
        ),
        (
            "opera",
            "Opera",
            "chromium",
            [os.path.join(os.environ.get("APPDATA", ""), r"Opera Software\Opera Stable\Cookies")],
            "",
        ),
        (
            "firefox",
            "Firefox",
            "firefox",
            [],  # Firefox uses profiles, handled separately
            "",
        ),
    ]
else:
    _BROWSERS = [
        (
            "chrome",
            "Google Chrome",
            "chromium",
            [
                ".config/google-chrome/Default/Cookies",
                ".config/google-chrome/Profile 1/Cookies",
            ],
            "Chrome Safe Storage",
        ),
        (
            "chromium",
            "Chromium",
            "chromium",
            [".config/chromium/Default/Cookies"],
            "Chromium Safe Storage",
        ),
        (
            "brave",
            "Brave",
            "chromium",
            [".config/BraveSoftware/Brave-Browser/Default/Cookies"],
            "Brave Safe Storage",
        ),
        (
            "vivaldi",
            "Vivaldi",
            "chromium",
            [".config/vivaldi/Default/Cookies"],
            "Vivaldi Safe Storage",
        ),
        (
            "opera",
            "Opera",
            "chromium",
            [".config/opera/Cookies"],
            "Opera Safe Storage",
        ),
        (
            "firefox",
            "Firefox",
            "firefox",
            [],  # Firefox uses profiles, handled separately
            "",
        ),
        (
            "librewolf",
            "LibreWolf",
            "firefox",
            [],  # Uses profiles like Firefox
            "",
        ),
    ]


def _find_firefox_cookies(browser_id: str) -> str | None:
    """Find the cookies.sqlite file for Firefox or LibreWolf."""
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        if browser_id == "firefox":
            profiles_dir = os.path.join(appdata, r"Mozilla\Firefox\Profiles")
        elif browser_id == "librewolf":
            profiles_dir = os.path.join(appdata, r"LibreWolf\Profiles")
        else:
            return None
    elif browser_id == "firefox":
        profiles_dir = os.path.join(home, ".mozilla/firefox")
    elif browser_id == "librewolf":
        profiles_dir = os.path.join(home, ".librewolf")
    else:
        return None

    if not os.path.isdir(profiles_dir):
        return None

    # Look for profiles.ini to find the default profile
    profiles_ini = os.path.join(profiles_dir, "profiles.ini")
    candidates: list[str] = []

    if os.path.exists(profiles_ini):
        import configparser

        config = configparser.ConfigParser()
        config.read(profiles_ini)

        # Install sections have Default=<path> pointing to the active profile
        for section in config.sections():
            if section.startswith("Install"):
                path = config.get(section, "Default", fallback="")
                if path:
                    candidates.append(os.path.join(profiles_dir, path))

        # Profile sections with Default=1
        for section in config.sections():
            if section.startswith("Profile"):
                if config.get(section, "Default", fallback="0") == "1":
                    path = config.get(section, "Path", fallback="")
                    is_relative = config.get(section, "IsRelative", fallback="1") == "1"
                    if path:
                        full = os.path.join(profiles_dir, path) if is_relative else path
                        if full not in candidates:
                            candidates.append(full)

    # Fallback: try any .default-release or .default profile directory
    try:
        for entry in sorted(os.listdir(profiles_dir)):
            full = os.path.join(profiles_dir, entry)
            if os.path.isdir(full) and (
                entry.endswith(".default-release") or entry.endswith(".default")
            ):
                if full not in candidates:
                    candidates.append(full)
    except OSError:
        pass

    # Return first candidate that has cookies.sqlite
    for profile_dir in candidates:
        cookies_path = os.path.join(profile_dir, "cookies.sqlite")
        if os.path.exists(cookies_path):
            return cookies_path

    return None


def _find_chromium_cookies(cookie_paths: list[str]) -> str | None:
    """Find the first existing Chromium cookie database."""
    home = os.path.expanduser("~")
    for path in cookie_paths:
        # On Windows, paths in _BROWSERS are already absolute
        full = path if os.path.isabs(path) else os.path.join(home, path)
        if os.path.exists(full):
            return full
    return None


class DecryptionKeyError(Exception):
    """Raised when the browser's encryption key cannot be found."""

    pass


def _get_chromium_password(keyring_label: str) -> str | None:
    """Get the Chromium safe storage password from the system keyring.

    Tries multiple methods:
    1. secretstorage (GNOME Keyring / Secret Service API)
    2. keyring library (handles KDE KWallet, GNOME, etc.)

    Returns the password string, or None if not found.
    """
    # Method 1: secretstorage (direct Secret Service search)
    try:
        import secretstorage

        connection = secretstorage.dbus_init()
        collection = secretstorage.get_default_collection(connection)
        if collection.is_locked():
            collection.unlock()
        for item in collection.get_all_items():
            label = item.get_label()
            # Match exact label or "Keys/" prefixed label (KDE migration format)
            if label == keyring_label or label.endswith(f"/{keyring_label}"):
                password = item.get_secret().decode("utf-8")
                logger.debug(f"Found keyring entry: {label!r}")
                return password
    except Exception as e:
        logger.debug(f"secretstorage lookup failed ({keyring_label}): {e}")

    # Method 2: keyring library (works with KWallet, macOS Keychain, etc.)
    try:
        import keyring as kr

        browser_name = keyring_label.replace(" Safe Storage", "")
        password = kr.get_password(keyring_label, browser_name)  # type: ignore[assignment]
        if password:
            logger.debug(f"Found via keyring library: {keyring_label}")
            return password
    except Exception as e:
        logger.debug(f"keyring library lookup failed ({keyring_label}): {e}")

    return None


def _get_chromium_key(keyring_label: str) -> bytes:
    """Get the Chromium AES decryption key.

    Raises DecryptionKeyError if the password cannot be found in the keyring.
    """
    password = _get_chromium_password(keyring_label)

    if password is None:
        # "peanuts" is the default only when no keyring is in use at all.
        # If a keyring IS available but doesn't have our entry, the browser
        # is using a method we can't access (e.g., XDG portal on KDE).
        raise DecryptionKeyError(
            f"Could not find '{keyring_label}' in the system keyring.\n"
            f"This browser may use a storage method not supported by the importer.\n"
            f"Try using Chrome or Firefox instead."
        )

    # Derive the AES key: PBKDF2-SHA1, 1 iteration, salt "saltysalt", 16 bytes
    key = hashlib.pbkdf2_hmac(
        "sha1",
        password.encode("utf-8"),
        b"saltysalt",
        1,
        dklen=16,
    )
    return key


def _decrypt_chromium_value(encrypted: bytes, key: bytes, host_key: str = "") -> str:
    """Decrypt a Chromium cookie value. Returns "" when it cannot be decrypted.

    Chromium on Linux uses a v10/v11 prefix + AES-128-CBC with PKCS7 padding.
    IV is 16 bytes of space (0x20).

    Since Chrome 130 (cookie database version 24) the plaintext starts with
    SHA-256(host_key), whichever version prefix the value carries; older
    values have no such prefix. Pass ``host_key`` and the prefix is recognised
    by its content, so neither format loses or gains 32 bytes.

    A wrong key (a keyring entry that does not belong to this cookie database)
    produces noise, not an error. The padding and the text are therefore
    checked strictly: noise must come back as "", never as a value.
    """
    if not encrypted:
        return ""

    # Check for version prefix
    if encrypted[:3] in (b"v10", b"v11"):
        encrypted = encrypted[3:]
    else:
        # Not encrypted, return as-is
        try:
            return encrypted.decode("utf-8")
        except UnicodeDecodeError:
            return ""

    if len(encrypted) < 16:
        return ""

    try:
        from cryptography.hazmat.backends import default_backend
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        iv = b" " * 16  # 16 bytes of 0x20 (space)
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
        decryptor = cipher.decryptor()
        decrypted = decryptor.update(encrypted) + decryptor.finalize()

        # Remove PKCS7 padding. Every padding byte must hold the padding
        # length; with the wrong key that is true for about 1 value in 256.
        pad_len = decrypted[-1]
        if not 1 <= pad_len <= 16 or decrypted[-pad_len:] != bytes([pad_len]) * pad_len:
            return ""
        decrypted = decrypted[:-pad_len]

        if host_key:
            host_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
            if decrypted.startswith(host_hash):
                decrypted = decrypted[len(host_hash) :]

        # Strict decoding: errors="replace" would turn noise into U+FFFD,
        # which counts as printable and used to pass for a cookie value.
        result = decrypted.decode("utf-8")
        if not result.isprintable():
            return ""
        return result
    except Exception as e:
        logger.debug(f"Cookie decryption failed: {e}")
        return ""


def _read_firefox_cookies(db_path: str) -> dict[str, str]:
    """Read cookies from a Firefox cookies.sqlite database."""
    cookies: dict[str, str] = {}

    # Copy the database to avoid locking issues with a running browser
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".sqlite")
    os.close(tmp_fd)
    try:
        shutil.copy2(db_path, tmp_path)
        conn = sqlite3.connect(tmp_path)
        cursor = conn.cursor()

        # Build domain filter
        domain_clauses = " OR ".join("host LIKE ?" for _ in COOKIE_DOMAINS)
        domain_params = [f"%{d}" for d in COOKIE_DOMAINS]
        cursor.execute(
            f"SELECT name, value FROM moz_cookies WHERE {domain_clauses}",
            domain_params,
        )
        for name, value in cursor.fetchall():
            if name and value:
                cookies[name] = value
        conn.close()
    except Exception as e:
        logger.error(f"Failed to read Firefox cookies: {e}")
    finally:
        os.unlink(tmp_path)

    return cookies


def _read_chromium_cookies(db_path: str, key: bytes) -> dict[str, str]:
    """Read and decrypt cookies from a Chromium cookie database."""
    cookies: dict[str, str] = {}

    # Copy the database to avoid locking issues
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".sqlite")
    os.close(tmp_fd)
    try:
        shutil.copy2(db_path, tmp_path)
        conn = sqlite3.connect(tmp_path)
        cursor = conn.cursor()

        # Build domain filter
        domain_clauses = " OR ".join("host_key LIKE ?" for _ in COOKIE_DOMAINS)
        domain_params = [f"%{d}" for d in COOKIE_DOMAINS]
        cursor.execute(
            f"SELECT name, encrypted_value, value, host_key FROM cookies WHERE {domain_clauses}",
            domain_params,
        )
        for name, encrypted_value, plain_value, host_key in cursor.fetchall():
            if not name:
                continue
            # Try plain value first (older Chrome versions)
            if plain_value:
                cookies[name] = plain_value
            elif encrypted_value:
                decrypted = _decrypt_chromium_value(encrypted_value, key, host_key or "")
                if decrypted:
                    cookies[name] = decrypted
        conn.close()
    except Exception as e:
        logger.error(f"Failed to read Chromium cookies: {e}")
    finally:
        os.unlink(tmp_path)

    return cookies


def _detect_available_browsers() -> list[tuple[str, str, str, str, str]]:
    """Detect installed browsers that have cookie stores.

    Returns list of (id, display_name, type, db_path, keyring_label).
    """
    available = []
    for browser_id, display_name, browser_type, cookie_paths, keyring_label in _BROWSERS:
        if browser_type == "firefox":
            db_path = _find_firefox_cookies(browser_id)
            if db_path:
                available.append((browser_id, display_name, browser_type, db_path, ""))
        else:
            db_path = _find_chromium_cookies(cookie_paths)
            if db_path:
                available.append((browser_id, display_name, browser_type, db_path, keyring_label))
    return available


def _read_cookies_via_ytdlp(browser_name: str) -> dict[str, str]:
    """Extract cookies using yt-dlp (handles Firefox encryption and Chromium decryption)."""
    try:
        from yt_dlp.cookies import extract_cookies_from_browser  # type: ignore[import-untyped]

        jar = extract_cookies_from_browser(browser_name)
        cookies: dict[str, str] = {}
        for cookie in jar:
            if any(cookie.domain.endswith(d) for d in (".youtube.com", ".google.com")):
                if cookie.name and cookie.value:
                    cookies[cookie.name] = cookie.value
        return cookies
    except Exception as e:
        logger.debug(f"yt-dlp cookie extraction failed for {browser_name}: {e}")
        return {}


def _extract_cookies(
    browser_type: str, db_path: str, keyring_label: str, browser_id: str = ""
) -> dict[str, str]:
    """Extract cookies from a browser's cookie database.

    Tries yt-dlp first (handles encrypted cookies), falls back to direct SQLite.
    """
    # Map browser_id/type to yt-dlp browser name
    ytdlp_name = browser_id or ("firefox" if browser_type == "firefox" else "chrome")
    cookies = _read_cookies_via_ytdlp(ytdlp_name)
    if cookies and REQUIRED_COOKIE_KEYS.issubset(cookies.keys()):
        logger.info(f"Extracted {len(cookies)} cookies via yt-dlp ({ytdlp_name})")
        return cookies

    # Fallback to direct SQLite reading
    logger.info(f"yt-dlp extraction insufficient, falling back to direct SQLite ({browser_type})")
    if browser_type == "firefox":
        return _read_firefox_cookies(db_path)
    else:
        key = _get_chromium_key(keyring_label)
        return _read_chromium_cookies(db_path, key)


class BrowserSelectDialog(QDialog):
    """Dialog for selecting which browser to import cookies from."""

    def __init__(
        self,
        browsers: list[tuple[str, str, str, str, str]],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Import YouTube Cookies")
        self.setMinimumWidth(380)

        layout = QVBoxLayout(self)

        info = QLabel(
            "Select the browser where you are logged into YouTube.\n"
            "Cookies will be read from its local cookie store."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        self._combo = QComboBox()
        for browser_id, display_name, *_ in browsers:
            self._combo.addItem(display_name, browser_id)
        layout.addWidget(self._combo)

        note = QLabel("Make sure you are logged into YouTube in the selected browser.")
        note.setStyleSheet("color: gray; font-style: italic;")
        note.setWordWrap(True)
        layout.addWidget(note)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def selected_browser(self) -> str:
        return self._combo.currentData() or ""


def _is_flatpak() -> bool:
    """Check if running inside a Flatpak sandbox."""
    return IS_FLATPAK


# Self-contained Python script run on the host via flatpak-spawn.
# Handles browser detection and cookie extraction without needing
# the app's packages installed on the host.
_HOST_SCRIPT = r"""
import configparser
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile

COOKIE_DOMAINS = {".youtube.com", ".google.com", "youtube.com", "google.com"}
YOUTUBE_COOKIE_NAMES = {
    "SID", "HSID", "SSID", "APISID", "SAPISID", "SIDCC", "LOGIN_INFO",
    "PREF", "YSC", "NID", "AEC", "VISITOR_INFO1_LIVE",
    "VISITOR_PRIVACY_METADATA", "GPS", "LSID", "DV", "OTZ", "SMSV",
    "ACCOUNT_CHOOSER",
}
YOUTUBE_COOKIE_PREFIXES = ("__Secure-", "__Host-")
REQUIRED = {"SID", "HSID", "SSID", "APISID", "SAPISID"}

BROWSERS = [
    ("chrome", "Google Chrome", "chromium",
     [".config/google-chrome/Default/Cookies",
      ".config/google-chrome/Profile 1/Cookies"],
     "Chrome Safe Storage"),
    ("chromium", "Chromium", "chromium",
     [".config/chromium/Default/Cookies"], "Chromium Safe Storage"),
    ("brave", "Brave", "chromium",
     [".config/BraveSoftware/Brave-Browser/Default/Cookies"],
     "Brave Safe Storage"),
    ("vivaldi", "Vivaldi", "chromium",
     [".config/vivaldi/Default/Cookies"], "Vivaldi Safe Storage"),
    ("opera", "Opera", "chromium",
     [".config/opera/Cookies"], "Opera Safe Storage"),
    ("firefox", "Firefox", "firefox", [], ""),
    ("librewolf", "LibreWolf", "firefox", [], ""),
]

def find_firefox_cookies(browser_id):
    home = os.path.expanduser("~")
    if browser_id == "firefox":
        profiles_dir = os.path.join(home, ".mozilla/firefox")
    elif browser_id == "librewolf":
        profiles_dir = os.path.join(home, ".librewolf")
    else:
        return None
    if not os.path.isdir(profiles_dir):
        return None
    profiles_ini = os.path.join(profiles_dir, "profiles.ini")
    candidates = []
    if os.path.exists(profiles_ini):
        config = configparser.ConfigParser()
        config.read(profiles_ini)
        for section in config.sections():
            if section.startswith("Install"):
                path = config.get(section, "Default", fallback="")
                if path:
                    candidates.append(os.path.join(profiles_dir, path))
        for section in config.sections():
            if section.startswith("Profile"):
                if config.get(section, "Default", fallback="0") == "1":
                    path = config.get(section, "Path", fallback="")
                    is_rel = config.get(section, "IsRelative", fallback="1") == "1"
                    if path:
                        full = os.path.join(profiles_dir, path) if is_rel else path
                        if full not in candidates:
                            candidates.append(full)
    try:
        for entry in sorted(os.listdir(profiles_dir)):
            full = os.path.join(profiles_dir, entry)
            if os.path.isdir(full) and (
                entry.endswith(".default-release") or entry.endswith(".default")
            ):
                if full not in candidates:
                    candidates.append(full)
    except OSError:
        pass
    for profile_dir in candidates:
        cookies_path = os.path.join(profile_dir, "cookies.sqlite")
        if os.path.exists(cookies_path):
            return cookies_path
    return None

def find_chromium_cookies(cookie_paths):
    home = os.path.expanduser("~")
    for rel_path in cookie_paths:
        full = os.path.join(home, rel_path)
        if os.path.exists(full):
            return full
    return None

def detect_browsers():
    available = []
    for bid, name, btype, paths, klabel in BROWSERS:
        if btype == "firefox":
            db = find_firefox_cookies(bid)
            if db:
                available.append({"id": bid, "name": name, "type": btype,
                                   "db": db, "keyring": ""})
        else:
            db = find_chromium_cookies(paths)
            if db:
                available.append({"id": bid, "name": name, "type": btype,
                                   "db": db, "keyring": klabel})
    return available

def read_firefox(db_path):
    cookies = {}
    fd, tmp = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    try:
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(tmp)
        cur = conn.cursor()
        clauses = " OR ".join("host LIKE ?" for _ in COOKIE_DOMAINS)
        params = [f"%{d}" for d in COOKIE_DOMAINS]
        cur.execute(f"SELECT name, value FROM moz_cookies WHERE {clauses}", params)
        for name, value in cur.fetchall():
            if name and value:
                cookies[name] = value
        conn.close()
    finally:
        os.unlink(tmp)
    return cookies

def get_chromium_password(keyring_label):
    try:
        import secretstorage
        connection = secretstorage.dbus_init()
        collection = secretstorage.get_default_collection(connection)
        if collection.is_locked():
            collection.unlock()
        for item in collection.get_all_items():
            label = item.get_label()
            if label == keyring_label or label.endswith(f"/{keyring_label}"):
                return item.get_secret().decode("utf-8")
    except Exception:
        pass
    try:
        import keyring as kr
        browser_name = keyring_label.replace(" Safe Storage", "")
        pw = kr.get_password(keyring_label, browser_name)
        if pw:
            return pw
    except Exception:
        pass
    return None

def decrypt_chromium_value(encrypted, key):
    if not encrypted:
        return ""
    if encrypted[:3] in (b"v10", b"v11"):
        version = encrypted[:3]
        encrypted = encrypted[3:]
    else:
        try:
            return encrypted.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    if len(encrypted) < 16:
        return ""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        iv = b" " * 16
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        decryptor = cipher.decryptor()
        decrypted = decryptor.update(encrypted) + decryptor.finalize()
        if decrypted:
            pad_len = decrypted[-1]
            if 0 < pad_len <= 16:
                decrypted = decrypted[:-pad_len]
        if version == b"v11" and len(decrypted) > 32:
            decrypted = decrypted[32:]
        result = decrypted.decode("utf-8", errors="replace")
        if result and sum(1 for c in result if not c.isprintable()) > len(result) * 0.25:
            return ""
        return result
    except Exception:
        return ""

def read_chromium(db_path, keyring_label):
    password = get_chromium_password(keyring_label)
    if password is None:
        return None, f"Could not find '{keyring_label}' in system keyring"
    key = hashlib.pbkdf2_hmac("sha1", password.encode("utf-8"), b"saltysalt", 1, dklen=16)
    cookies = {}
    fd, tmp = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    try:
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(tmp)
        cur = conn.cursor()
        clauses = " OR ".join("host_key LIKE ?" for _ in COOKIE_DOMAINS)
        params = [f"%{d}" for d in COOKIE_DOMAINS]
        cur.execute(
            f"SELECT name, encrypted_value, value FROM cookies WHERE {clauses}", params
        )
        for name, enc_val, plain_val in cur.fetchall():
            if not name:
                continue
            if plain_val:
                cookies[name] = plain_val
            elif enc_val:
                dec = decrypt_chromium_value(enc_val, key)
                if dec:
                    cookies[name] = dec
        conn.close()
    finally:
        os.unlink(tmp)
    return cookies, None

def extract(browser):
    btype = browser["type"]
    db = browser["db"]
    if btype == "firefox":
        cookies = read_firefox(db)
        error = None
    else:
        cookies, error = read_chromium(db, browser["keyring"])
    if error:
        return {"error": error}
    if not REQUIRED.issubset(cookies.keys()):
        missing = REQUIRED - cookies.keys()
        return {"error": f"Missing required cookies: {', '.join(sorted(missing))}. "
                         f"Make sure you are logged into YouTube."}
    filtered = {k: v for k, v in cookies.items()
                if k in YOUTUBE_COOKIE_NAMES or k.startswith(YOUTUBE_COOKIE_PREFIXES)}
    parts = [f"{k}={v}" for k, v in sorted(filtered.items())]
    return {"cookies": "; ".join(parts)}

mode = sys.argv[1] if len(sys.argv) > 1 else "detect"
if mode == "detect":
    print(json.dumps(detect_browsers()))
elif mode == "extract":
    browser = json.loads(sys.argv[2])
    print(json.dumps(extract(browser)))
"""


def _run_on_host(args: list[str], timeout: int = 30) -> str | None:
    """Run a command on the host via flatpak-spawn, return stdout."""
    cmd = ["flatpak-spawn", "--host"] + args
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode == 0:
            return result.stdout.strip()
        logger.warning(f"Host command failed: {result.stderr.strip()}")
    except subprocess.TimeoutExpired:
        logger.warning("Host command timed out")
    except Exception as e:
        logger.warning(f"Host command error: {e}")
    return None


def _import_cookies_flatpak(parent: QWidget) -> tuple[str, str] | None:
    """Import cookies by running extraction on the host via flatpak-spawn.

    Returns (cookie_string, browser_id) on success, or None.
    """
    # Detect browsers on the host
    output = _run_on_host(["python3", "-c", _HOST_SCRIPT, "detect"])
    if not output:
        QMessageBox.warning(
            parent,
            "Host Access Failed",
            "Could not detect browsers on the host system.\n\n"
            "Make sure python3 is installed on the host\n"
            "and Flatpak has permission to spawn host commands.",
        )
        return None

    try:
        browsers = json.loads(output)
    except json.JSONDecodeError:
        QMessageBox.warning(parent, "Error", "Failed to parse browser detection output.")
        return None

    if not browsers:
        QMessageBox.warning(
            parent,
            "No Browsers Found",
            "Could not find any supported browsers with cookie stores.\n\n"
            "Supported: Chrome, Chromium, Brave, Firefox,\n"
            "Opera, Vivaldi, LibreWolf\n\n"
            "Please use the manual cookie paste method instead.",
        )
        return None

    # Show browser selection dialog
    browser_tuples = [(b["id"], b["name"], b["type"], b["db"], b["keyring"]) for b in browsers]
    dialog = BrowserSelectDialog(browser_tuples, parent)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None

    selected_id = dialog.selected_browser
    selected = next((b for b in browsers if b["id"] == selected_id), None)
    if not selected:
        return None

    # Extract cookies on the host
    browser_json = json.dumps(selected)
    output = _run_on_host(["python3", "-c", _HOST_SCRIPT, "extract", browser_json], timeout=15)
    if not output:
        QMessageBox.warning(
            parent,
            "Extraction Failed",
            f"Failed to extract cookies from {selected['name']}.\n\n"
            "The host python3 may be missing required packages\n"
            "(cryptography, secretstorage) for Chromium-based browsers.\n\n"
            "Try Firefox, or use the manual cookie paste method.",
        )
        return None

    try:
        result = json.loads(output)
    except json.JSONDecodeError:
        QMessageBox.warning(parent, "Error", "Failed to parse cookie extraction output.")
        return None

    if "error" in result:
        QMessageBox.warning(
            parent,
            "Cookie Import Failed",
            f"{result['error']}\n\nTry a different browser or use the manual cookie paste method.",
        )
        return None

    cookie_string = result.get("cookies", "")
    if not cookie_string:
        QMessageBox.warning(parent, "Error", "No cookies were extracted.")
        return None

    return cookie_string, selected_id


def import_cookies_from_browser(parent: QWidget) -> tuple[str, str] | None:
    """Import YouTube cookies from an installed browser.

    Returns (cookie_string, browser_id) on success, or None if cancelled/failed.
    """
    # In Flatpak, run extraction on the host via flatpak-spawn
    if _is_flatpak():
        return _import_cookies_flatpak(parent)

    # Detect available browsers
    browsers = _detect_available_browsers()
    if not browsers:
        QMessageBox.warning(
            parent,
            "No Browsers Found",
            "Could not find any supported browsers with cookie stores.\n\n"
            "Supported: Chrome, Chromium, Brave, Firefox,\n"
            "Opera, Vivaldi, LibreWolf\n\n"
            "Please use the manual cookie paste method instead.",
        )
        return None

    # Let user pick browser
    dialog = BrowserSelectDialog(browsers, parent)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None

    selected_id = dialog.selected_browser
    if not selected_id:
        return None

    # Find the selected browser's info
    browser_info = None
    for entry in browsers:
        if entry[0] == selected_id:
            browser_info = entry
            break
    if not browser_info:
        return None

    browser_id_info, display_name, browser_type, db_path, keyring_label = browser_info

    # Extract cookies
    try:
        cookie_dict = _extract_cookies(browser_type, db_path, keyring_label, browser_id_info)
    except DecryptionKeyError as e:
        QMessageBox.warning(
            parent,
            "Encryption Key Not Found",
            f"{e}\n\n"
            "This typically happens with browsers that use the XDG Desktop\n"
            "Portal for key storage (common on KDE/Plasma).\n\n"
            "Try selecting Chrome or Firefox instead, or use the\n"
            "manual cookie paste method.",
        )
        return None
    except Exception as e:
        QMessageBox.critical(
            parent,
            "Cookie Read Error",
            f"Failed to read cookies from {display_name}:\n\n{e}\n\n"
            "Make sure the browser is not locked or try a different browser.",
        )
        return None

    # Check if we have the required cookies
    if not REQUIRED_COOKIE_KEYS.issubset(cookie_dict.keys()):
        missing = REQUIRED_COOKIE_KEYS - cookie_dict.keys()
        QMessageBox.warning(
            parent,
            "Not Logged In",
            f"The required YouTube cookies were not found in {display_name}.\n\n"
            f"Missing: {', '.join(sorted(missing))}\n\n"
            "Make sure you are logged into YouTube in that browser,\n"
            "then try again.",
        )
        return None

    # Filter to only YouTube-relevant cookies
    filtered = {
        k: v
        for k, v in cookie_dict.items()
        if k in _YOUTUBE_COOKIE_NAMES or k.startswith(_YOUTUBE_COOKIE_PREFIXES)
    }

    # Build cookie string
    parts = [f"{k}={v}" for k, v in sorted(filtered.items())]
    return "; ".join(parts), selected_id


def extract_cookies_headless(browser_id: str) -> tuple[str | None, str | None]:
    """Extract YouTube cookies from a browser without any UI interaction.

    Args:
        browser_id: The browser ID (e.g. "firefox", "chrome") to extract from.

    Returns:
        (cookie_string, None) on success, or (None, error_message) on failure.
    """
    if _is_flatpak():
        return _extract_cookies_headless_flatpak(browser_id)

    # Find the browser in our known list
    browsers = _detect_available_browsers()
    browser_info = None
    for entry in browsers:
        if entry[0] == browser_id:
            browser_info = entry
            break

    if not browser_info:
        return None, f"Browser '{browser_id}' not found or has no cookie store"

    bid, display_name, browser_type, db_path, keyring_label = browser_info

    try:
        cookie_dict = _extract_cookies(browser_type, db_path, keyring_label, bid)
    except DecryptionKeyError as e:
        return None, str(e)
    except Exception as e:
        return None, f"Failed to read cookies from {display_name}: {e}"

    if not REQUIRED_COOKIE_KEYS.issubset(cookie_dict.keys()):
        missing = REQUIRED_COOKIE_KEYS - cookie_dict.keys()
        return None, (
            f"Missing required cookies: {', '.join(sorted(missing))}. "
            "Make sure you are logged into YouTube."
        )

    filtered = {
        k: v
        for k, v in cookie_dict.items()
        if k in _YOUTUBE_COOKIE_NAMES or k.startswith(_YOUTUBE_COOKIE_PREFIXES)
    }
    parts = [f"{k}={v}" for k, v in sorted(filtered.items())]
    return "; ".join(parts), None


def _extract_cookies_headless_flatpak(browser_id: str) -> tuple[str | None, str | None]:
    """Headless cookie extraction for Flatpak environment."""
    output = _run_on_host(["python3", "-c", _HOST_SCRIPT, "detect"])
    if not output:
        return None, "Could not detect browsers on the host system"

    try:
        browsers = json.loads(output)
    except json.JSONDecodeError:
        return None, "Failed to parse browser detection output from host"

    selected = next((b for b in browsers if b["id"] == browser_id), None)
    if not selected:
        return None, f"Browser '{browser_id}' not found on host system"

    browser_json = json.dumps(selected)
    output = _run_on_host(["python3", "-c", _HOST_SCRIPT, "extract", browser_json], timeout=15)
    if not output:
        return None, f"Failed to extract cookies from {selected['name']}"

    try:
        result = json.loads(output)
    except json.JSONDecodeError:
        return None, "Failed to parse cookie extraction output from host"

    if "error" in result:
        return None, result["error"]

    cookie_string = result.get("cookies", "")
    if not cookie_string:
        return None, "No cookies were extracted"

    return cookie_string, None


# ---------------------------------------------------------------------------
# Twitch auth-token cookie extraction
# ---------------------------------------------------------------------------

# A Twitch auth-token is 30 lowercase letters and digits. Anything else (a
# value decrypted with the wrong key, a truncated or prefixed value) is not a
# token, and is refused here rather than stored and sent on every stream launch.
_TWITCH_TOKEN_RE = re.compile(r"[a-z0-9]{30}")


def is_twitch_auth_token(value: object) -> bool:
    """True when ``value`` has the shape of a Twitch ``auth-token`` cookie."""
    return isinstance(value, str) and _TWITCH_TOKEN_RE.fullmatch(value) is not None


def _is_twitch_host(host: object) -> bool:
    """True for twitch.tv and its subdomains (exact or dot-suffix, never substring)."""
    if not isinstance(host, str):
        return False
    host = host.lower().lstrip(".")
    return host == "twitch.tv" or host.endswith(".twitch.tv")


def _read_twitch_firefox(db_path: str) -> str | None:
    """Read auth-token cookie from a Firefox cookie database for .twitch.tv."""
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".sqlite")
    os.close(tmp_fd)
    try:
        shutil.copy2(db_path, tmp_path)
        conn = sqlite3.connect(tmp_path)
        try:
            rows = conn.execute(
                "SELECT host, value FROM moz_cookies WHERE name = 'auth-token'"
            ).fetchall()
        finally:
            conn.close()
        for host, value in rows:
            if _is_twitch_host(host) and is_twitch_auth_token(value):
                return str(value)
    except Exception as e:
        logger.error(f"Failed to read Twitch cookie from Firefox: {e}")
    finally:
        os.unlink(tmp_path)
    return None


def _read_twitch_chromium(db_path: str, keyring_label: str) -> str | None:
    """Read auth-token cookie from a Chromium cookie database for .twitch.tv."""
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".sqlite")
    os.close(tmp_fd)
    try:
        key = _get_chromium_key(keyring_label)
        shutil.copy2(db_path, tmp_path)
        conn = sqlite3.connect(tmp_path)
        try:
            rows = conn.execute(
                "SELECT host_key, encrypted_value, value FROM cookies WHERE name = 'auth-token'"
            ).fetchall()
        finally:
            conn.close()
        for host_key, encrypted_value, plain_value in rows:
            if not _is_twitch_host(host_key):
                continue
            token = plain_value or _decrypt_chromium_value(encrypted_value or b"", key, host_key)
            if is_twitch_auth_token(token):
                return str(token)
    except Exception as e:
        logger.error(f"Failed to read Twitch cookie from Chromium: {e}")
    finally:
        os.unlink(tmp_path)
    return None


def _read_twitch_token_via_ytdlp(browser_name: str) -> str | None:
    """Extract Twitch auth-token using yt-dlp (handles Firefox encryption)."""
    try:
        from yt_dlp.cookies import extract_cookies_from_browser

        jar = extract_cookies_from_browser(browser_name)
        for cookie in jar:
            if cookie.name == "auth-token" and cookie.domain.endswith(".twitch.tv"):
                return str(cookie.value)
    except Exception as e:
        logger.debug(f"yt-dlp Twitch cookie extraction failed for {browser_name}: {e}")
    return None


def extract_twitch_auth_token() -> str | None:
    """Extract the Twitch auth-token cookie from any available browser.

    Tries all detected browsers and returns the first valid token found.
    Returns None if no token could be found. A value that does not look like
    a token is never returned, whichever reader produced it.
    """
    if _is_flatpak():
        return _extract_twitch_auth_token_flatpak()

    browsers = _detect_available_browsers()
    for _browser_id, _display_name, browser_type, db_path, keyring_label in browsers:
        try:
            # Try yt-dlp first (handles encrypted Firefox cookies)
            token = _read_twitch_token_via_ytdlp(_browser_id)
            if is_twitch_auth_token(token):
                logger.info(f"Found Twitch auth-token in {_display_name} via yt-dlp")
                return token
            # Fallback to direct SQLite reading
            if browser_type == "firefox":
                token = _read_twitch_firefox(db_path)
            else:
                token = _read_twitch_chromium(db_path, keyring_label)
            if is_twitch_auth_token(token):
                logger.info(f"Found Twitch auth-token in {_display_name}")
                return token
            if token:
                logger.warning(f"Ignored a malformed Twitch auth-token from {_display_name}")
        except Exception as e:
            logger.debug(f"Could not read Twitch cookie from {_display_name}: {e}")
    return None


_TWITCH_HOST_SCRIPT = r"""
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import configparser

# Keep in step with is_twitch_auth_token() and _is_twitch_host() in the app.
TOKEN_RE = re.compile(r"[a-z0-9]{30}")

def is_token(value):
    return isinstance(value, str) and TOKEN_RE.fullmatch(value) is not None

def is_twitch_host(host):
    if not isinstance(host, str):
        return False
    host = host.lower().lstrip(".")
    return host == "twitch.tv" or host.endswith(".twitch.tv")

BROWSERS = [
    ("chrome", "Google Chrome", "chromium",
     [".config/google-chrome/Default/Cookies",
      ".config/google-chrome/Profile 1/Cookies"],
     "Chrome Safe Storage"),
    ("chromium", "Chromium", "chromium",
     [".config/chromium/Default/Cookies"], "Chromium Safe Storage"),
    ("brave", "Brave", "chromium",
     [".config/BraveSoftware/Brave-Browser/Default/Cookies"],
     "Brave Safe Storage"),
    ("vivaldi", "Vivaldi", "chromium",
     [".config/vivaldi/Default/Cookies"], "Vivaldi Safe Storage"),
    ("opera", "Opera", "chromium",
     [".config/opera/Cookies"], "Opera Safe Storage"),
    ("firefox", "Firefox", "firefox", [], ""),
    ("librewolf", "LibreWolf", "firefox", [], ""),
]

def find_firefox_cookies(browser_id):
    home = os.path.expanduser("~")
    if browser_id == "firefox":
        profiles_dir = os.path.join(home, ".mozilla/firefox")
    elif browser_id == "librewolf":
        profiles_dir = os.path.join(home, ".librewolf")
    else:
        return None
    if not os.path.isdir(profiles_dir):
        return None
    profiles_ini = os.path.join(profiles_dir, "profiles.ini")
    candidates = []
    if os.path.exists(profiles_ini):
        config = configparser.ConfigParser()
        config.read(profiles_ini)
        for section in config.sections():
            if section.startswith("Install"):
                path = config.get(section, "Default", fallback="")
                if path:
                    candidates.append(os.path.join(profiles_dir, path))
        for section in config.sections():
            if section.startswith("Profile"):
                if config.get(section, "Default", fallback="0") == "1":
                    path = config.get(section, "Path", fallback="")
                    is_rel = config.get(section, "IsRelative", fallback="1") == "1"
                    if path:
                        full = os.path.join(profiles_dir, path) if is_rel else path
                        if full not in candidates:
                            candidates.append(full)
    try:
        for entry in sorted(os.listdir(profiles_dir)):
            full = os.path.join(profiles_dir, entry)
            if os.path.isdir(full) and (
                entry.endswith(".default-release") or entry.endswith(".default")
            ):
                if full not in candidates:
                    candidates.append(full)
    except OSError:
        pass
    for profile_dir in candidates:
        cookies_path = os.path.join(profile_dir, "cookies.sqlite")
        if os.path.exists(cookies_path):
            return cookies_path
    return None

def find_chromium_cookies(cookie_paths):
    home = os.path.expanduser("~")
    for rel_path in cookie_paths:
        full = os.path.join(home, rel_path)
        if os.path.exists(full):
            return full
    return None

def read_firefox_token(db_path):
    fd, tmp = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    try:
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(tmp)
        try:
            rows = conn.execute(
                "SELECT host, value FROM moz_cookies WHERE name='auth-token'"
            ).fetchall()
        finally:
            conn.close()
        for host, value in rows:
            if is_twitch_host(host) and is_token(value):
                return value
    finally:
        os.unlink(tmp)
    return None

import hashlib

def read_chromium_token(db_path, keyring_label):
    try:
        password = None
        try:
            import secretstorage
            connection = secretstorage.dbus_init()
            collection = secretstorage.get_default_collection(connection)
            if collection.is_locked():
                collection.unlock()
            for item in collection.get_all_items():
                label = item.get_label()
                if label == keyring_label or label.endswith(f"/{keyring_label}"):
                    password = item.get_secret().decode("utf-8")
                    break
        except Exception:
            pass
        if password is None:
            try:
                import keyring as kr
                browser_name = keyring_label.replace(" Safe Storage", "")
                password = kr.get_password(keyring_label, browser_name)
            except Exception:
                pass
        if password is None:
            return None
        key = hashlib.pbkdf2_hmac("sha1", password.encode("utf-8"), b"saltysalt", 1, dklen=16)
    except Exception:
        return None
    fd, tmp = tempfile.mkstemp(suffix=".sqlite")
    os.close(fd)
    try:
        shutil.copy2(db_path, tmp)
        conn = sqlite3.connect(tmp)
        try:
            rows = conn.execute(
                "SELECT host_key, encrypted_value, value FROM cookies WHERE name='auth-token'"
            ).fetchall()
        finally:
            conn.close()
        for host_key, enc_val, plain_val in rows:
            if not is_twitch_host(host_key):
                continue
            token = plain_val or decrypt(enc_val, key, host_key)
            if is_token(token):
                return token
    finally:
        os.unlink(tmp)
    return None

def decrypt(enc_val, key, host_key):
    # Mirrors _decrypt_chromium_value() in the app: strict padding, strict
    # UTF-8, and the SHA-256(host_key) prefix of Chrome 130+ recognised by
    # content. A wrong key must give None, never noise.
    if not enc_val or enc_val[:3] not in (b"v10", b"v11"):
        return None
    enc_val = enc_val[3:]
    if len(enc_val) < 16:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        dec = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
        decrypted = dec.update(enc_val) + dec.finalize()
        pad_len = decrypted[-1]
        if not 1 <= pad_len <= 16 or decrypted[-pad_len:] != bytes([pad_len]) * pad_len:
            return None
        decrypted = decrypted[:-pad_len]
        host_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
        if decrypted.startswith(host_hash):
            decrypted = decrypted[len(host_hash):]
        return decrypted.decode("utf-8")
    except Exception:
        return None

def read_token(bid, btype, paths, klabel):
    if btype == "firefox":
        db = find_firefox_cookies(bid)
        return read_firefox_token(db) if db else None
    db = find_chromium_cookies(paths)
    return read_chromium_token(db, klabel) if db else None

for bid, name, btype, paths, klabel in BROWSERS:
    # One browser failing (corrupt database, missing module, locked file)
    # must not stop the others from being tried.
    try:
        token = read_token(bid, btype, paths, klabel)
    except Exception:
        continue
    if is_token(token):
        print(json.dumps({"token": token}))
        sys.exit(0)
print(json.dumps({"token": None}))
"""


def _extract_twitch_auth_token_flatpak() -> str | None:
    """Extract Twitch auth-token in Flatpak by running script on host."""
    output = _run_on_host(["python3", "-c", _TWITCH_HOST_SCRIPT], timeout=15)
    if not output:
        return None
    try:
        result = json.loads(output)
    except json.JSONDecodeError:
        return None
    # The host script validates too, but its output is only text on a pipe:
    # check again before the value can be stored.
    token = result.get("token") if isinstance(result, dict) else None
    return token if is_twitch_auth_token(token) else None
