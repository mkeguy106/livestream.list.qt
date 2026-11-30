"""Showing text written by strangers without letting Qt treat it as markup.

``QLabel`` and tooltips default to ``Qt.AutoText``: a string that looks like
HTML is rendered as HTML. Chat text, display names, stream titles, bios and
page titles all come from the network, so a value such as
``<img src="file:///dev/zero">`` makes Qt read that file (a crash), and
``<a href=...>`` forges a link. Every place that shows such text uses one of
the helpers below.

The string helpers are Qt-free so they unit-test without a QApplication.
"""

from __future__ import annotations

import html
from typing import TYPE_CHECKING

from ..core.urls import is_web_url

if TYPE_CHECKING:
    from PySide6.QtWidgets import QLabel


def escape(text: object) -> str:
    """Escape ``text`` for interpolation into Qt rich text, attributes included."""
    return html.escape("" if text is None else str(text), quote=True)


def plain_tooltip(text: object) -> str:
    """Return tooltip markup that displays ``text`` literally.

    Tooltips have no ``setTextFormat``, and escaping alone is not enough: an
    escaped string with no tags is shown as plain text, entities and all. The
    ``<qt>`` wrapper forces rich-text mode so the escapes are decoded again.
    An empty string stays empty, which is how Qt spells "no tooltip".
    """
    value = "" if text is None else str(text)
    if not value:
        return ""
    return "<qt>" + escape(value).replace("\n", "<br>") + "</qt>"


def safe_link(url: object, label: object) -> str:
    """Return ``<a href>`` markup for ``url``, or just the escaped label.

    Only http(s) URLs become links. Anything else (``file:``, ``javascript:``,
    a custom scheme, a value with an embedded quote) is shown as inert text.
    """
    text = escape(label)
    if not is_web_url(url):
        return text
    return f'<a href="{escape(url)}">{text}</a>'


def set_plain_text(label: QLabel, text: object) -> None:
    """Show ``text`` on ``label`` exactly as written, never as markup."""
    from PySide6.QtCore import Qt

    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText("" if text is None else str(text))
