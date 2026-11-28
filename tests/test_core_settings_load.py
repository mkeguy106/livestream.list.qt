"""Loading and saving settings must never lose stored logins or stop the app starting."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from livestream_list.core import credential_store
from livestream_list.core import settings as settings_module
from livestream_list.core.models import LaunchMethod, StreamQuality
from livestream_list.core.settings import Settings, StreamlinkSettings

SERVICE = credential_store.SERVICE_NAME


class FakeKeyring:
    """In-memory stand-in for the system keyring. The real one is never touched."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.fail_writes = False
        self.fail_reads = False
        self.broken = False

    def get_keyring(self) -> object:
        return self

    def set_password(self, service: str, key: str, value: str) -> None:
        if self.broken:
            raise RuntimeError("no keyring daemon")
        if self.fail_writes and key != "_probe":
            raise RuntimeError("wallet locked")
        self.store[key] = value

    def get_password(self, service: str, key: str) -> str | None:
        if self.broken:
            raise RuntimeError("no keyring daemon")
        if self.fail_reads and key != "_probe":
            raise RuntimeError("wallet locked")
        return self.store.get(key)

    def delete_password(self, service: str, key: str) -> None:
        if self.broken:
            raise RuntimeError("no keyring daemon")
        self.store.pop(key, None)

    def secrets(self) -> dict[str, str]:
        return {k: v for k, v in self.store.items() if k != "_probe"}


@pytest.fixture
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> FakeKeyring:
    import keyring

    fake = FakeKeyring()
    monkeypatch.setattr(keyring, "get_keyring", fake.get_keyring)
    monkeypatch.setattr(keyring, "set_password", fake.set_password)
    monkeypatch.setattr(keyring, "get_password", fake.get_password)
    monkeypatch.setattr(keyring, "delete_password", fake.delete_password)
    monkeypatch.setattr(credential_store, "_keyring_available", None)
    monkeypatch.setattr(credential_store, "_keyring_checked_at", 0.0, raising=False)
    monkeypatch.setattr(settings_module, "LOAD_PROBLEMS", [], raising=False)
    return fake


def _logged_in_settings() -> Settings:
    settings = Settings()
    settings.hide_offline = True
    settings.twitch.access_token = "TW_AT"
    settings.twitch.refresh_token = "TW_RT"
    settings.twitch.browser_auth_token = "TW_BAT"
    settings.youtube.cookies = "YT_COOKIES"
    settings.kick.access_token = "KICK_AT"
    settings.kick.refresh_token = "KICK_RT"
    return settings


ALL_SECRETS = {
    "twitch_access_token": "TW_AT",
    "twitch_refresh_token": "TW_RT",
    "twitch_browser_auth_token": "TW_BAT",
    "youtube_cookies": "YT_COOKIES",
    "kick_access_token": "KICK_AT",
    "kick_refresh_token": "KICK_RT",
}


# --- A damaged settings file must not cost the user their logins ------------------------------


def test_corrupt_file_keeps_logins_and_a_copy(
    tmp_path: Path, fake_keyring: FakeKeyring, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "settings.json"
    _logged_in_settings().save(path)
    assert fake_keyring.secrets() == ALL_SECRETS
    good = path.read_text()
    damaged = good[: len(good) // 2]
    path.write_text(damaged)

    with caplog.at_level(logging.ERROR):
        loaded = Settings.load(path)

    # Preferences are gone, but the logins were read back from the keyring.
    assert loaded.hide_offline is False
    assert loaded.twitch.access_token == "TW_AT"
    assert loaded.kick.refresh_token == "KICK_RT"
    assert loaded.youtube.cookies == "YT_COOKIES"
    # The unreadable file was kept for the user, not silently overwritten.
    backups = list(tmp_path.glob("settings.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text() == damaged
    assert any("settings" in r.getMessage().lower() for r in caplog.records)
    assert settings_module.LOAD_PROBLEMS

    loaded.save(path)
    assert fake_keyring.secrets() == ALL_SECRETS


def test_second_load_after_corruption_still_has_logins(
    tmp_path: Path, fake_keyring: FakeKeyring
) -> None:
    """main() loads settings and so does Application: both must see the logins."""
    path = tmp_path / "settings.json"
    _logged_in_settings().save(path)
    path.write_text("{ not json")

    Settings.load(path)
    second = Settings.load(path)

    assert second.twitch.access_token == "TW_AT"
    second.save(path)
    assert fake_keyring.secrets() == ALL_SECRETS


def test_missing_file_does_not_wipe_the_keyring(tmp_path: Path, fake_keyring: FakeKeyring) -> None:
    path = tmp_path / "settings.json"
    _logged_in_settings().save(path)
    path.unlink()

    loaded = Settings.load(path)
    loaded.save(path)

    assert loaded.twitch.refresh_token == "TW_RT"
    assert fake_keyring.secrets() == ALL_SECRETS


def test_fresh_settings_object_never_deletes_stored_logins(
    tmp_path: Path, fake_keyring: FakeKeyring
) -> None:
    """A Settings() that never saw the secrets has no business deleting them."""
    path = tmp_path / "settings.json"
    _logged_in_settings().save(path)

    Settings().save(tmp_path / "other.json")

    assert fake_keyring.secrets() == ALL_SECRETS


def test_unreadable_keyring_at_load_does_not_delete_on_save(
    tmp_path: Path, fake_keyring: FakeKeyring
) -> None:
    path = tmp_path / "settings.json"
    _logged_in_settings().save(path)

    fake_keyring.fail_reads = True
    loaded = Settings.load(path)
    assert loaded.twitch.access_token == ""
    fake_keyring.fail_reads = False
    loaded.save(path)

    assert fake_keyring.secrets() == ALL_SECRETS


def test_logout_still_removes_the_secret(tmp_path: Path, fake_keyring: FakeKeyring) -> None:
    path = tmp_path / "settings.json"
    _logged_in_settings().save(path)

    loaded = Settings.load(path)
    # What the Accounts tab does on "Log out" of Kick.
    loaded.kick.access_token = ""
    loaded.kick.refresh_token = ""
    loaded.save(path)

    expected = {k: v for k, v in ALL_SECRETS.items() if not k.startswith("kick_")}
    assert fake_keyring.secrets() == expected
    assert Settings.load(path).kick.access_token == ""


def test_login_then_logout_in_one_session_removes_the_secret(
    tmp_path: Path, fake_keyring: FakeKeyring
) -> None:
    path = tmp_path / "settings.json"
    settings = Settings.load(path)
    settings.twitch.access_token = "NEW"
    settings.save(path)
    assert fake_keyring.secrets() == {"twitch_access_token": "NEW"}

    settings.twitch.access_token = ""
    settings.save(path)

    assert fake_keyring.secrets() == {}


def test_secrets_are_not_written_to_the_file_when_the_keyring_works(
    tmp_path: Path, fake_keyring: FakeKeyring
) -> None:
    path = tmp_path / "settings.json"
    _logged_in_settings().save(path)
    text = path.read_text()
    for value in ALL_SECRETS.values():
        assert value not in text


# --- Finding 8: the file fallback is newer than a stale keyring entry --------------------------


def test_file_fallback_secret_beats_stale_keyring_entry(
    tmp_path: Path, fake_keyring: FakeKeyring
) -> None:
    path = tmp_path / "settings.json"
    settings = Settings()
    settings.kick.access_token = "OLD_AT"
    settings.kick.refresh_token = "OLD_RT"
    settings.save(path)

    # A token refresh while the keyring rejects writes falls back to the file.
    fake_keyring.fail_writes = True
    settings.kick.access_token = "NEW_AT"
    settings.kick.refresh_token = "NEW_RT"
    settings.save(path)
    assert "NEW_RT" in path.read_text()
    assert fake_keyring.store["kick_refresh_token"] == "OLD_RT"

    fake_keyring.fail_writes = False
    restarted = Settings.load(path)

    assert restarted.kick.refresh_token == "NEW_RT"
    assert restarted.kick.access_token == "NEW_AT"
    # ...and the newer value has been moved into the keyring and out of the file.
    assert fake_keyring.store["kick_refresh_token"] == "NEW_RT"
    assert "NEW_RT" not in path.read_text()


def test_keyring_probe_is_retried_after_a_failure(
    fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(credential_store, "_monotonic", lambda: now[0], raising=False)
    fake_keyring.broken = True
    assert credential_store.is_available() is False

    fake_keyring.broken = False
    # Not hammered: a failed probe is remembered for a short while.
    assert credential_store.is_available() is False
    now[0] += credential_store.PROBE_RETRY_SECONDS + 1
    assert credential_store.is_available() is True


def test_keyring_coming_back_mid_session_does_not_delete_logins(
    tmp_path: Path, fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(credential_store, "_monotonic", lambda: now[0], raising=False)
    path = tmp_path / "settings.json"
    _logged_in_settings().save(path)

    fake_keyring.broken = True
    monkeypatch.setattr(credential_store, "_keyring_available", None)
    loaded = Settings.load(path)
    assert loaded.twitch.access_token == ""

    fake_keyring.broken = False
    now[0] += credential_store.PROBE_RETRY_SECONDS + 1
    loaded.save(path)

    assert fake_keyring.secrets() == ALL_SECRETS


# --- Finding 4: nothing in the file may stop the app from starting ---------------------------


@pytest.mark.parametrize(
    "content",
    [
        {"streamlink": {"default_quality": "1440p"}},
        {"streamlink": {"kick_launch_method": "mpv"}},
        {"streamlink": None},
        {"chat": {"builtin": None}},
        {"chat": None},
        {"chat": {"builtin": {"window": None, "dark_colors": 3}, "logging": "x"}},
        {"notifications": []},
        {"window": "big"},
        {"performance": 7},
        {"twitch": None, "youtube": [], "kick": "x", "chaturbate": 1},
        {"channel_info": None, "channel_icons": None, "logging": None},
        [],
        "just a string",
        None,
    ],
)
def test_odd_but_valid_json_never_raises(
    tmp_path: Path, fake_keyring: FakeKeyring, content: Any
) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(content))

    loaded = Settings.load(path)

    assert isinstance(loaded.streamlink, StreamlinkSettings)
    assert isinstance(loaded.streamlink.default_quality, StreamQuality)
    assert isinstance(loaded.streamlink.kick_launch_method, LaunchMethod)
    loaded.save(path)  # and it can be written back
    Settings.load(path)


def test_non_utf8_file_does_not_raise(tmp_path: Path, fake_keyring: FakeKeyring) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(b'{"hide_offline": true, "x": "\xff\xfe"}')

    loaded = Settings.load(path)

    assert loaded.hide_offline is False
    assert list(tmp_path.glob("settings.json.corrupt-*"))


def test_unknown_enum_value_keeps_the_rest_of_the_section(
    tmp_path: Path, fake_keyring: FakeKeyring
) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"streamlink": {"default_quality": "1440p", "player": "vlc"}}))

    loaded = Settings.load(path)

    assert loaded.streamlink.default_quality == StreamQuality.SOURCE
    assert loaded.streamlink.player == "vlc"
    # A file that merely has an unknown value is not "corrupt".
    assert not list(tmp_path.glob("settings.json.corrupt-*"))


def test_wrong_typed_values_fall_back_to_defaults(
    tmp_path: Path, fake_keyring: FakeKeyring
) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "hide_offline": "yes",
                "font_size": "big",
                "custom_theme_slug": 7,
                "streamlink": {"player": ["mpv"], "twitch_turbo": "no", "record_directory": None},
                "notifications": {"excluded_channels": "twitch:a", "platform_filter": [1, "kick"]},
                "window": {"x": "left", "y": 40},
                "chat": {
                    "url_type": "popout",
                    "builtin": {"blocked_users": {"a": 1}, "user_nicknames": ["x"]},
                },
                "twitch": {"access_token": 12345, "login_name": ["me"]},
            }
        )
    )

    loaded = Settings.load(path)

    assert loaded.hide_offline is False
    assert loaded.font_size == 0
    assert loaded.custom_theme_slug == ""
    assert loaded.streamlink.player == "mpv"
    assert loaded.streamlink.twitch_turbo is True
    assert loaded.streamlink.record_directory == ""
    assert loaded.notifications.excluded_channels == []
    assert loaded.notifications.platform_filter == ["kick"]
    assert loaded.window.x is None
    assert loaded.window.y == 40
    assert loaded.chat.url_type == 0
    assert loaded.chat.builtin.blocked_users == []
    assert loaded.chat.builtin.user_nicknames == {}
    assert loaded.twitch.access_token == ""
    assert loaded.twitch.login_name == ""


def test_older_streamlink_section_gets_current_defaults() -> None:
    """Keys missing from an older file take the dataclass defaults, not blanks."""
    loaded = Settings._from_dict({"streamlink": {"player": "vlc"}})
    defaults = StreamlinkSettings()

    assert loaded.streamlink.player == "vlc"
    assert loaded.streamlink.twitch_turbo == defaults.twitch_turbo
    assert loaded.streamlink.player_args == defaults.player_args
    assert loaded.streamlink.additional_args == defaults.additional_args


def test_explicitly_blank_streamlink_values_are_kept() -> None:
    loaded = Settings._from_dict(
        {"streamlink": {"player_args": "", "additional_args": "", "twitch_turbo": False}}
    )

    assert loaded.streamlink.player_args == ""
    assert loaded.streamlink.additional_args == ""
    assert loaded.streamlink.twitch_turbo is False


def test_list_and_dict_fields_only_hold_strings() -> None:
    """The type repair in _from_dict relies on this; a new list[int] field must update it."""
    from dataclasses import fields, is_dataclass

    def walk(obj: Any) -> None:
        for f in fields(obj):
            value = getattr(obj, f.name)
            if is_dataclass(value):
                walk(value)
            elif isinstance(value, list):
                assert "list[str]" in str(f.type), f.name
            elif isinstance(value, dict):
                assert "dict[str, str]" in str(f.type), f.name

    walk(Settings())
