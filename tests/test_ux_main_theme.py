"""The application stylesheet: things a user has to be able to see and hit."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from livestream_list.core.settings import Settings, ThemeMode
from livestream_list.core.theme_data import BUILTIN_THEMES, theme_data_to_theme_colors
from livestream_list.gui.theme import (
    ThemeManager,
    apply_theme_palette,
    get_app_stylesheet,
    get_theme,
    link_color,
)


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        app.shutdown()
        app = None
    return app or QApplication([])


@pytest.fixture(autouse=True)
def clean_theme(qapp):
    original_palette = QPalette(qapp.palette())
    yield
    for widget in QApplication.topLevelWidgets():
        widget.hide()
        widget.deleteLater()
    QApplication.processEvents()
    qapp.setStyleSheet("")
    qapp.setPalette(original_palette)
    ThemeManager._settings = None
    ThemeManager._custom_theme_colors = None
    ThemeManager.invalidate_cache()


def use_theme(qapp, slug: str) -> None:
    data = BUILTIN_THEMES[slug]
    settings = Settings()
    settings.theme_mode = ThemeMode.CUSTOM
    settings.custom_theme_slug = slug
    settings.custom_theme_base = data.base
    ThemeManager.set_custom_theme(theme_data_to_theme_colors(data))
    ThemeManager.set_settings(settings)
    ThemeManager.invalidate_cache()
    qapp.setStyleSheet(get_app_stylesheet())
    apply_theme_palette()


def shown(widget: QWidget) -> QWidget:
    # Away from the pointer, which sits at the screen's corner offscreen and
    # would put the widget in its hover state.
    widget.move(300, 300)
    widget.show()
    QApplication.processEvents()
    return widget


def picture(widget: QWidget) -> bytes:
    image = widget.grab().toImage()
    return bytes(image.constBits())


def pixels(widget: QWidget, color: str) -> int:
    """How many pixels of ``widget`` are exactly ``color``."""
    image = widget.grab().toImage()
    wanted = QColor(color).rgb()
    return sum(
        1
        for y in range(image.height())
        for x in range(image.width())
        if image.pixel(x, y) == wanted
    )


ALL_THEMES = sorted(BUILTIN_THEMES)


@pytest.mark.parametrize("slug", ALL_THEMES)
def test_unchecked_checkbox_has_a_visible_box(qapp, slug):
    # On the dark themes an unchecked box used to be bare text: nothing said
    # it could be ticked.
    use_theme(qapp, slug)
    theme = get_theme()
    box = shown(QCheckBox("Launch on login"))

    # A 14 px box outlined in the muted text color: at least three sides' worth
    assert pixels(box, theme.text_muted) >= 30


@pytest.mark.parametrize("slug", ALL_THEMES)
def test_checked_checkbox_is_filled_with_the_accent_and_shows_a_tick(qapp, slug):
    use_theme(qapp, slug)
    theme = get_theme()
    unchecked = shown(QCheckBox("Enable"))
    checked = QCheckBox("Enable")
    checked.setChecked(True)
    shown(checked)

    assert pixels(checked, theme.accent) > pixels(unchecked, theme.accent) + 40
    # The tick is an image drawn in whatever stays readable on the accent
    from livestream_list.gui.theme import _tick_image, contrasting_text_color

    tick_file = _tick_image(contrasting_text_color(theme.accent))
    assert os.path.isfile(tick_file)
    assert tick_file in get_app_stylesheet()
    # ...and it is really painted: an accent box without one looks different
    plain = QCheckBox("Enable")
    plain.setChecked(True)
    plain.setStyleSheet("QCheckBox::indicator:checked { image: none; }")
    shown(plain)
    assert picture(checked) != picture(plain)


def test_disabled_controls_do_not_look_enabled(qapp):
    use_theme(qapp, "dark")
    theme = get_theme()
    holder = QWidget()
    layout = QHBoxLayout(holder)
    enabled = QCheckBox("Include Twitch login")
    disabled = QCheckBox("Include Twitch login")
    disabled.setEnabled(False)
    layout.addWidget(enabled)
    layout.addWidget(disabled)
    shown(holder)

    assert pixels(enabled, theme.text_primary) > 0
    assert pixels(disabled, theme.text_primary) == 0

    for widget in (QLabel("Save to:"), QLineEdit("some text")):
        widget.setEnabled(False)
        shown(widget)
        assert pixels(widget, theme.text_primary) == 0, type(widget).__name__


def test_ordinary_buttons_get_room_around_their_label(qapp):
    # With a border and no padding every button was exactly as big as its
    # text: "Close" came out about 35 x 16 px.
    use_theme(qapp, "dark")
    button = shown(QPushButton("Add"))
    text_width = button.fontMetrics().horizontalAdvance("Add")
    text_height = button.fontMetrics().height()

    assert button.width() >= text_width + 24
    assert button.width() >= 70
    assert button.height() >= text_height + 8


def test_fixed_size_buttons_keep_their_size_and_their_label(qapp):
    # The chat's close and search buttons are 20-28 px squares. Padding or a
    # minimum width applied to them would leave no room for the glyph.
    use_theme(qapp, "dark")

    def fixed(text: str, width: int | None, height: int) -> QPushButton:
        button = QPushButton(text)
        if width is None:
            button.setFixedHeight(height)
        else:
            button.setFixedSize(width, height)
        return shown(button)

    square = fixed("\u2715", 20, 20)
    flat = fixed("New messages", None, 24)

    assert (square.width(), square.height()) == (20, 20)
    assert flat.height() == 24
    # The label is painted: the same button without one looks different
    assert picture(square) != picture(fixed("", 20, 20))
    blank = fixed("", None, 24)
    blank.setFixedWidth(flat.width())
    QApplication.processEvents()
    assert picture(flat) != picture(blank)


@pytest.mark.parametrize("slug", ALL_THEMES)
def test_plain_links_use_the_theme_link_color(qapp, slug):
    use_theme(qapp, slug)
    expected = QColor(link_color(get_theme()))

    label = shown(QLabel('<a href="https://example.com">GitHub Repository</a>'))

    assert qapp.palette().color(QPalette.ColorRole.Link) == expected
    assert label.palette().color(QPalette.ColorRole.Link) == expected
    assert pixels(label, expected.name()) > 0


def test_palette_is_left_alone_when_the_link_color_has_not_changed(qapp, monkeypatch):
    use_theme(qapp, "dark")
    calls = []
    monkeypatch.setattr(QApplication, "setPalette", lambda *args: calls.append(args))

    apply_theme_palette()

    assert calls == []
