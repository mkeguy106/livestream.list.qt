"""Stream list model for virtualized QListView."""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    Qt,
    Signal,
)

from ...core.models import Livestream

# Custom data roles
StreamRole = Qt.ItemDataRole.UserRole + 1  # Returns Livestream object
PlayingRole = Qt.ItemDataRole.UserRole + 2  # Returns bool (is stream playing)
SelectionRole = Qt.ItemDataRole.UserRole + 3  # Returns bool (is row selected in selection mode)


class StreamListModel(QAbstractListModel):
    """Model holding Livestream objects for a virtualized stream list.

    Unlike QListWidget which creates a widget per item, this model only stores
    data. The delegate handles all painting, making it orders of magnitude
    faster for large lists (343+ streams).

    Selection (the ticked rows in selection mode) is a set of *channels*, held
    as ``Channel.unique_key``. A row's ``stream_key`` is not the same thing: a
    live YouTube stream is keyed ``youtube:<id>:<video_id>``, and everything
    that acts on a selection (trash) works on channels.
    """

    # Emitted whenever the set of selected channels changes, however it changed.
    selection_changed = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._streams: list[Livestream] = []
        self._playing_keys: set[str] = set()
        self._selected_keys: set[str] = set()  # Channel.unique_key
        self._selection_mode: bool = False

    def rowCount(  # noqa: N802
        self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()
    ) -> int:
        """Return the number of streams in the model."""
        if parent.isValid():
            return 0
        return len(self._streams)

    def data(  # noqa: N802
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        """Return data for the given index and role."""
        if not index.isValid() or index.row() >= len(self._streams):
            return None

        livestream = self._streams[index.row()]

        if role == Qt.ItemDataRole.DisplayRole:
            # Used for accessibility/testing
            return livestream.channel.display_name or livestream.channel.channel_id
        elif role == StreamRole:
            return livestream
        elif role == PlayingRole:
            return livestream.stream_key in self._playing_keys
        elif role == SelectionRole:
            return livestream.channel.unique_key in self._selected_keys

        return None

    def set_streams(self, streams: list[Livestream]) -> None:
        """Replace all streams in the model.

        This is the "slow path" - called when streams change order or
        the set of visible streams changes.

        The selection is left alone: rows hidden by a filter or a re-sort stay
        selected, so narrowing the name filter to find more channels does not
        throw away the ones already ticked. `prune_selection` drops channels
        that no longer exist.
        """
        self.beginResetModel()
        self._streams = list(streams)
        self.endResetModel()

    def prune_selection(self, channel_keys: Iterable[str]) -> None:
        """Forget selected channels that are not in ``channel_keys``."""
        kept = self._selected_keys & set(channel_keys)
        if kept == self._selected_keys:
            return
        self._selected_keys = kept
        self._emit_selection_rows_changed()

    def update_streams_in_place(self, streams: list[Livestream]) -> bool:
        """Update stream data without resetting the model.

        Returns True if the update was done in-place (same keys in same order),
        False if a full reset is needed (caller should use set_streams instead).
        """
        if len(streams) != len(self._streams):
            return False

        # Check if keys match in order
        for i, stream in enumerate(streams):
            if stream.stream_key != self._streams[i].stream_key:
                return False

        # Same order - update in place
        self._streams = list(streams)

        # Emit dataChanged for all rows
        if self._streams:
            self.dataChanged.emit(
                self.index(0),
                self.index(len(self._streams) - 1),
                [StreamRole, PlayingRole],
            )
        return True

    def update_playing_keys(self, keys: set[str]) -> None:
        """Update the set of currently playing stream keys.

        This is a lightweight update that only emits dataChanged for affected rows.
        """
        if keys == self._playing_keys:
            return

        # Find which rows changed
        changed_keys = keys.symmetric_difference(self._playing_keys)
        self._playing_keys = set(keys)

        # Emit dataChanged only for affected rows
        for i, stream in enumerate(self._streams):
            if stream.stream_key in changed_keys:
                idx = self.index(i)
                self.dataChanged.emit(idx, idx, [PlayingRole])

    def set_selection_mode(self, enabled: bool) -> None:
        """Enable or disable selection mode."""
        if self._selection_mode == enabled:
            return

        self._selection_mode = enabled
        had_selection = bool(self._selected_keys)
        if not enabled:
            self._selected_keys.clear()

        # Emit layoutChanged to trigger repaint of all visible items
        self.layoutChanged.emit()
        if had_selection and not enabled:
            self.selection_changed.emit()

    def is_selection_mode(self) -> bool:
        """Return whether selection mode is active."""
        return self._selection_mode

    def toggle_selection(self, index: QModelIndex) -> None:
        """Toggle selection state for a row."""
        if not index.isValid() or not self._selection_mode:
            return

        row = index.row()
        if row >= len(self._streams):
            return

        key = self._streams[row].channel.unique_key
        if key in self._selected_keys:
            self._selected_keys.discard(key)
        else:
            self._selected_keys.add(key)

        self._emit_selection_rows_changed()

    def set_selected(self, index: QModelIndex, selected: bool) -> None:
        """Set selection state for a row."""
        if not index.isValid() or not self._selection_mode:
            return

        row = index.row()
        if row >= len(self._streams):
            return

        key = self._streams[row].channel.unique_key
        was_selected = key in self._selected_keys

        if selected and not was_selected:
            self._selected_keys.add(key)
            self._emit_selection_rows_changed()
        elif not selected and was_selected:
            self._selected_keys.discard(key)
            self._emit_selection_rows_changed()

    def _emit_selection_rows_changed(self) -> None:
        """Repaint the checkboxes and announce the new selection.

        Every row is reported rather than just the one clicked: two rows can
        belong to the same channel (concurrent YouTube streams) and tick
        together.
        """
        if self._streams:
            self.dataChanged.emit(
                self.index(0),
                self.index(len(self._streams) - 1),
                [SelectionRole],
            )
        self.selection_changed.emit()

    def select_all(self) -> None:
        """Select every channel currently shown, adding to the selection."""
        if not self._selection_mode:
            return

        self._selected_keys |= {s.channel.unique_key for s in self._streams}
        self._emit_selection_rows_changed()

    def select_range(self, start_row: int, end_row: int) -> None:
        """Select all rows in a range (inclusive), adding to existing selection."""
        if not self._selection_mode:
            return

        lo = min(start_row, end_row)
        hi = max(start_row, end_row)
        lo = max(0, lo)
        hi = min(hi, len(self._streams) - 1)

        for i in range(lo, hi + 1):
            self._selected_keys.add(self._streams[i].channel.unique_key)

        self._emit_selection_rows_changed()

    def deselect_all(self) -> None:
        """Deselect all streams."""
        if not self._selected_keys:
            return

        self._selected_keys.clear()
        self._emit_selection_rows_changed()

    def get_selected_keys(self) -> list[str]:
        """Return the selected channels as ``Channel.unique_key`` values."""
        return list(self._selected_keys)

    def get_selection_count(self) -> int:
        """Return the number of selected channels."""
        return len(self._selected_keys)

    def row_for_stream_key(self, stream_key: str) -> int | None:
        """Row currently showing ``stream_key``, or None if it is not listed."""
        for row, stream in enumerate(self._streams):
            if stream.stream_key == stream_key:
                return row
        return None

    def get_stream_at(self, index: QModelIndex) -> Livestream | None:
        """Get the livestream at a given index."""
        if not index.isValid() or index.row() >= len(self._streams):
            return None
        return self._streams[index.row()]

    def get_streams(self) -> list[Livestream]:
        """Get all streams in the model."""
        return list(self._streams)
