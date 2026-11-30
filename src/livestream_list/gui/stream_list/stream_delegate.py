"""Custom delegate for painting stream rows in a virtualized QListView."""

import logging
import os
import time
from typing import Any

from PySide6.QtCore import (
    QAbstractItemModel,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QPointF,
    QRect,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QHelpEvent,
    QMouseEvent,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolTip,
    QWidget,
)

from ...core.models import Livestream, StreamPlatform, UIStyle
from ..safe_text import plain_tooltip
from ..theme import contrasting_text_color, get_theme
from .stream_model import PlayingRole, SelectionRole, StreamRole

_delegate_logger = logging.getLogger(__name__)

# Platform icon text
PLATFORM_ICONS = {
    StreamPlatform.TWITCH: "T",
    StreamPlatform.YOUTUBE: "Y",
    StreamPlatform.KICK: "K",
    StreamPlatform.CHATURBATE: "C",
}

# UI style configurations
UI_STYLES = {
    UIStyle.DEFAULT: {
        "margin_v": 6,
        "margin_h": 12,
        "spacing": 10,
        "icon_size": 16,
        "show_title": True,
    },
    UIStyle.COMPACT_1: {
        "margin_v": 5,
        "margin_h": 12,
        "spacing": 8,
        "icon_size": 14,
        "show_title": False,
    },
    UIStyle.COMPACT_2: {
        "margin_v": 2,
        "margin_h": 6,
        "spacing": 4,
        "icon_size": 12,
        "show_title": False,
    },
    UIStyle.COMPACT_3: {
        "margin_v": 1,
        "margin_h": 4,
        "spacing": 2,
        "icon_size": 10,
        "show_title": False,
    },
}

# Layout constants
CHECKBOX_WIDTH = 20
LIVE_INDICATOR_WIDTH = 20
PLATFORM_LABEL_WIDTH = 20
BUTTON_PADDING = 6


def leading_items_to_drop(widths: list[int], spacing: int, available: int) -> int:
    """How many items to leave out, from the front, so the rest fit.

    ``widths`` are laid out left to right with ``spacing`` between them in a
    strip ``available`` pixels wide. Items are dropped from the front because
    the row lists them least important first (duration, then the playing
    marker).
    """
    for dropped in range(len(widths)):
        kept = widths[dropped:]
        if sum(kept) + spacing * (len(kept) - 1) <= available:
            return dropped
    return len(widths)


class StreamRowDelegate(QStyledItemDelegate):
    """Delegate for rendering stream rows in a virtualized QListView.

    Paints all stream row elements (live indicator, platform, name, duration,
    viewers, buttons) directly without creating child widgets, making it
    orders of magnitude faster than widget-per-row approaches.
    """

    # Signals for button clicks (emitted from editorEvent)
    play_clicked = Signal(object)  # Livestream
    stop_clicked = Signal(str)  # stream_key
    favorite_clicked = Signal(str)  # channel_key
    auto_launch_clicked = Signal(str)  # channel_key
    chat_clicked = Signal(str, str, str)  # channel_id, platform, video_id
    browser_clicked = Signal(str, str, str)  # channel_id, platform, video_id
    room_status_requested = Signal(object)  # Livestream needing room status check

    def __init__(self, settings: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        # Size cache: (stream_key, width, settings_hash, has_title_row) -> QSize
        self._size_cache: dict[tuple[object, ...], QSize] = {}
        self._size_cache_max = 500
        # Button rects: row -> {"play": QRect, "favorite": QRect, ...}
        self._button_rects: dict[int, dict[str, QRect]] = {}
        # Parts of a row that explain themselves in a tooltip but are not
        # buttons: row -> {"platform": QRect, "live": QRect}
        self._hint_rects: dict[int, dict[str, QRect]] = {}
        # Font metrics cache: font_size -> (QFontMetrics, title_QFontMetrics)
        self._fm_cache: dict[int, tuple[QFontMetrics, QFontMetrics]] = {}
        # Debug counters
        self._paint_count = 0
        self._sizehint_count = 0
        self._last_debug_time = time.time()
        # Theme colors (updated via apply_theme)
        self._load_theme_colors()

    def _load_theme_colors(self) -> None:
        """Load colors from the current theme."""
        theme = get_theme()
        self._text_muted = QColor(theme.text_muted)
        self._text_primary = QColor(theme.text_primary)
        self._status_live = QColor(theme.status_live)
        self._status_error = QColor(theme.status_error)
        self._widget_bg = QColor(theme.widget_bg)
        self._selection_bg = QColor(theme.selection_bg)
        self._selection_text = QColor(theme.selection_text)
        self._accent = QColor(theme.accent)
        # What stays readable when drawn on the accent (see CLAUDE.md)
        self._on_accent = QColor(contrasting_text_color(theme.accent))
        # Button colors
        self._input_bg = QColor(theme.input_bg)
        self._border = QColor(theme.border)
        # Alternating row colors
        self._list_alt_row_even = QColor(theme.list_alt_row_even)
        self._list_alt_row_odd = QColor(theme.list_alt_row_odd)
        # Platform brand colors
        self._platform_colors = {
            platform: QColor(theme.platform_color(platform.value)) for platform in StreamPlatform
        }

    def apply_theme(self) -> None:
        """Apply theme colors (call when theme changes).

        Note: We don't invalidate size cache here because theme colors
        don't affect row height - only layout settings do.
        """
        self._load_theme_colors()

    def invalidate_size_cache(self) -> None:
        """Clear the size cache when settings change."""
        self._size_cache.clear()
        self._fm_cache.clear()

    def _get_font_metrics(self, font_size: int) -> tuple[QFontMetrics, QFontMetrics]:
        """Get cached font metrics for the given font size.

        Returns (main_fm, title_fm) where title_fm is for the smaller title text.
        """
        if font_size in self._fm_cache:
            return self._fm_cache[font_size]

        font = QApplication.font()
        font.setPointSize(font_size)
        fm = QFontMetrics(font)

        title_font_size = max(8, int(font_size * 0.85))
        title_font = QFont(font)
        title_font.setPointSize(title_font_size)
        title_fm = QFontMetrics(title_font)

        self._fm_cache[font_size] = (fm, title_fm)
        return fm, title_fm

    def _get_settings_hash(self) -> tuple[object, ...]:
        """Return a tuple of settings that affect row sizing."""
        return (
            self._settings.font_size,
            self._settings.ui_style.value,
            self._settings.channel_icons.show_platform,
            self._settings.channel_icons.show_browser,
            self._settings.channel_icons.show_chat,
            self._settings.channel_icons.show_favorite,
            self._settings.channel_icons.show_play,
            self._settings.channel_info.show_live_duration,
            self._settings.channel_info.show_viewers,
        )

    def _get_style_config(self) -> dict[str, Any]:
        """Get the current UI style configuration."""
        return UI_STYLES.get(self._settings.ui_style, UI_STYLES[UIStyle.DEFAULT])

    def _get_font_size(self) -> int:
        """Get the current font size."""
        default_size = QApplication.font().pointSize()
        return self._settings.font_size if self._settings.font_size > 0 else default_size

    def _get_scale(self) -> float:
        """Get the font scale factor."""
        default_size = QApplication.font().pointSize()
        font_size = self._get_font_size()
        return font_size / default_size if default_size > 0 else 1.0

    def paint(  # noqa: N802
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        """Paint a stream row."""
        self._paint_count += 1
        self._maybe_log_stats()

        livestream: Livestream | None = index.data(StreamRole)
        if not livestream:
            return

        is_playing = index.data(PlayingRole) or False
        is_selected_checkbox = index.data(SelectionRole) or False
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        style = self._get_style_config()
        font_size = self._get_font_size()
        scale = self._get_scale()

        # Row index (used for alternating colors and button rects)
        row = index.row()
        opt_rect: QRect = option.rect

        # Background
        if is_selected:
            painter.fillRect(opt_rect, self._selection_bg)
        else:
            alt_color = self._list_alt_row_even if row % 2 == 0 else self._list_alt_row_odd
            if alt_color.alpha() > 0:
                painter.fillRect(opt_rect, self._widget_bg)
                painter.fillRect(opt_rect, alt_color)
            else:
                painter.fillRect(opt_rect, self._widget_bg)

        # Margins (fixed minimum, only grow with scale)
        margin_h = max(style["margin_h"], int(style["margin_h"] * scale))
        margin_v = max(style["margin_v"], int(style["margin_v"] * scale))
        spacing = max(style["spacing"], int(style["spacing"] * scale))
        icon_size = int(style["icon_size"] * scale)

        rect = opt_rect.adjusted(margin_h, margin_v, -margin_h, -margin_v)
        x = rect.x()
        y = rect.y()
        row_height = rect.height()

        # Set up font (use cached metrics)
        font = painter.font()
        font.setPointSize(font_size)
        painter.setFont(font)
        fm, title_fm = self._get_font_metrics(font_size)
        line_height = fm.height()

        # Store button rects for this row
        button_rects: dict[str, QRect] = {}
        hint_rects: dict[str, QRect] = {}

        # === SELECTION CHECKBOX ===
        # Scale layout constants with font
        checkbox_width = int(CHECKBOX_WIDTH * scale)
        live_ind_width = int(LIVE_INDICATOR_WIDTH * scale)
        platform_width = int(PLATFORM_LABEL_WIDTH * scale)

        model = index.model()
        if model and hasattr(model, "is_selection_mode") and model.is_selection_mode():
            cb_y = y + (row_height - checkbox_width) // 2
            checkbox_rect = QRect(x, cb_y, checkbox_width, checkbox_width)
            button_rects["checkbox"] = checkbox_rect
            self._draw_checkbox(painter, checkbox_rect, is_selected_checkbox, is_selected)
            x += checkbox_width + spacing
        # Where the row's own content starts. In selection mode that is to the
        # right of the checkbox for both lines: the checkbox is centred on the
        # whole row, and the title line used to be drawn straight through it.
        content_x = x

        # === LIVE INDICATOR (draw circle, not emoji - avoids font fallback overhead) ===
        align_lv = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        indicator_size = int(10 * scale)
        indicator_cx = x + live_ind_width // 2
        indicator_cy = y + line_height // 2
        if livestream.live:
            painter.setBrush(self._status_live)
            painter.setPen(Qt.PenStyle.NoPen)
        else:
            painter.setBrush(self._text_muted)
            painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(
            indicator_cx - indicator_size // 2,
            indicator_cy - indicator_size // 2,
            indicator_size,
            indicator_size,
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        hint_rects["live"] = QRect(x, y, live_ind_width, line_height)
        x += live_ind_width

        # === PLATFORM ICON ===
        if self._settings.channel_icons.show_platform:
            platform = livestream.channel.platform
            platform_text = PLATFORM_ICONS.get(platform, "?")
            if self._settings.platform_colors:
                color = self._platform_colors.get(platform, self._text_muted)
            else:
                color = self._text_primary if is_selected else self._text_muted
            bold_font = QFont(font)
            bold_font.setBold(True)
            painter.setFont(bold_font)
            painter.setPen(color)
            painter.drawText(x, y, platform_width, line_height, align_lv, platform_text)
            painter.setFont(font)
            hint_rects["platform"] = QRect(x, y, platform_width, line_height)
            x += platform_width + spacing

        # === Calculate button widths (right side) ===
        btn_height = icon_size + BUTTON_PADDING
        btn_spacing = 4
        btn_widths = []

        if self._settings.channel_icons.show_browser:
            btn_widths.append(icon_size + BUTTON_PADDING)
        if self._settings.channel_icons.show_chat:
            btn_widths.append(icon_size + BUTTON_PADDING)
        if self._settings.channel_icons.show_favorite:
            btn_widths.append(icon_size + BUTTON_PADDING)
        # Auto-launch button (always shown alongside favorite)
        if self._settings.channel_icons.show_favorite:
            btn_widths.append(icon_size + BUTTON_PADDING)
        if self._settings.channel_icons.show_play:
            # play button slightly wider
            btn_widths.append(icon_size + BUTTON_PADDING + 4)

        # Total width: sum of buttons + spacing between them (not after last)
        buttons_width = sum(btn_widths) + btn_spacing * max(0, len(btn_widths) - 1)

        # Available width for text content
        text_area_width = rect.right() - x - buttons_width - spacing

        # === CHANNEL NAME ===
        channel = livestream.channel
        name_text = channel.display_name or channel.channel_id
        bold_font = QFont(font)
        bold_font.setBold(True)
        painter.setFont(bold_font)

        is_private_room = (
            channel.platform == StreamPlatform.CHATURBATE
            and livestream.room_status
            and livestream.room_status not in ("public", "offline", "checking")
        )
        if is_selected:
            name_color = self._selection_text
        elif is_private_room and self._settings.platform_colors:
            # Dimmed platform color for private/hidden Chaturbate rooms
            color = QColor(self._platform_colors.get(channel.platform, self._text_muted))
            color.setAlpha(90)
            name_color = color
        elif self._settings.platform_colors:
            name_color = self._platform_colors.get(channel.platform, self._text_muted)
        else:
            name_color = self._text_primary

        painter.setPen(name_color)
        bold_fm = QFontMetrics(bold_font)
        max_name_width = text_area_width // 2
        name_text = bold_fm.elidedText(name_text, Qt.TextElideMode.ElideRight, max_name_width)
        name_width = bold_fm.horizontalAdvance(name_text)
        painter.drawText(
            x,
            y,
            name_width + 10,
            line_height,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            name_text,
        )
        x += name_width + 10 + spacing
        painter.setFont(font)

        # === VIEWERS (right-aligned before buttons) ===
        # Duration, the playing marker and the viewer count share the strip
        # between the name and the buttons. None of them is elided, so each
        # one is drawn only if it fits: in a narrow window they used to be
        # painted over each other and underneath the buttons.
        btn_area_start = rect.right() - buttons_width
        viewers_gap = spacing * 2  # Gap between viewers and buttons
        text_limit = btn_area_start - spacing
        if self._settings.channel_info.show_viewers and livestream.live:
            viewers_text = livestream.viewers_str
            viewers_width = fm.horizontalAdvance(viewers_text)
            # Draw viewers right-aligned, ending before button area
            viewers_x = btn_area_start - viewers_gap - viewers_width
            if viewers_x >= x:
                painter.setPen(self._selection_text if is_selected else self._text_muted)
                painter.drawText(viewers_x, y, viewers_width, line_height, align_lv, viewers_text)
                text_limit = viewers_x - spacing

        # === DURATION / LAST SEEN, then PLAYING INDICATOR ===
        playing_font = QFont(font)
        playing_font.setBold(True)
        row_items: list[tuple[str, int, bool]] = []  # text, width, is the playing marker
        if self._settings.channel_info.show_live_duration:
            duration_text = ""
            if livestream.live and livestream.start_time:
                duration_text = livestream.live_duration_str
            elif not livestream.live and livestream.last_live_time:
                duration_text = livestream.last_seen_str
            if duration_text:
                row_items.append((duration_text, fm.horizontalAdvance(duration_text) + 10, False))
        if is_playing:
            playing_text = "\u25b6 Playing"
            playing_width = QFontMetrics(playing_font).horizontalAdvance(playing_text) + 10
            row_items.append((playing_text, playing_width, True))

        dropped = leading_items_to_drop(
            [width for _, width, _ in row_items], spacing, text_limit - x
        )
        for item_text, item_width, is_playing_marker in row_items[dropped:]:
            if is_playing_marker:
                painter.setPen(self._status_live)
                painter.setFont(playing_font)
            else:
                painter.setPen(self._selection_text if is_selected else self._text_muted)
            painter.drawText(x, y, item_width, line_height, align_lv, item_text)
            painter.setFont(font)
            x += item_width + spacing

        # === BUTTONS (right side) ===
        btn_x = btn_area_start
        btn_y = y + (line_height - btn_height) // 2

        # Browser button
        if self._settings.channel_icons.show_browser:
            btn_rect = QRect(btn_x, btn_y, icon_size + BUTTON_PADDING, btn_height)
            button_rects["browser"] = btn_rect
            self._draw_button(painter, btn_rect, "B", is_selected)
            btn_x += icon_size + BUTTON_PADDING + btn_spacing

        # Chat button
        if self._settings.channel_icons.show_chat:
            btn_rect = QRect(btn_x, btn_y, icon_size + BUTTON_PADDING, btn_height)
            button_rects["chat"] = btn_rect
            self._draw_button(painter, btn_rect, "C", is_selected)
            btn_x += icon_size + BUTTON_PADDING + btn_spacing

        # Favorite button
        if self._settings.channel_icons.show_favorite:
            btn_rect = QRect(btn_x, btn_y, icon_size + BUTTON_PADDING, btn_height)
            button_rects["favorite"] = btn_rect
            fav_text = "\u2605" if channel.favorite else "\u2606"  # Filled/empty star
            self._draw_button(painter, btn_rect, fav_text, is_selected)
            btn_x += icon_size + BUTTON_PADDING + btn_spacing

        # Auto-launch button
        if self._settings.channel_icons.show_favorite:
            btn_rect = QRect(btn_x, btn_y, icon_size + BUTTON_PADDING, btn_height)
            button_rects["auto_launch"] = btn_rect
            global_auto_play = self._settings.streamlink.auto_play_enabled
            if channel.auto_launch and global_auto_play:
                al_color = self._accent
            elif channel.auto_launch and not global_auto_play:
                al_color = self._text_muted
            else:
                al_color = None
            self._draw_button(painter, btn_rect, "A", is_selected, text_color=al_color)
            btn_x += icon_size + BUTTON_PADDING + btn_spacing

        # Play/Stop button
        if self._settings.channel_icons.show_play:
            btn_rect = QRect(btn_x, btn_y, icon_size + BUTTON_PADDING + 4, btn_height)
            button_rects["play"] = btn_rect
            if is_playing:
                # Stop square
                self._draw_button(painter, btn_rect, "\u25a0", is_selected, self._status_error)
            elif livestream.live:
                # Play triangle
                self._draw_button(painter, btn_rect, "\u25b6", is_selected)
            else:
                # Shown as offline: playing it asks first, so the button is muted
                self._draw_button(painter, btn_rect, "\u25b6", is_selected, self._text_muted)

        # === TITLE ROW (DEFAULT style only) ===
        if style["show_title"] and livestream.live:
            title_parts = []
            if livestream.game:
                title_parts.append(livestream.game)
            if livestream.title:
                title_parts.append(livestream.title)
            if title_parts:
                title_text = " - ".join(title_parts)
                title_y = y + line_height + 2
                title_font_size = max(8, int(font_size * 0.85))
                title_font = QFont(font)
                title_font.setPointSize(title_font_size)
                painter.setFont(title_font)
                painter.setPen(self._selection_text if is_selected else self._text_muted)

                # Elide title if too long (reuse cached title metrics)
                title_width = rect.right() - content_x - margin_h
                elided = title_fm.elidedText(title_text, Qt.TextElideMode.ElideRight, title_width)
                painter.drawText(
                    content_x, title_y, title_width, title_fm.height(), align_lv, elided
                )

        # Store button rects for click handling
        self._button_rects[row] = button_rects
        self._hint_rects[row] = hint_rects

        painter.restore()

    def _draw_checkbox(
        self, painter: QPainter, rect: QRect, checked: bool, on_highlight: bool
    ) -> None:
        """Draw a selection-mode checkbox: an empty box, or an accent box with a tick.

        ``on_highlight`` is set for the row the list highlights. Its
        background is the selection color, which most themes make the same as
        the accent, so the outline switches to the highlight's text color to
        keep the box visible there.
        """
        box = rect.adjusted(2, 2, -2, -2)
        outline = self._selection_text if on_highlight else self._text_muted
        if checked:
            painter.setBrush(self._accent)
            painter.setPen(QPen(outline if on_highlight else self._accent, 1.0))
        else:
            painter.setBrush(self._input_bg)
            painter.setPen(QPen(outline, 1.0))
        painter.drawRoundedRect(box, 3, 3)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if checked:
            pen = QPen(self._on_accent, max(1.6, box.width() / 8))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            w, h = box.width(), box.height()
            painter.drawPolyline(
                [
                    QPointF(box.x() + w * 0.24, box.y() + h * 0.54),
                    QPointF(box.x() + w * 0.44, box.y() + h * 0.74),
                    QPointF(box.x() + w * 0.78, box.y() + h * 0.30),
                ]
            )

    def _draw_button(
        self,
        painter: QPainter,
        rect: QRect,
        text: str,
        is_selected: bool,
        text_color: QColor | None = None,
    ) -> None:
        """Draw a styled button with background, border, and text."""
        # Draw button background with rounded corners
        painter.setBrush(self._input_bg)
        # Use slightly darker border for better definition
        pen = QPen(self._border)
        pen.setWidth(1)
        painter.setPen(pen)
        radius = 3  # Match QPushButton default radius
        painter.drawRoundedRect(rect, radius, radius)

        # Draw button text
        if text_color:
            painter.setPen(text_color)
        else:
            painter.setPen(self._text_primary)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _maybe_log_stats(self) -> None:
        """Log paint/sizeHint stats every 5 seconds."""
        now = time.time()
        if now - self._last_debug_time >= 5.0:
            _delegate_logger.info(
                f"[DELEGATE-STATS] paint={self._paint_count}, sizeHint={self._sizehint_count} "
                f"in last 5s"
            )
            self._paint_count = 0
            self._sizehint_count = 0
            self._last_debug_time = now

    def sizeHint(  # noqa: N802
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QSize:
        """Calculate the size needed for a stream row."""
        self._sizehint_count += 1

        livestream: Livestream | None = index.data(StreamRole)
        opt_rect: QRect = option.rect
        if not livestream:
            return QSize(opt_rect.width(), 40)

        # Calculate width
        rect_width = opt_rect.width()
        if rect_width <= 0:
            parent = self.parent()
            if parent and hasattr(parent, "viewport"):
                rect_width = parent.viewport().width()
            else:
                rect_width = 600

        # Check cache. Whether the row has a title line is part of the key: a
        # row first measured while offline must not keep its one-line height
        # once the channel goes live.
        style = self._get_style_config()
        has_title_row = bool(
            style["show_title"] and livestream.live and (livestream.game or livestream.title)
        )
        cache_key = (
            livestream.stream_key,
            rect_width,
            self._get_settings_hash(),
            has_title_row,
        )
        if cache_key in self._size_cache:
            return self._size_cache[cache_key]

        # Calculate height using cached font metrics
        font_size = self._get_font_size()
        scale = self._get_scale()
        fm, title_fm = self._get_font_metrics(font_size)

        # Base height: one line + margins (fixed minimum, grow with scale)
        margin_v = max(style["margin_v"], int(style["margin_v"] * scale))
        height = fm.height() + margin_v * 2

        # Add title row height for DEFAULT style when live
        if has_title_row:
            height += title_fm.height() + 4

        result = QSize(rect_width, height)

        # Store in cache with eviction
        if len(self._size_cache) >= self._size_cache_max:
            keys = list(self._size_cache.keys())
            for k in keys[: len(keys) // 2]:
                del self._size_cache[k]
        self._size_cache[cache_key] = result

        return result

    def editorEvent(  # noqa: N802
        self,
        event: QEvent,
        model: QAbstractItemModel,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        """Handle mouse events for button clicks."""
        if event.type() != QEvent.Type.MouseButtonRelease:
            return False
        mouse_event = event if isinstance(event, QMouseEvent) else None
        if not mouse_event:
            return False
        pos = mouse_event.pos()
        row = index.row()
        rects = self._button_rects.get(row, {})

        livestream: Livestream | None = index.data(StreamRole)
        if not livestream:
            return False

        is_playing = index.data(PlayingRole) or False
        channel = livestream.channel

        # Check checkbox click
        if "checkbox" in rects and rects["checkbox"].contains(pos):
            if model and hasattr(model, "toggle_selection"):
                model.toggle_selection(index)
            return True

        # Check play/stop button
        if "play" in rects and rects["play"].contains(pos):
            if is_playing:
                # The launcher tracks what it is playing by stream_key, which
                # for a live YouTube stream is not the channel's unique_key.
                self.stop_clicked.emit(livestream.stream_key)
            else:
                self.play_clicked.emit(livestream)
            return True

        # Check favorite button
        if "favorite" in rects and rects["favorite"].contains(pos):
            self.favorite_clicked.emit(channel.unique_key)
            return True

        # Check auto-launch button
        if "auto_launch" in rects and rects["auto_launch"].contains(pos):
            self.auto_launch_clicked.emit(channel.unique_key)
            return True

        # Check chat button
        if "chat" in rects and rects["chat"].contains(pos):
            video_id = getattr(livestream, "video_id", None) or ""
            self.chat_clicked.emit(channel.channel_id, channel.platform.value, video_id)
            return True

        # Check browser button
        if "browser" in rects and rects["browser"].contains(pos):
            video_id = getattr(livestream, "video_id", None) or ""
            self.browser_clicked.emit(channel.channel_id, channel.platform.value, video_id)
            return True

        return False

    def _player_name(self) -> str:
        """The configured player as a short name ("mpv"), for tooltips."""
        player = str(self._settings.streamlink.player or "").strip()
        name = os.path.basename(player.replace("\\", "/").rstrip("/"))
        return name or "the video player"

    def button_tooltip(self, button: str, livestream: Livestream, is_playing: bool) -> str:
        """What a row button does right now, for the row it is on.

        The buttons are single letters and glyphs, so the tooltip is the only
        place that says what they are; it also has to say which way a toggle
        will go.
        """
        channel = livestream.channel
        if button == "browser":
            return "Open channel page in browser"
        if button == "chat":
            return "Open chat"
        if button == "favorite":
            return "Remove from favorites" if channel.favorite else "Add to favorites"
        if button == "auto_launch":
            if not channel.auto_launch:
                state = "off"
            elif self._settings.streamlink.auto_play_enabled:
                state = "on"
            else:
                state = "on, but auto-play is paused for all channels"
            return (
                f"Auto-play: start the player automatically when this channel goes live ({state})"
            )
        if button == "play":
            if is_playing:
                return "Stop playback"
            if not livestream.live:
                return "Shown as offline: playing asks first, in case it has just gone live"
            return f"Play in {self._player_name()}"
        if button == "checkbox":
            return "Select this channel"
        return ""

    @staticmethod
    def hint_tooltip(part: str, livestream: Livestream) -> str:
        """Tooltip for a part of the row that is not a button."""
        if part == "platform":
            return livestream.channel.platform.label
        if part == "live":
            return "Live" if livestream.live else "Offline"
        return ""

    def helpEvent(  # noqa: N802
        self,
        event: QHelpEvent,
        view: QAbstractItemView,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        """Show tooltip for buttons and private/hidden Chaturbate rooms."""
        if event.type() != QEvent.Type.ToolTip:
            return super().helpEvent(event, view, option, index)

        livestream: Livestream | None = index.data(StreamRole)
        if not livestream:
            return False

        # Check if cursor is over a button — show button tooltip
        # (button tooltips take priority over playing/chaturbate tooltips)
        row = index.row()
        pos = event.pos()
        rects = self._button_rects.get(row, {})
        for btn_name, rect in rects.items():
            if rect.contains(pos):
                tooltip = self.button_tooltip(btn_name, livestream, bool(index.data(PlayingRole)))
                if tooltip:
                    # The player name comes from settings; show it literally
                    QToolTip.showText(event.globalPos(), plain_tooltip(tooltip), view)
                    return True
        for part, rect in self._hint_rects.get(row, {}).items():
            if rect.contains(pos):
                QToolTip.showText(event.globalPos(), self.hint_tooltip(part, livestream), view)
                return True

        # Show "Currently playing" tooltip for playing channels
        if index.data(PlayingRole):
            QToolTip.showText(event.globalPos(), "Currently playing", view)
            return True

        _delegate_logger.info(
            "helpEvent: %s platform=%s live=%s room_status=%s",
            livestream.channel.channel_id,
            livestream.channel.platform.value,
            livestream.live,
            livestream.room_status,
        )

        if livestream.channel.platform == StreamPlatform.CHATURBATE:
            if livestream.room_status is None:
                # Trigger background check
                self.room_status_requested.emit(livestream)
                return False
            if livestream.room_status not in ("public", "offline", "checking"):
                label = livestream.room_status.replace("_", " ").title()
                # room_status is whatever the Chaturbate API sent
                QToolTip.showText(
                    event.globalPos(),
                    plain_tooltip(f"Room is in a {label} show \u2014 stream unavailable"),
                    view,
                )
                return True

        QToolTip.hideText()
        return False

    def clear_button_rects(self) -> None:
        """Clear cached button rects (call on scroll or model reset)."""
        self._button_rects.clear()
        self._hint_rects.clear()
