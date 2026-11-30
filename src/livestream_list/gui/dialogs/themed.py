"""Text colours for dialogs that come from the theme and follow it.

Dialogs used to colour their status lines with named colours ("green",
"gray", "orange"). Those are fixed, so they fall under the readable contrast
floor on several built-in themes, and they do not move when the theme does.

``set_tone`` colours a widget's text from the current theme and keeps it
right: Qt sends every widget a ``StyleChange`` event when the application
style sheet is replaced, which is what a theme switch does, and the colour is
looked up again then. Preferences stays open while its own Appearance tab
changes the theme, so this is not a corner case.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QWidget

from ..safe_text import escape
from ..theme import get_theme

# Tone -> the theme colour it is drawn in. "hint" is text_secondary, not
# text_muted: explanatory notes have to be read, and text_muted measures
# 3.0-3.5:1 on Nord, Monokai and Solarized where text_secondary is 7:1 or more.
_TONE_FIELDS = {
    "success": "status_success",
    "error": "status_error",
    "hint": "text_secondary",
    "link": "chat_url",
}

_TONE_KEEPER_NAME = "llqtToneKeeper"


def tone_color(tone: str) -> str:
    """The current theme's colour for ``tone``."""
    return str(getattr(get_theme(), _TONE_FIELDS[tone]))


def tone_style(tone: str, extra: str = "") -> str:
    """A style sheet that draws text in ``tone``, as of the current theme.

    For callers that set the sheet themselves; they are then also the ones
    to set it again when the theme changes (see ``follow_theme``).
    """
    return f"color: {tone_color(tone)}; {extra}".strip()


class _ThemeFollower(QObject):
    """Re-runs a callback whenever its widget is restyled."""

    def __init__(self, widget: QWidget, apply: Callable[[], None]) -> None:
        super().__init__(widget)
        self.apply = apply
        widget.installEventFilter(self)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.StyleChange:
            self.apply()
        return False


def follow_theme(widget: QWidget, apply: Callable[[], None]) -> None:
    """Run ``apply`` now, and again each time the theme changes under ``widget``.

    ``apply`` may restyle the widget (that sends another StyleChange), so it
    must do nothing when nothing changed.
    """
    _ThemeFollower(widget, apply)
    apply()


def set_tone(widget: QWidget, tone: str | None, extra: str = "") -> None:
    """Colour ``widget``'s text in a theme tone; ``None`` returns it to normal.

    ``extra`` is appended to the style sheet, for example ``"font-style: italic;"``.
    """
    keeper = widget.findChild(
        _ThemeFollower, _TONE_KEEPER_NAME, Qt.FindChildOption.FindDirectChildrenOnly
    )

    def apply() -> None:
        sheet = tone_style(tone, extra) if tone else extra
        # Setting a style sheet restyles the widget, which lands back here.
        if widget.styleSheet() != sheet:
            widget.setStyleSheet(sheet)

    if keeper is None:
        keeper = _ThemeFollower(widget, apply)
        keeper.setObjectName(_TONE_KEEPER_NAME)
    else:
        keeper.apply = apply
    apply()


def themed_link(url: str, label: str) -> str:
    """``<a href>`` markup in the theme's link colour.

    Qt draws an unstyled link in the palette's blue, which is 2:1 against the
    dark theme's background. Both arguments are escaped; callers pass their
    own constant URLs, or ones already checked with ``is_web_url``.
    """
    return f'<a href="{escape(url)}" style="color: {tone_color("link")};">{escape(label)}</a>'
