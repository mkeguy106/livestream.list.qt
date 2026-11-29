"""Theme files are untrusted: they may not escape the themes folder or inject stylesheet."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from livestream_list.core import theme_data as td
from livestream_list.core.theme_data import (
    _DARK_COLORS,
    THEME_COLOR_FIELDS,
    ThemeData,
    delete_theme_file,
    import_theme,
    list_custom_themes,
    load_theme_file,
    save_theme_file,
    theme_data_to_theme_colors,
)


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A scratch config dir holding the files a hostile theme would go after."""
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.json").write_text('{"refresh_interval": 99}')
    (config / "channels.json").write_text('[{"channel_id": "keepme"}]')
    monkeypatch.setattr(td, "get_config_dir", lambda: config)
    return config


def _theme_file(tmp_path: Path, **content: Any) -> Path:
    path = tmp_path / "downloaded-theme.json"
    path.write_text(json.dumps({"name": "Pretty Theme", "base": "dark", "colors": {}, **content}))
    return path


def _files(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): p.read_text() for p in root.rglob("*") if p.is_file()}


# --- slug traversal ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "slug",
    ["../channels", "../settings", "../../victim", "..", "a/b", "a\\..\\b", "/abs/victim", ""],
)
def test_import_only_ever_writes_inside_the_themes_folder(
    tmp_path: Path, config_dir: Path, slug: str
) -> None:
    victim = tmp_path / "victim.json"
    victim.write_text('{"important": true}')
    if slug == "/abs/victim":
        slug = str(victim.with_suffix(""))
    source = _theme_file(tmp_path, slug=slug)
    before = _files(tmp_path)

    imported = import_theme(source)

    after = _files(tmp_path)
    created = set(after) - set(before)
    assert {name: after[name] for name in before} == before  # nothing existing was touched
    assert len(created) == 1
    (new_file,) = created
    assert Path(new_file).parent == Path("config/themes")
    assert Path(new_file).stem == imported.slug


def test_importing_the_same_theme_twice_gets_a_fresh_slug(tmp_path: Path, config_dir: Path) -> None:
    first = import_theme(_theme_file(tmp_path, slug="pretty"))
    second = import_theme(_theme_file(tmp_path, slug="pretty"))

    assert first.slug == "pretty"
    assert second.slug == "pretty-1"
    assert len(list((config_dir / "themes").glob("*.json"))) == 2


def test_import_cannot_shadow_a_builtin_theme(tmp_path: Path, config_dir: Path) -> None:
    imported = import_theme(_theme_file(tmp_path, slug="dark", name="Dark"))

    assert imported.slug not in td.BUILTIN_THEMES
    assert imported.builtin is False


def test_a_theme_in_the_folder_is_known_by_its_file_name(config_dir: Path) -> None:
    """Delete removes <slug>.json, so the slug has to be the file's own name."""
    themes = config_dir / "themes"
    themes.mkdir()
    (themes / "x.json").write_text(json.dumps({"name": "X", "slug": "../settings"}))

    (theme,) = list_custom_themes()

    assert theme.slug == "x"
    assert delete_theme_file(theme.slug) is True
    assert (config_dir / "settings.json").exists()
    assert not (themes / "x.json").exists()


@pytest.mark.parametrize(
    "slug", ["../settings", "../channels", "/etc/hostname", "a/../../settings"]
)
def test_delete_refuses_a_slug_that_points_outside_the_folder(config_dir: Path, slug: str) -> None:
    (config_dir / "themes").mkdir()

    assert delete_theme_file(slug) is False

    assert (config_dir / "settings.json").exists()
    assert (config_dir / "channels.json").exists()


def test_save_refuses_a_slug_that_points_outside_the_folder(config_dir: Path) -> None:
    """The theme editor builds ThemeData itself; the write is guarded too."""
    data = ThemeData(name="Mine", slug="../settings", colors={"accent": "#112233"})

    dest = save_theme_file(data)

    assert dest.parent == config_dir / "themes"
    assert data.slug == dest.stem
    assert json.loads((config_dir / "settings.json").read_text()) == {"refresh_interval": 99}


def test_ordinary_slugs_are_unchanged(tmp_path: Path, config_dir: Path) -> None:
    for slug in ("nord-dark", "my-theme-2", "custom"):
        dest = save_theme_file(ThemeData(name="N", slug=slug))
        assert dest == config_dir / "themes" / f"{slug}.json"
        assert load_theme_file(dest).slug == slug


# --- colours ----------------------------------------------------------------------------------

QSS_INJECTION = (
    "#444; } QPushButton { min-width: 777px; border-image: url(/etc/hostname); } "
    "QWidget#x { color: red"
)


def test_stylesheet_injection_through_a_colour_is_dropped(tmp_path: Path, config_dir: Path) -> None:
    imported = import_theme(
        _theme_file(tmp_path, colors={"border": QSS_INJECTION, "accent": "#abcdef"})
    )

    colors = theme_data_to_theme_colors(imported)

    assert colors.border == _DARK_COLORS["border"]  # filled in from the base theme
    assert colors.accent == "#abcdef"
    assert "border" not in imported.colors
    saved = json.loads((config_dir / "themes" / f"{imported.slug}.json").read_text())
    assert "QPushButton" not in json.dumps(saved)


@pytest.mark.parametrize(
    "value",
    [None, 5, ["#fff"], {"a": 1}, "", "#12", "#gggggg", "url(/etc/passwd)", "red; }", "rgb(1,2,3)"],
)
def test_values_that_are_not_colours_fall_back_to_the_base_theme(value: Any) -> None:
    theme = ThemeData.from_dict({"name": "T", "colors": {"accent": value, "text_muted": "#123456"}})

    colors = theme_data_to_theme_colors(theme)

    assert colors.accent == _DARK_COLORS["accent"]
    assert colors.text_muted == "#123456"


@pytest.mark.parametrize("value", ["#fff", "#A1b2C3", "#80ffffff", "red", "transparent"])
def test_real_colours_are_kept(value: str) -> None:
    theme = ThemeData.from_dict({"name": "T", "colors": {"accent": value}})

    assert theme_data_to_theme_colors(theme).accent == value


def test_unknown_colour_keys_are_dropped() -> None:
    theme = ThemeData.from_dict({"name": "T", "colors": {"accent": "#111111", "evil": "#222222"}})

    assert theme.colors == {"accent": "#111111"}


def test_colours_set_directly_on_theme_data_are_checked_at_the_sink() -> None:
    """The editor fills ThemeData.colors from text boxes without going through from_dict."""
    theme = ThemeData(name="T", colors={"border": QSS_INJECTION, "accent": "#010203"})

    colors = theme_data_to_theme_colors(theme)

    assert colors.border == _DARK_COLORS["border"]
    assert colors.accent == "#010203"
    assert "border" not in theme.to_dict()["colors"]


def test_every_field_of_the_result_is_a_safe_colour() -> None:
    theme = ThemeData.from_dict(
        {"name": "T", "colors": {field: QSS_INJECTION for field in THEME_COLOR_FIELDS}}
    )

    colors = theme_data_to_theme_colors(theme)

    for field in THEME_COLOR_FIELDS:
        assert getattr(colors, field) == _DARK_COLORS[field]


@pytest.mark.parametrize(
    "body",
    ["[]", '"theme"', "7", '{"colors": "abc"}', '{"colors": {"accent": null}}', '{"name": 5}'],
)
def test_malformed_theme_files_never_produce_bad_data(
    tmp_path: Path, config_dir: Path, body: str
) -> None:
    path = tmp_path / "m.json"
    path.write_text(body)

    try:
        theme = import_theme(path)
    except ValueError:
        return  # refusing the file is fine; what matters is that nothing odd was imported

    assert isinstance(theme.name, str) and theme.name
    assert theme.base in ("dark", "light")
    assert all(isinstance(v, str) for v in theme.colors.values())
    theme_data_to_theme_colors(theme)


def test_base_must_be_dark_or_light() -> None:
    assert ThemeData.from_dict({"name": "T", "base": "light"}).base == "light"
    assert ThemeData.from_dict({"name": "T", "base": "neon; }"}).base == "dark"
    assert ThemeData.from_dict({"name": "T", "base": None}).base == "dark"
