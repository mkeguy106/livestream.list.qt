"""Small helpers shared by the Preferences tabs.

A setting that only matters while another one is on is disabled together
with it, so the dialog never offers a control that would do nothing. These
helpers keep that to one line per parent/child pair.
"""

from __future__ import annotations

from PySide6.QtWidgets import QFormLayout, QLabel, QLayout, QWidget

from ..themed import set_tone


def row_widget(row: QLayout) -> QWidget:
    """Wrap a row's layout in a widget, so the whole row can be disabled at once."""
    container = QWidget()
    row.setContentsMargins(0, 0, 0, 0)
    container.setLayout(row)
    return container


def set_row_enabled(form: QFormLayout, field: QWidget, enabled: bool) -> None:
    """Enable or disable a form row: the field and the label in front of it."""
    field.setEnabled(enabled)
    label = form.labelForField(field)
    if label is not None:
        label.setEnabled(enabled)


def note_label(text: str = "", tone: str = "hint") -> QLabel:
    """A wrapped line of explanation shown under the setting it explains."""
    label = QLabel(text)
    label.setWordWrap(True)
    set_tone(label, tone)
    return label
