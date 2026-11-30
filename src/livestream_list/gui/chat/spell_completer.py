"""Spellcheck completer for chat input - correction popup on click."""

import logging

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...chat.spellcheck import SpellChecker
from ...core.text_offsets import to_utf16_offset, utf16_len
from ..theme import get_theme

logger = logging.getLogger(__name__)

MAX_SUGGESTIONS = 5
ADD_TO_DICT_TEXT = "+ Add to dictionary"


class SpellCompleter(QWidget):
    """Spellcheck correction popup.

    Third completer in the chain (lowest priority). Shows correction
    suggestions on left-click of a misspelled word.
    """

    def __init__(
        self,
        input_widget: QLineEdit,
        spell_checker: SpellChecker,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._input = input_widget
        self._checker = spell_checker
        self._active = False
        # The word the popup is about, as Python (code point) indices into the
        # input text. Qt's selection offsets are UTF-16; see text_offsets.
        self._word_start: int = -1
        self._word_end: int = -1
        self._original_word: str = ""

        self._setup_ui()
        # Any edit moves or changes the word those indices point at, so the
        # popup must not outlive the text it was opened for.
        self._input.textChanged.connect(self._dismiss)

    def _setup_ui(self) -> None:
        """Set up the completer dropdown as a child widget."""
        self.setFixedWidth(200)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._list = QListWidget()
        self._list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._list.setMaximumHeight(200)
        self._apply_list_style()
        self._list.itemClicked.connect(self._on_item_activated)
        layout.addWidget(self._list)

    def _apply_list_style(self) -> None:
        """Apply theme-aware stylesheet to the list widget."""
        theme = get_theme()
        self._list.setStyleSheet(f"""
            QListWidget {{
                background-color: {theme.popup_bg};
                border: 1px solid {theme.popup_border};
                border-radius: 4px;
                color: {theme.text_primary};
                font-size: 12px;
                padding: 2px;
            }}
            QListWidget::item {{
                padding: 4px 8px;
                border-radius: 2px;
            }}
            QListWidget::item:selected {{
                background-color: {theme.popup_selected};
            }}
            QListWidget::item:hover {{
                background-color: {theme.popup_hover};
            }}
        """)

    def apply_theme(self) -> None:
        """Apply theme colors to the completer."""
        self._apply_list_style()

    def handle_key_press(self, key: int) -> bool:
        """Handle key presses from the input widget.

        When popup is visible: Return selects, Escape dismisses, Up/Down navigate.
        """
        if not (self._active and self.isVisible()):
            return False

        if key == Qt.Key.Key_Return:
            current = self._list.currentItem()
            if current:
                self._on_item_activated(current)
                return True
        elif key == Qt.Key.Key_Escape:
            self._dismiss()
            return True
        elif key == Qt.Key.Key_Down:
            row = self._list.currentRow()
            if row < self._list.count() - 1:
                self._list.setCurrentRow(row + 1)
            return True
        elif key == Qt.Key.Key_Up:
            row = self._list.currentRow()
            if row > 0:
                self._list.setCurrentRow(row - 1)
            return True
        return False

    def show_suggestions_at_word(self, start: int, end: int) -> None:
        """Show correction popup for a misspelled word at the given range."""
        text = self._input.text()
        if start < 0 or end > len(text):
            return

        word = text[start:end]
        suggestions = self._checker.get_suggestions(word, max_count=MAX_SUGGESTIONS)

        self._list.clear()
        self._word_start = start
        self._word_end = end
        self._original_word = word

        if not suggestions and not word:
            return

        for suggestion in suggestions:
            display = self._match_case(word, suggestion)
            item = QListWidgetItem(display)
            item.setData(Qt.ItemDataRole.UserRole, display)
            self._list.addItem(item)

        # "Add to dictionary" option
        add_item = QListWidgetItem(ADD_TO_DICT_TEXT)
        add_item.setData(Qt.ItemDataRole.UserRole, ADD_TO_DICT_TEXT)
        add_item.setForeground(Qt.GlobalColor.darkGray)
        self._list.addItem(add_item)

        if self._list.count() > 0:
            self._list.setCurrentRow(0)

        self._active = True
        self._position_popup()
        self.show()

    def _on_item_activated(self, item: QListWidgetItem) -> None:
        """Handle selection from the suggestion list."""
        value = item.data(Qt.ItemDataRole.UserRole)

        if value == ADD_TO_DICT_TEXT:
            # Add the original word to user dictionary
            self._checker.dictionary.add_user_word(self._original_word)
            self._dismiss()
            # Trigger recheck by faking a text change
            self._input.textChanged.emit(self._input.text())
            return

        # Replace the misspelled word with the correction
        start, end = self._word_start, self._word_end  # the edit below dismisses the popup
        text = self._input.text()
        if start >= 0 and value and text[start:end] == self._original_word:
            # Selecting and inserting keeps the edit on the undo stack;
            # setText() would clear it. The caret ends up after the new word.
            self._input.setSelection(to_utf16_offset(text, start), utf16_len(text[start:end]))
            self._input.insert(value)

        self._dismiss()
        self._input.setFocus()

    def _position_popup(self) -> None:
        """Position the popup above the input widget."""
        height = min(self._list.count() * 28 + 8, 200)
        self.setFixedHeight(height)

        parent_widget = self.parentWidget()
        if parent_widget:
            input_pos = self._input.mapTo(parent_widget, self._input.rect().topLeft())
            self.move(input_pos.x(), input_pos.y() - height - 4)
            self.raise_()

    def _dismiss(self) -> None:
        """Hide the completer."""
        self._active = False
        self._word_start = -1
        self._word_end = -1
        self._original_word = ""
        self.hide()

    @staticmethod
    def _match_case(original: str, replacement: str) -> str:
        """Match the casing of the original word to the replacement."""
        if original.isupper():
            return replacement.upper()
        if original and original[0].isupper():
            return replacement.capitalize()
        return replacement
