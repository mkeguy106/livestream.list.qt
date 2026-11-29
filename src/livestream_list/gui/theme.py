"""Theme management for light and dark mode support."""

import atexit
import logging
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QPen
from PySide6.QtWidgets import QApplication

from livestream_list.core.settings import ThemeMode

if TYPE_CHECKING:
    from livestream_list.core.settings import Settings

logger = logging.getLogger(__name__)


class ThemeColors:
    """Color definitions for a theme."""

    def __init__(
        self,
        *,
        # Window and widget backgrounds
        window_bg: str,
        widget_bg: str,
        input_bg: str,
        # Text colors
        text_primary: str,
        text_secondary: str,
        text_muted: str,
        # Accent colors
        accent: str,
        accent_hover: str,
        # Borders
        border: str,
        border_light: str,
        # Selection
        selection_bg: str,
        selection_text: str,
        # Status colors
        status_live: str,
        status_offline: str,
        status_error: str,
        status_success: str,
        status_info: str,
        # Chat-specific
        chat_bg: str,
        chat_input_bg: str,
        chat_tab_active: str,
        chat_tab_inactive: str,
        chat_banner_bg: str,
        chat_banner_text: str,
        chat_url: str,
        chat_url_selected: str,
        chat_system_message: str,
        chat_alt_row_even: str,
        chat_alt_row_odd: str,
        chat_mention_highlight: str,
        # Stream list
        list_alt_row_even: str,
        list_alt_row_odd: str,
        # Completer/popup backgrounds
        popup_bg: str,
        popup_hover: str,
        popup_selected: str,
        popup_border: str,
        # Toolbar
        toolbar_bg: str,
        # Platform brand colors
        platform_twitch: str,
        platform_youtube: str,
        platform_kick: str,
        platform_chaturbate: str,
    ):
        self.window_bg = window_bg
        self.widget_bg = widget_bg
        self.input_bg = input_bg
        self.text_primary = text_primary
        self.text_secondary = text_secondary
        self.text_muted = text_muted
        self.accent = accent
        self.accent_hover = accent_hover
        self.border = border
        self.border_light = border_light
        self.selection_bg = selection_bg
        self.selection_text = selection_text
        self.status_live = status_live
        self.status_offline = status_offline
        self.status_error = status_error
        self.status_success = status_success
        self.status_info = status_info
        self.chat_bg = chat_bg
        self.chat_input_bg = chat_input_bg
        self.chat_tab_active = chat_tab_active
        self.chat_tab_inactive = chat_tab_inactive
        self.chat_banner_bg = chat_banner_bg
        self.chat_banner_text = chat_banner_text
        self.chat_url = chat_url
        self.chat_url_selected = chat_url_selected
        self.chat_system_message = chat_system_message
        self.chat_alt_row_even = chat_alt_row_even
        self.chat_alt_row_odd = chat_alt_row_odd
        self.chat_mention_highlight = chat_mention_highlight
        self.list_alt_row_even = list_alt_row_even
        self.list_alt_row_odd = list_alt_row_odd
        self.popup_bg = popup_bg
        self.popup_hover = popup_hover
        self.popup_selected = popup_selected
        self.popup_border = popup_border
        self.toolbar_bg = toolbar_bg
        self.platform_twitch = platform_twitch
        self.platform_youtube = platform_youtube
        self.platform_kick = platform_kick
        self.platform_chaturbate = platform_chaturbate

    def platform_color(self, platform: str) -> str:
        """Get the brand color for a platform key ("twitch", "youtube", ...)."""
        return str(getattr(self, f"platform_{platform}", "#888888"))


# Dark theme colors (current app colors)
DARK_THEME = ThemeColors(
    # Window and widget backgrounds
    window_bg="#0e1525",
    widget_bg="#1a1a2e",
    input_bg="#16213e",
    # Text colors
    text_primary="#eeeeee",
    text_secondary="#cccccc",
    text_muted="#999999",
    # Accent colors (Twitch purple)
    accent="#7b5cbf",
    accent_hover="#9171d6",
    # Borders
    border="#444444",
    border_light="#333333",
    # Selection
    selection_bg="#7b5cbf",
    selection_text="#ffffff",
    # Status colors
    status_live="#4CAF50",
    status_offline="#999999",
    status_error="#f44336",
    status_success="#4CAF50",
    status_info="#2196F3",
    # Chat-specific
    chat_bg="#0e1525",
    chat_input_bg="#16213e",
    chat_tab_active="#7b5cbf",
    chat_tab_inactive="#16213e",
    chat_banner_bg="#16213e",
    chat_banner_text="#cccccc",
    chat_url="#58a6ff",
    chat_url_selected="#90d5ff",
    chat_system_message="#be96ff",
    chat_alt_row_even="#00000000",
    chat_alt_row_odd="#1affffff",
    chat_mention_highlight="#33ff8800",
    # Stream list
    list_alt_row_even="#00000000",
    list_alt_row_odd="#0dffffff",
    # Completer/popup backgrounds
    popup_bg="#1a1a2e",
    popup_hover="#1f2b4d",
    popup_selected="#7b5cbf",
    popup_border="#444444",
    # Toolbar
    toolbar_bg="#0e1525",
    # Platform brand colors
    platform_twitch="#9146FF",
    platform_youtube="#FF0000",
    platform_kick="#53FC18",
    platform_chaturbate="#F47321",
)

# Light theme colors
LIGHT_THEME = ThemeColors(
    # Window and widget backgrounds
    window_bg="#f5f5f5",
    widget_bg="#ffffff",
    input_bg="#ffffff",
    # Text colors
    text_primary="#1a1a1a",
    text_secondary="#444444",
    text_muted="#666666",
    # Accent colors (Twitch purple)
    accent="#6441a5",
    accent_hover="#7d5bbe",
    # Borders
    border="#cccccc",
    border_light="#e0e0e0",
    # Selection
    selection_bg="#6441a5",
    selection_text="#ffffff",
    # Status colors
    status_live="#2e7d32",
    status_offline="#555555",
    status_error="#b71c1c",
    status_success="#2e7d32",
    status_info="#1565c0",
    # Chat-specific
    chat_bg="#ffffff",
    chat_input_bg="#f5f5f5",
    chat_tab_active="#6441a5",
    chat_tab_inactive="#e8e8e8",
    chat_banner_bg="#e8e8f0",
    chat_banner_text="#333333",
    chat_url="#0550ae",
    chat_url_selected="#003d82",
    chat_system_message="#6b4f96",
    chat_alt_row_even="#00000000",
    chat_alt_row_odd="#0f000000",
    chat_mention_highlight="#40ff8800",
    # Stream list
    list_alt_row_even="#00000000",
    list_alt_row_odd="#08000000",
    # Completer/popup backgrounds
    popup_bg="#ffffff",
    popup_hover="#f0f0f5",
    popup_selected="#6441a5",
    popup_border="#cccccc",
    # Toolbar
    toolbar_bg="#e8e8e8",
    # Platform brand colors
    platform_twitch="#9146FF",
    platform_youtube="#FF0000",
    platform_kick="#53FC18",
    platform_chaturbate="#F47321",
)

# High contrast theme (WCAG AAA compliant)
HIGH_CONTRAST_THEME = ThemeColors(
    # Window and widget backgrounds
    window_bg="#000000",
    widget_bg="#0a0a0a",
    input_bg="#1a1a1a",
    # Text colors (all exceed 7:1 on black)
    text_primary="#ffffff",
    text_secondary="#e0e0e0",
    text_muted="#bbbbbb",
    # Accent colors (bright yellow for visibility)
    accent="#ffcc00",
    accent_hover="#ffe066",
    # Borders (high visibility)
    border="#888888",
    border_light="#666666",
    # Selection
    selection_bg="#ffcc00",
    selection_text="#000000",
    # Status colors (bright, saturated)
    status_live="#00ff00",
    status_offline="#bbbbbb",
    status_error="#ff4444",
    status_success="#00ff00",
    status_info="#44aaff",
    # Chat-specific
    chat_bg="#000000",
    chat_input_bg="#1a1a1a",
    chat_tab_active="#ffcc00",
    chat_tab_inactive="#1a1a1a",
    chat_banner_bg="#1a1a1a",
    chat_banner_text="#e0e0e0",
    chat_url="#44aaff",
    chat_url_selected="#88ccff",
    chat_system_message="#ddaaff",
    chat_alt_row_even="#00000000",
    chat_alt_row_odd="#20ffffff",
    chat_mention_highlight="#55ff8800",
    # Stream list
    list_alt_row_even="#00000000",
    list_alt_row_odd="#10ffffff",
    # Completer/popup backgrounds
    popup_bg="#0a0a0a",
    popup_hover="#222222",
    popup_selected="#ffcc00",
    popup_border="#888888",
    # Toolbar
    toolbar_bg="#000000",
    # Platform brand colors
    platform_twitch="#9146FF",
    platform_youtube="#FF0000",
    platform_kick="#53FC18",
    platform_chaturbate="#F47321",
)


# Cache for generated stylesheets (keyed by theme object id)
_stylesheet_cache: dict[int, str] = {}


class ThemeManager:
    """Manages theme state and provides current theme colors."""

    _instance: "ThemeManager | None" = None
    _settings: "Settings | None" = None
    _cached_is_dark: bool | None = None
    _custom_theme_colors: ThemeColors | None = None  # Resolved custom theme
    _active_colors: ThemeColors | None = None  # Cached final result

    @classmethod
    def instance(cls) -> "ThemeManager":
        """Get the singleton instance."""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def set_settings(cls, settings: "Settings") -> None:
        """Set the settings instance for theme management."""
        cls._settings = settings
        cls._cached_is_dark = None
        cls._active_colors = None

    @classmethod
    def get_theme_mode(cls) -> ThemeMode:
        """Get the current theme mode setting."""
        if cls._settings is None:
            return ThemeMode.AUTO
        return cls._settings.theme_mode

    @classmethod
    def set_theme_mode(cls, mode: ThemeMode) -> None:
        """Set the theme mode and save settings."""
        if cls._settings is not None:
            cls._settings.theme_mode = mode
            cls._settings.save()
        cls._cached_is_dark = None
        cls._active_colors = None

    @classmethod
    def set_custom_theme(cls, theme_colors: ThemeColors) -> None:
        """Set the custom theme colors (call after loading from disk)."""
        cls._custom_theme_colors = theme_colors
        cls._active_colors = None

    @classmethod
    def detect_system_dark_mode(cls) -> bool:
        """Detect if system is using dark mode."""
        app = QApplication.instance()
        if app is None:
            return True  # Default to dark if no app

        palette = app.palette()  # type: ignore[attr-defined]
        # Compare window background luminance - dark themes have low luminance
        bg_color = palette.color(QPalette.ColorRole.Window)
        # Calculate relative luminance
        luminance = 0.299 * bg_color.red() + 0.587 * bg_color.green() + 0.114 * bg_color.blue()
        return bool(luminance < 128)

    @classmethod
    def is_dark_mode(cls) -> bool:
        """Check if we should use dark mode based on settings and system."""
        if cls._cached_is_dark is not None:
            return cls._cached_is_dark

        mode = cls.get_theme_mode()
        if mode == ThemeMode.CUSTOM:
            # Custom mode: use the base field from settings
            result = cls._settings.custom_theme_base != "light" if cls._settings else True
        elif mode == ThemeMode.DARK or mode == ThemeMode.HIGH_CONTRAST:
            result = True
        elif mode == ThemeMode.LIGHT:
            result = False
        else:  # AUTO
            result = cls.detect_system_dark_mode()

        cls._cached_is_dark = result
        return result

    @classmethod
    def invalidate_cache(cls) -> None:
        """Invalidate the cached theme state (call when system theme changes)."""
        cls._cached_is_dark = None
        cls._active_colors = None
        _stylesheet_cache.clear()

    @classmethod
    def _merge_chat_overrides(cls, base: ThemeColors) -> ThemeColors:
        """Apply ChatColorSettings overrides from settings to a base theme.

        This maintains backward compatibility: built-in themes (Dark/Light/HC)
        use ChatColorSettings from settings.chat.builtin for the 7 chat color
        overrides. Custom themes ignore these overrides (all colors are in the
        theme itself).
        """
        if cls._settings is None:
            return base
        overrides = cls._settings.chat.builtin.get_colors(cls.is_dark_mode())
        # Create a copy with overrides applied
        from ..core.theme_data import THEME_COLOR_FIELDS, theme_colors_to_dict

        d = theme_colors_to_dict(base)
        # Map ChatColorSettings fields to ThemeColors fields
        d["chat_alt_row_even"] = overrides.alt_row_color_even
        d["chat_alt_row_odd"] = overrides.alt_row_color_odd
        d["chat_tab_active"] = overrides.tab_active_color
        d["chat_tab_inactive"] = overrides.tab_inactive_color
        d["chat_mention_highlight"] = overrides.mention_highlight_color
        d["chat_banner_bg"] = overrides.banner_bg_color
        d["chat_banner_text"] = overrides.banner_text_color
        return ThemeColors(**{k: d[k] for k in THEME_COLOR_FIELDS})

    @classmethod
    def colors(cls) -> ThemeColors:
        """Get the current theme colors."""
        if cls._active_colors is not None:
            return cls._active_colors

        mode = cls.get_theme_mode()
        if mode == ThemeMode.CUSTOM and cls._custom_theme_colors is not None:
            cls._active_colors = cls._custom_theme_colors
        elif mode == ThemeMode.HIGH_CONTRAST:
            cls._active_colors = cls._merge_chat_overrides(HIGH_CONTRAST_THEME)
        else:
            base = DARK_THEME if cls.is_dark_mode() else LIGHT_THEME
            cls._active_colors = cls._merge_chat_overrides(base)

        return cls._active_colors


def _relative_luminance(hex_color: str) -> float:
    """WCAG 2.1 relative luminance of an #rrggbb color."""
    raw = hex_color.lstrip("#")
    channels = [int(raw[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(a: str, b: str) -> float:
    """WCAG 2.1 contrast ratio between two colors, from 1:1 to 21:1."""
    lighter, darker = sorted((_relative_luminance(a), _relative_luminance(b)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def contrasting_text_color(background: str) -> str:
    """Return the text color readable on ``background`` — "#ffffff" or "#000000".

    A theme's accent is arbitrary: built-in Obsidian Mono uses a near-white
    accent, and the theme editor lets users pick anything. Hardcoding white
    text on an accent background makes it vanish, so callers building
    stylesheets should ask for the text color instead.

    Picks whichever of black or white measures higher contrast against the
    background, rather than thresholding on brightness — a threshold puts
    mid-tone colors like Solarized's blue on the wrong side, landing under the
    WCAG AA floor when the other choice clears it comfortably.

    Falls back to white on an unparseable value — this runs while building
    stylesheets, where raising would take down the whole UI.
    """
    value = background.strip().lstrip("#")
    if len(value) == 3:  # shorthand, e.g. "fff"
        value = "".join(ch * 2 for ch in value)
    try:
        normalized = "#" + "".join(f"{int(value[i : i + 2], 16):02x}" for i in (0, 2, 4))
    except (ValueError, IndexError):
        return "#ffffff"
    on_black = _contrast_ratio("#000000", normalized)
    on_white = _contrast_ratio("#ffffff", normalized)
    return "#000000" if on_black >= on_white else "#ffffff"


def _opaque(color: str) -> str:
    """``#aarrggbb`` without its alpha; other colors unchanged."""
    return "#" + color[3:] if len(color) == 9 and color.startswith("#") else color


# Smallest contrast a link may have against the backgrounds it sits on (WCAG AA).
LINK_MIN_CONTRAST = 4.5


def link_backgrounds(theme: ThemeColors) -> tuple[str, ...]:
    """The plain backgrounds an unstyled link can sit on."""
    return (theme.window_bg, theme.widget_bg, theme.input_bg, theme.popup_bg)


def link_color(theme: ThemeColors) -> str:
    """The color for links in ordinary labels and dialogs under ``theme``.

    A plain ``<a>`` in a QLabel is drawn in the palette's Link color, which a
    stylesheet cannot reach. Left alone it is the desktop's default blue:
    2.1:1 on the dark theme's background, and anyone's guess under a desktop
    color scheme that does not match the app theme.

    Takes the first of the theme's own link-like colors that is readable on
    every plain background a link can sit on, and falls back to the normal
    text color (links are underlined, so they still read as links).
    """
    for candidate in (theme.chat_url, theme.status_info, theme.accent, theme.accent_hover):
        try:
            readable = all(
                _contrast_ratio(_opaque(candidate), _opaque(bg)) >= LINK_MIN_CONTRAST
                for bg in link_backgrounds(theme)
            )
        except (ValueError, IndexError):
            continue  # not an #rrggbb color; a hand-edited theme can hold anything
        if readable:
            return _opaque(candidate)
    return theme.text_primary


def apply_theme_palette() -> None:
    """Give the application palette the colors a stylesheet cannot set.

    Call after the theme changes, next to setting the app stylesheet.
    """
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    color = QColor(link_color(get_theme()))
    palette = app.palette()
    if (
        palette.color(QPalette.ColorRole.Link) == color
        and palette.color(QPalette.ColorRole.LinkVisited) == color
    ):
        return  # setPalette() re-polishes every widget; skip it when nothing changes
    palette.setColor(QPalette.ColorRole.Link, color)
    # Same color for visited links: nothing here tracks what was visited, and
    # the default visited purple is unreadable on dark backgrounds.
    palette.setColor(QPalette.ColorRole.LinkVisited, color)
    app.setPalette(palette)


# Tick images for checked checkboxes, by color. A stylesheet that gives the
# indicator a border and a background (needed to make an unchecked box visible
# at all on dark themes) also takes over drawing it, and the only way to get a
# tick back is an image file.
_tick_dir: Path | None = None
_tick_files: dict[str, str] = {}


def _tick_image(color: str) -> str:
    """Path of a tick drawn in ``color`` for use in a stylesheet, or "" on failure."""
    global _tick_dir
    if color in _tick_files:
        return _tick_files[color]
    path = ""
    tick_color = QColor(color)
    try:
        if not tick_color.isValid():
            raise ValueError(f"not a color: {color!r}")
        if _tick_dir is None:
            # A private, unpredictable directory: a fixed name under /tmp
            # could be prepared by someone else on a shared machine.
            _tick_dir = Path(tempfile.mkdtemp(prefix="livestream-list-qt-ui-"))
            atexit.register(shutil.rmtree, _tick_dir, ignore_errors=True)
        # Named after the parsed color, never the raw text: a theme file can
        # hold anything, and this becomes part of a path.
        base = _tick_dir / f"tick-{tick_color.name(QColor.NameFormat.HexArgb)[1:]}"
        # Qt picks the @2x file by itself on a high-DPI screen.
        for suffix, size in (("", 14), ("@2x", 28)):
            image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(tick_color, size / 7)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline(
                [
                    QPointF(size * 0.22, size * 0.52),
                    QPointF(size * 0.42, size * 0.72),
                    QPointF(size * 0.78, size * 0.30),
                ]
            )
            painter.end()
            if not image.save(f"{base}{suffix}.png"):
                raise OSError(f"could not write {base}{suffix}.png")
        path = Path(f"{base}.png").as_posix()
    except Exception:
        # Without the image a checked box is a filled square: still readable.
        logger.warning("Could not create the checkbox tick image", exc_info=True)
    _tick_files[color] = path
    return path


def _tick_rule(color: str) -> str:
    """``image: url(...);`` for a tick in ``color``, or nothing if there is no image."""
    path = _tick_image(color)
    return f'image: url("{path}");' if path else ""


def get_theme() -> ThemeColors:
    """Get the current theme colors (convenience function)."""
    return ThemeManager.colors()


def is_dark_mode() -> bool:
    """Check if dark mode is active (convenience function)."""
    return ThemeManager.is_dark_mode()


def get_app_stylesheet() -> str:
    """Generate a comprehensive application-wide stylesheet for the current theme.

    This stylesheet applies to all QWidgets in the application including dialogs.
    Uses caching to avoid regenerating the same stylesheet repeatedly.
    """
    theme = get_theme()
    theme_id = id(theme)
    if theme_id in _stylesheet_cache:
        return _stylesheet_cache[theme_id]

    checked_tick = _tick_rule(contrasting_text_color(theme.accent))
    disabled_tick = _tick_rule(_opaque(theme.text_muted))

    stylesheet = f"""
        QWidget {{
            background-color: {theme.window_bg};
            color: {theme.text_primary};
        }}
        QDialog {{
            background-color: {theme.window_bg};
            color: {theme.text_primary};
        }}
        QGroupBox {{
            border: 1px solid {theme.border};
            border-radius: 4px;
            margin-top: 16px;
            padding-top: 14px;
        }}
        QGroupBox::title {{
            subcontrol-origin: margin;
            subcontrol-position: top left;
            padding: 0 4px;
            color: {theme.text_primary};
        }}
        QTabWidget::pane {{
            border: 1px solid {theme.border};
            background-color: {theme.widget_bg};
        }}
        QTabBar::tab {{
            background-color: {theme.input_bg};
            color: {theme.text_secondary};
            padding: 6px 12px;
            border: 1px solid {theme.border};
            border-bottom: none;
        }}
        QTabBar::tab:selected {{
            background-color: {theme.widget_bg};
            color: {theme.text_primary};
        }}
        QLineEdit, QSpinBox, QDoubleSpinBox {{
            background-color: {theme.input_bg};
            color: {theme.text_primary};
            border: 1px solid {theme.border};
            border-radius: 4px;
            padding: 4px;
        }}
        QLineEdit:focus, QSpinBox:focus {{
            border-color: {theme.accent};
        }}
        QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled,
        QComboBox:disabled, QTextEdit:disabled, QPlainTextEdit:disabled {{
            background-color: {theme.window_bg};
            color: {theme.text_muted};
            border-color: {theme.border_light};
        }}
        QTextEdit, QPlainTextEdit {{
            background-color: {theme.input_bg};
            color: {theme.text_primary};
            border: 1px solid {theme.border};
        }}
        QComboBox {{
            background-color: {theme.input_bg};
            color: {theme.text_primary};
            border: 1px solid {theme.border};
            border-radius: 4px;
            padding: 4px 8px;
        }}
        QComboBox::drop-down {{
            border: none;
        }}
        QComboBox QAbstractItemView {{
            background-color: {theme.popup_bg};
            color: {theme.text_primary};
            selection-background-color: {theme.selection_bg};
            selection-color: {theme.selection_text};
        }}
        QToolButton {{
            color: {theme.text_primary};
        }}
        QPushButton {{
            background-color: {theme.input_bg};
            color: {theme.text_primary};
            border: 1px solid {theme.border};
            border-radius: 4px;
        }}
        QPushButton:hover {{
            background-color: {theme.accent_hover};
            color: {theme.selection_text};
        }}
        QPushButton:pressed {{
            background-color: {theme.accent};
        }}
        /* Room around the label, so a button is a target and not just its
           text. Only for buttons free to size themselves: maximumWidth and
           maximumHeight are 16777215 unless the code fixed the size, and
           padding inside a fixed 20x20 or 24px-high button leaves no room
           for its label at all. */
        QPushButton[maximumWidth="16777215"][maximumHeight="16777215"] {{
            padding: 5px 14px;
            min-width: 44px;
        }}
        QPushButton:disabled {{
            background-color: {theme.window_bg};
            color: {theme.text_muted};
            border-color: {theme.border_light};
        }}
        QCheckBox {{
            color: {theme.text_primary};
        }}
        /* The box is drawn here rather than left to the desktop style, which
           paints it from the desktop palette: next to nothing on a dark theme
           (an unchecked box was invisible, a checked one a floating tick). */
        QCheckBox::indicator, QGroupBox::indicator {{
            width: 14px;
            height: 14px;
            border: 1px solid {theme.text_muted};
            border-radius: 3px;
            background-color: {theme.input_bg};
        }}
        QCheckBox::indicator:hover, QGroupBox::indicator:hover {{
            border-color: {theme.accent};
        }}
        QCheckBox::indicator:checked, QGroupBox::indicator:checked {{
            border-color: {theme.accent};
            background-color: {theme.accent};
            {checked_tick}
        }}
        QCheckBox::indicator:disabled, QGroupBox::indicator:disabled {{
            border-color: {theme.border};
            background-color: {theme.window_bg};
        }}
        QCheckBox::indicator:checked:disabled, QGroupBox::indicator:checked:disabled {{
            border-color: {theme.border};
            background-color: {theme.border};
            {disabled_tick}
        }}
        QRadioButton {{
            color: {theme.text_primary};
        }}
        QLabel {{
            color: {theme.text_primary};
            background: transparent;
        }}
        /* A control that cannot be used has to look like it */
        QCheckBox:disabled, QRadioButton:disabled, QLabel:disabled, QGroupBox:disabled {{
            color: {theme.text_muted};
        }}
        QScrollArea {{
            border: none;
            background-color: {theme.window_bg};
        }}
        QScrollBar:vertical {{
            background-color: {theme.window_bg};
            width: 12px;
        }}
        QScrollBar::handle:vertical {{
            background-color: {theme.border};
            border-radius: 4px;
            min-height: 20px;
        }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
            height: 0px;
        }}
        QListWidget {{
            background-color: {theme.widget_bg};
            color: {theme.text_primary};
            border: 1px solid {theme.border};
        }}
        QListWidget::item:selected {{
            background-color: {theme.selection_bg};
            color: {theme.selection_text};
        }}
        QProgressBar {{
            background-color: {theme.input_bg};
            border: 1px solid {theme.border};
            border-radius: 4px;
            text-align: center;
        }}
        QProgressBar::chunk {{
            background-color: {theme.accent};
            border-radius: 3px;
        }}
        QMenu {{
            background-color: {theme.popup_bg};
            color: {theme.text_primary};
            border: 1px solid {theme.border};
        }}
        QMenu::item {{
            padding: 4px 16px 4px 8px;
        }}
        QMenu::item:selected {{
            background-color: {theme.selection_bg};
            color: {theme.selection_text};
        }}
        QToolTip {{
            background-color: {theme.popup_bg};
            color: {theme.text_primary};
            border: 1px solid {theme.border};
            padding: 4px;
        }}
    """
    _stylesheet_cache[theme_id] = stylesheet
    return stylesheet
