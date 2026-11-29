"""Reading the Twitch auth-token cookie out of a browser's cookie store.

The token is stored once and then sent as a header on every Twitch stream
launch, so a value that is not a token must never get that far. Everything
here runs on synthetic blobs and SQLite files built in tmp_path: no real
browser profile and no keyring is read.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from livestream_list.gui import youtube_login
from livestream_list.gui.youtube_login import (
    _decrypt_chromium_value,
    _read_twitch_chromium,
    _read_twitch_firefox,
    extract_twitch_auth_token,
    is_twitch_auth_token,
)

TOKEN = "abcdefghij0123456789abcdefghij"  # the shape of a Twitch auth-token
HOST = ".twitch.tv"


def _key(password: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1, dklen=16)


def _encrypt(plain: bytes, password: bytes, version: bytes = b"v11") -> bytes:
    """Encrypt the way Chromium on Linux does: AES-128-CBC, IV of 16 spaces, PKCS7."""
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    padder = padding.PKCS7(128).padder()
    data = padder.update(plain) + padder.finalize()
    encryptor = Cipher(algorithms.AES(_key(password)), modes.CBC(b" " * 16)).encryptor()
    return version + encryptor.update(data) + encryptor.finalize()


def _with_host_hash(value: bytes, host: str = HOST) -> bytes:
    """Chrome 130+ (cookie DB version 24) puts SHA-256(host_key) before the value."""
    return hashlib.sha256(host.encode()).digest() + value


# --- token shape -------------------------------------------------------------


def test_a_real_token_shape_is_accepted() -> None:
    assert is_twitch_auth_token(TOKEN)


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        42,
        TOKEN[:-1],
        TOKEN + "a",
        TOKEN.upper(),
        TOKEN[:-1] + "\n",
        "�" * 30,
        "x" * 32 + TOKEN,  # an undecoded host-hash prefix in front of the token
        "abcdefghij0123456789abcdefghi ",
        "abcdefghij-0123456789_abcdefgh",
    ],
)
def test_anything_else_is_not_a_token(value: object) -> None:
    assert not is_twitch_auth_token(value)


# --- decryption --------------------------------------------------------------


@pytest.mark.parametrize("version", [b"v10", b"v11"])
def test_host_hash_prefix_is_stripped_for_both_versions(version: bytes) -> None:
    blob = _encrypt(_with_host_hash(TOKEN.encode()), b"secret", version)
    assert _decrypt_chromium_value(blob, _key(b"secret"), HOST) == TOKEN


@pytest.mark.parametrize("version", [b"v10", b"v11"])
def test_values_without_the_prefix_are_returned_whole(version: bytes) -> None:
    """Before Chrome 130 there is no prefix; a long value must not lose 32 characters."""
    long_value = "A" * 10 + "B" * 30
    blob = _encrypt(long_value.encode(), b"secret", version)
    assert _decrypt_chromium_value(blob, _key(b"secret"), HOST) == long_value

    blob = _encrypt(TOKEN.encode(), b"secret", version)
    assert _decrypt_chromium_value(blob, _key(b"secret"), HOST) == TOKEN


def test_the_wrong_key_yields_nothing() -> None:
    """A keyring entry that does not match the cookie DB must not produce a "token"."""
    wrong = _key(b"some-other-keyring-secret")
    accepted = 0
    for i in range(500):
        password = hashlib.sha256(f"pw{i}".encode()).digest()[:8]
        value = hashlib.sha256(f"value{i}".encode()).hexdigest()[:30].encode()
        blob = _encrypt(_with_host_hash(value), password)
        if _decrypt_chromium_value(blob, wrong, HOST):
            accepted += 1
    assert accepted == 0


def test_unencrypted_and_empty_values() -> None:
    key = _key(b"secret")
    assert _decrypt_chromium_value(b"", key, HOST) == ""
    assert _decrypt_chromium_value(b"plain-value", key, HOST) == "plain-value"
    assert _decrypt_chromium_value(b"v11short", key, HOST) == ""


# --- reading the cookie databases --------------------------------------------


def _chromium_db(path: Path, rows: list[tuple[str, str, bytes, str]]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value BLOB, value TEXT)"
    )
    conn.executemany("INSERT INTO cookies VALUES (?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return str(path)


def _firefox_db(path: Path, rows: list[tuple[str, str, str]]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE moz_cookies (host TEXT, name TEXT, value TEXT)")
    conn.executemany("INSERT INTO moz_cookies VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return str(path)


def test_chromium_token_is_decrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blob = _encrypt(_with_host_hash(TOKEN.encode()), b"secret")
    db = _chromium_db(tmp_path / "Cookies", [(HOST, "auth-token", blob, "")])
    monkeypatch.setattr(youtube_login, "_get_chromium_key", lambda label: _key(b"secret"))

    assert _read_twitch_chromium(db, "Chrome Safe Storage") == TOKEN


def test_chromium_garbage_from_a_wrong_key_is_not_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blob = _encrypt(_with_host_hash(TOKEN.encode()), b"the-real-secret")
    db = _chromium_db(tmp_path / "Cookies", [(HOST, "auth-token", blob, "")])
    monkeypatch.setattr(youtube_login, "_get_chromium_key", lambda label: _key(b"stale-entry"))

    assert _read_twitch_chromium(db, "Chrome Safe Storage") is None


def test_chromium_ignores_lookalike_hosts_and_malformed_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forged = "f" * 30
    db = _chromium_db(
        tmp_path / "Cookies",
        [
            (".nottwitch.tv", "auth-token", b"", forged),
            (".twitch.tv.evil.example", "auth-token", b"", forged),
            (HOST, "auth-token", b"", "not a token"),
            ("www.twitch.tv", "auth-token", b"", TOKEN),
        ],
    )
    monkeypatch.setattr(youtube_login, "_get_chromium_key", lambda label: _key(b"secret"))

    assert _read_twitch_chromium(db, "Chrome Safe Storage") == TOKEN


def test_firefox_ignores_lookalike_hosts_and_malformed_rows(tmp_path: Path) -> None:
    db = _firefox_db(
        tmp_path / "cookies.sqlite",
        [
            (".nottwitch.tv", "auth-token", "f" * 30),
            (HOST, "auth-token", "<html>captive portal</html>"),
            (HOST, "auth-token", TOKEN),
        ],
    )
    assert _read_twitch_firefox(db) == TOKEN

    only_bad = _firefox_db(tmp_path / "bad.sqlite", [(HOST, "auth-token", "nope")])
    assert _read_twitch_firefox(only_bad) is None


# --- trying every browser ----------------------------------------------------


def _fake_browsers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(youtube_login, "_is_flatpak", lambda: False)
    monkeypatch.setattr(
        youtube_login,
        "_detect_available_browsers",
        lambda: [
            ("chrome", "Google Chrome", "chromium", "/nonexistent/chrome", "Chrome Safe Storage"),
            ("firefox", "Firefox", "firefox", "/nonexistent/firefox", ""),
        ],
    )


def test_a_malformed_token_from_one_browser_does_not_stop_the_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_browsers(monkeypatch)
    monkeypatch.setattr(youtube_login, "_read_twitch_token_via_ytdlp", lambda browser: None)
    monkeypatch.setattr(youtube_login, "_read_twitch_chromium", lambda db, label: "��garbage�")
    monkeypatch.setattr(youtube_login, "_read_twitch_firefox", lambda db: TOKEN)

    assert extract_twitch_auth_token() == TOKEN


def test_a_failing_browser_does_not_stop_the_search(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_browsers(monkeypatch)

    def ytdlp(browser: str) -> str | None:
        if browser == "chrome":
            raise RuntimeError("keyring is locked")
        return TOKEN

    monkeypatch.setattr(youtube_login, "_read_twitch_token_via_ytdlp", ytdlp)
    monkeypatch.setattr(youtube_login, "_read_twitch_chromium", lambda db, label: None)

    assert extract_twitch_auth_token() == TOKEN


def test_no_token_is_returned_when_every_source_is_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_browsers(monkeypatch)
    monkeypatch.setattr(youtube_login, "_read_twitch_token_via_ytdlp", lambda browser: "x" * 62)
    monkeypatch.setattr(youtube_login, "_read_twitch_chromium", lambda db, label: "y" * 29)
    monkeypatch.setattr(youtube_login, "_read_twitch_firefox", lambda db: "")

    assert extract_twitch_auth_token() is None


# --- Flatpak: the script that runs on the host -------------------------------


def test_flatpak_result_is_validated_before_it_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(youtube_login, "_is_flatpak", lambda: True)

    monkeypatch.setattr(
        youtube_login, "_run_on_host", lambda args, timeout=30: json.dumps({"token": "garbage"})
    )
    assert extract_twitch_auth_token() is None

    monkeypatch.setattr(
        youtube_login, "_run_on_host", lambda args, timeout=30: json.dumps({"token": TOKEN})
    )
    assert extract_twitch_auth_token() == TOKEN

    monkeypatch.setattr(youtube_login, "_run_on_host", lambda args, timeout=30: "[1, 2]")
    assert extract_twitch_auth_token() is None


def _run_host_script(home: Path) -> dict[str, object]:
    """Run the Flatpak host script against a synthetic home directory.

    The session bus address is pointed at nothing and the keyring library is
    given its null backend, so the script cannot reach a real keyring.
    """
    env = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", ""),
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/bus",
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    for name in ("LD_LIBRARY_PATH", "SYSTEMROOT"):
        if name in os.environ:
            env[name] = os.environ[name]
    result = subprocess.run(
        [sys.executable, "-c", youtube_login._TWITCH_HOST_SCRIPT],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed = json.loads(result.stdout)
    assert isinstance(parsed, dict)
    return parsed


@pytest.mark.skipif(sys.platform == "win32", reason="the host script is the Flatpak (Linux) path")
def test_host_script_survives_a_broken_browser_and_finds_the_next(tmp_path: Path) -> None:
    home = tmp_path / "home"
    # Chrome: a cookie file that is not a database at all.
    chrome = home / ".config/google-chrome/Default/Cookies"
    chrome.parent.mkdir(parents=True)
    chrome.write_bytes(b"not a sqlite database")
    # Firefox: likewise corrupt. This used to abort the script with a traceback.
    firefox = home / ".mozilla/firefox/abcd.default-release/cookies.sqlite"
    firefox.parent.mkdir(parents=True)
    firefox.write_bytes(b"not a sqlite database")
    # LibreWolf: healthy, with the token.
    _firefox_db(
        home / ".librewolf/efgh.default-release/cookies.sqlite", [(HOST, "auth-token", TOKEN)]
    )

    assert _run_host_script(home) == {"token": TOKEN}


@pytest.mark.skipif(sys.platform == "win32", reason="the host script is the Flatpak (Linux) path")
def test_host_script_rejects_values_that_are_not_tokens(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _firefox_db(
        home / ".mozilla/firefox/abcd.default-release/cookies.sqlite",
        [
            (HOST, "auth-token", "��garbage"),
            (".nottwitch.tv", "auth-token", "f" * 30),
        ],
    )

    assert _run_host_script(home) == {"token": None}
