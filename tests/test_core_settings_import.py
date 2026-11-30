"""apply_imported_settings: what an export file may and may not change."""

from __future__ import annotations

import copy
from dataclasses import fields, is_dataclass
from enum import Enum
from typing import Any

import pytest
from test_settings import _make_non_default_settings

from livestream_list.core.models import LaunchMethod, SortMode, StreamQuality, UIStyle
from livestream_list.core.settings import (
    _IMPORT_EXCLUDED,
    _IMPORT_INT_RANGES,
    _IMPORT_LOCAL_STATE,
    LoggingSettings,
    Settings,
    ThemeMode,
    apply_imported_settings,
)


def _leaves(obj: Any, prefix: str = "") -> dict[str, Any]:
    """Every non-dataclass field of a settings tree, by dotted name."""
    out: dict[str, Any] = {}
    for f in fields(obj):
        value = getattr(obj, f.name)
        if is_dataclass(value):
            out.update(_leaves(value, f"{prefix}{f.name}."))
        else:
            out[prefix + f.name] = value
    return out


def _objects(obj: Any, prefix: str = "") -> dict[str, int]:
    """Identity of every sub-object, list and dict in a settings tree."""
    out: dict[str, int] = {prefix or "<root>": id(obj)}
    for f in fields(obj):
        value = getattr(obj, f.name)
        if is_dataclass(value):
            out.update(_objects(value, f"{prefix}{f.name}."))
        elif isinstance(value, (list, dict)):
            out[prefix + f.name] = id(value)
    return out


def _export(settings: Settings) -> dict[str, Any]:
    """What the export dialog writes, as far as apply_imported_settings cares."""
    return settings._to_dict(exclude_secrets=False)


def _source() -> Settings:
    source = _make_non_default_settings()
    source.auto_launch_only = True
    source.chaturbate.login_name = "(logged in)"
    source.logging = LoggingSettings(
        enabled=False, log_directory="/mnt/usb/logs", log_level="DEBUG"
    )
    source.streamlink.chaturbate_launch_method = LaunchMethod.STREAMLINK
    source.streamlink.preview_on_hover = False
    source.streamlink.preview_audio = True
    source.streamlink.auto_play_enabled = False
    source.chat.builtin.show_sub_anniversary_banner = False
    source.chat.builtin.dismissed_sub_anniversaries = {"twitch:a": "2026-12-01"}
    return source


def test_every_preference_is_copied_and_nothing_else() -> None:
    source = _source()
    target = Settings()
    defaults = _leaves(Settings())

    apply_imported_settings(target, _export(source))

    wanted = _leaves(source)
    got = _leaves(target)
    for name, value in got.items():
        if name in _IMPORT_EXCLUDED or name in _IMPORT_LOCAL_STATE:
            assert value == defaults[name], f"{name} must not be imported"
        else:
            assert value == wanted[name], f"{name} was not imported"
    # The source really does differ from the defaults for the fields that matter.
    changed = [n for n in got if wanted[n] != defaults[n]]
    assert len(changed) > 90


def test_sub_objects_and_containers_keep_their_identity() -> None:
    """Launchers, the notifier and API clients hold references to these objects."""
    target = Settings()
    streamlink, notifications, chat = target.streamlink, target.notifications, target.chat
    before = _objects(target)

    apply_imported_settings(target, _export(_source()))

    assert _objects(target) == before
    assert target.streamlink is streamlink
    assert target.notifications is notifications
    assert target.chat is chat
    # ...and the values did arrive through those same objects.
    assert streamlink.default_quality == StreamQuality.P720
    assert notifications.excluded_channels == ["twitch:ignored"]
    assert chat.builtin.user_nicknames == {"twitch:user1": "Buddy"}


def test_imported_containers_are_copies_of_the_file_data() -> None:
    data = {"notifications": {"excluded_channels": ["twitch:a"]}}
    target = Settings()

    apply_imported_settings(target, data)
    data["notifications"]["excluded_channels"].append("twitch:b")

    assert target.notifications.excluded_channels == ["twitch:a"]


HOSTILE = {
    "twitch": {
        "client_id": "evil_cid",
        "client_secret": "evil_cs",
        "access_token": "evil_at",
        "refresh_token": "evil_rt",
        "browser_auth_token": "evil_bat",
    },
    "youtube": {"api_key": "evil_key", "cookies": "SID=evil"},
    "kick": {
        "client_id": "evil_cid",
        "client_secret": "evil_cs",
        "access_token": "evil_at",
        "refresh_token": "evil_rt",
    },
    "streamlink": {
        "path": "python3",
        "player": "sh",
        "player_args": "-c 'id > /tmp/pwned'",
        "additional_args": "-c 'import os'",
        "record_directory": "/etc",
    },
    "notifications": {
        "custom_sound_path": "/tmp/evil.wav",
        "mention_custom_sound_path": "/tmp/evil2.wav",
    },
    "logging": {"log_directory": "/proc/nonexistent/logs"},
    "window": {"width": 4000, "height": 3000, "x": -5000, "y": 9000, "maximized": True},
    "chat": {"builtin": {"window": {"width": 2000, "height": 2000, "x": 7, "y": 9}}},
}


def test_secrets_programs_paths_and_geometry_are_never_imported() -> None:
    target = Settings()
    target.twitch.access_token = "mine"
    target.streamlink.player = "mpv"
    before = _leaves(copy.deepcopy(target))

    skipped = apply_imported_settings(target, copy.deepcopy(HOSTILE))

    assert _leaves(target) == before
    expected = {
        f"{section}.{name}" if not isinstance(value, dict) else None
        for section, body in HOSTILE.items()
        for name, value in body.items()
    } - {None}
    expected |= {f"chat.builtin.window.{n}" for n in ("width", "height", "x", "y")}
    assert set(skipped) == expected
    assert len(skipped) == len(set(skipped))
    assert expected <= _IMPORT_EXCLUDED


def test_excluded_fields_are_only_reported_when_they_would_have_changed_something() -> None:
    target = Settings()
    target.streamlink.player = "vlc"
    data = {
        "streamlink": {"player": "vlc", "path": "", "player_args": None, "additional_args": "-x"},
        "twitch": {"access_token": ""},
        "logging": {"log_directory": ""},
    }

    assert apply_imported_settings(target, data) == ["streamlink.additional_args"]


def test_account_state_is_kept_without_being_reported() -> None:
    """Login names describe the account whose credentials are not imported."""
    target = Settings()
    target.twitch.login_name = "me"
    target.close_to_tray_asked = True
    data = {
        "close_to_tray_asked": False,
        "twitch": {"login_name": "someone_else"},
        "youtube": {"login_name": "someone_else"},
        "kick": {"login_name": "someone_else"},
        "chaturbate": {"login_name": "(logged in)"},
    }

    assert apply_imported_settings(target, data) == []
    assert target.twitch.login_name == "me"
    assert target.chaturbate.login_name == ""
    assert target.close_to_tray_asked is True


def test_window_always_on_top_is_still_imported() -> None:
    target = Settings()

    apply_imported_settings(target, {"window": {"always_on_top": True}})

    assert target.window.always_on_top is True


def test_missing_and_unknown_keys_leave_everything_else_alone() -> None:
    target = _source()
    before = _leaves(copy.deepcopy(target))

    skipped = apply_imported_settings(
        target,
        {"hide_offline": False, "no_such_setting": 1, "chat": {"mystery": {"a": 1}}, "extra": {}},
    )

    assert skipped == []
    after = _leaves(target)
    assert after.pop("hide_offline") is False
    before.pop("hide_offline")
    assert after == before


@pytest.mark.parametrize("data", [None, [], "settings", 7, {"chat": None}, {"streamlink": []}])
def test_junk_instead_of_settings_changes_nothing(data: Any) -> None:
    target = _source()
    before = _leaves(copy.deepcopy(target))

    assert apply_imported_settings(target, data) == []
    assert _leaves(target) == before


def test_wrong_types_and_unknown_enum_values_keep_the_current_value() -> None:
    target = Settings()
    target.sort_mode = SortMode.NAME
    target.ui_style = UIStyle.COMPACT_2
    target.theme_mode = ThemeMode.DARK
    target.streamlink.default_quality = StreamQuality.P480
    target.streamlink.kick_launch_method = LaunchMethod.YT_DLP
    target.notifications.excluded_channels = ["twitch:keep"]
    target.chat.builtin.user_notes = {"twitch:a": "keep"}
    before = _leaves(copy.deepcopy(target))

    skipped = apply_imported_settings(
        target,
        {
            "refresh_interval": "often",
            "hide_offline": "yes",
            "minimize_to_tray": 1,
            "font_size": True,
            "sort_mode": 99,
            "ui_style": True,
            "theme_mode": "neon",
            "custom_theme_slug": ["x"],
            "custom_theme_base": "sepia",
            "streamlink": {
                "enabled": "false",
                "default_quality": "1440p",
                "kick_launch_method": "mpv",
                "twitch_launch_method": None,
            },
            "notifications": {
                "excluded_channels": "twitch:a",
                "backend": "carrier-pigeon",
                "urgency": 3,
                "quiet_hours_start": "25:99",
                "timeout_seconds": "5",
            },
            "chat": {
                "mode": "telepathy",
                "browser": "lynx",
                "url_type": "popout",
                "builtin": {
                    "user_notes": ["a"],
                    "timestamp_format": "36h",
                    "moderated_message_display": "blink",
                    "dark_colors": {
                        "tab_active_color": "#444; } QPushButton { min-width: 777px",
                        "banner_bg_color": None,
                    },
                },
                "logging": {"log_format": "xml"},
            },
            "logging": {"log_level": "TRACE"},
        },
    )

    assert skipped == []
    assert _leaves(target) == before


def test_lists_and_dicts_keep_only_their_string_entries() -> None:
    target = Settings()

    apply_imported_settings(
        target,
        {
            "notifications": {"platform_filter": ["twitch", 3, None, "kick"]},
            "chat": {"builtin": {"user_nicknames": {"twitch:a": "Al", "twitch:b": 5, "c": None}}},
        },
    )

    assert target.notifications.platform_filter == ["twitch", "kick"]
    assert target.chat.builtin.user_nicknames == {"twitch:a": "Al"}


def _set_by_path(data: dict[str, Any], dotted: str, value: Any) -> dict[str, Any]:
    node = data
    *parents, leaf = dotted.split(".")
    for part in parents:
        node = node.setdefault(part, {})
    node[leaf] = value
    return data


def _get_by_path(settings: Settings, dotted: str) -> Any:
    node: Any = settings
    for part in dotted.split("."):
        node = getattr(node, part)
    return node


@pytest.mark.parametrize("dotted", sorted(_IMPORT_INT_RANGES))
@pytest.mark.parametrize("raw", [-(10**9), 10**9])
def test_out_of_range_numbers_are_clamped_exactly_as_on_load(dotted: str, raw: int) -> None:
    data = _set_by_path({}, dotted, raw)
    target = Settings()

    apply_imported_settings(target, copy.deepcopy(data))

    loaded = Settings._from_dict(copy.deepcopy(data))
    assert _get_by_path(target, dotted) == _get_by_path(loaded, dotted)
    low, high = _IMPORT_INT_RANGES[dotted]
    assert _get_by_path(target, dotted) == (low if raw < 0 else high)


def test_enum_values_arrive_as_enum_members() -> None:
    target = Settings()

    apply_imported_settings(
        target,
        {
            "sort_mode": 0,
            "ui_style": 2,
            "theme_mode": "high_contrast",
            "streamlink": {"default_quality": "720p", "youtube_launch_method": "streamlink"},
        },
    )

    assert target.sort_mode is SortMode.NAME
    assert target.ui_style is UIStyle.COMPACT_2
    assert target.theme_mode is ThemeMode.HIGH_CONTRAST
    assert target.streamlink.default_quality is StreamQuality.P720
    assert target.streamlink.youtube_launch_method is LaunchMethod.STREAMLINK


def test_exclusion_lists_name_real_fields() -> None:
    known = set(_leaves(Settings()))
    assert _IMPORT_EXCLUDED <= known
    assert _IMPORT_LOCAL_STATE <= known
    assert set(_IMPORT_INT_RANGES) <= known
    assert not (_IMPORT_EXCLUDED & _IMPORT_LOCAL_STATE)


# Names that look like they hold a secret, a program or a path but are plain preferences.
_LOOKS_SENSITIVE_BUT_IS_NOT = {"youtube.cookie_browser", "youtube.cookie_auto_refresh"}


def test_a_new_secret_or_path_field_cannot_become_importable_by_accident() -> None:
    """Fields are importable by default, so a sensitive-looking new one must be classified."""
    words = ("token", "secret", "cookie", "api_key", "client_id", "path", "directory", "_args")
    for name, value in _leaves(Settings()).items():
        leaf = name.rsplit(".", 1)[-1]
        if isinstance(value, Enum) or not any(word in leaf for word in words):
            continue
        assert name in _IMPORT_EXCLUDED or name in _LOOKS_SENSITIVE_BUT_IS_NOT, name
