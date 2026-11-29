"""Custom delegate for painting chat messages."""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QPoint, QRect, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QHelpEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolTip,
    QWidget,
)

from ...chat.emotes.cache import EmoteCache
from ...chat.models import ChatBadge, ChatEmote, ChatMessage
from ...core.settings import BuiltinChatSettings
from ..safe_text import plain_tooltip
from ..theme import get_theme
from .message_model import MessageRole

# Layout constants (base values, scaled by font size ratio at runtime)
PADDING_H = 8
BADGE_SPACING = 2
USERNAME_SPACING = 4
TIMESTAMP_PADDING = 6  # Small gap after timestamp text
_BASE_FONT_SIZE = 10  # Reference font size for layout constants

# Mod-related badge names
MOD_BADGE_NAMES = {"moderator", "vip", "staff", "admin", "broadcaster"}

# Badge IDs that use QPainter fallback icons (YouTube badges without image URLs)
FALLBACK_BADGE_IDS = {"owner", "moderator", "verified", "member"}

# URL detection. Parentheses are allowed inside a URL (Wikipedia titles use
# them); _trim_url() then drops the punctuation that merely follows a link.
URL_RE = re.compile(r'https?://[^\s<>\[\]"\'`]+')
_URL_TRAILING_PUNCTUATION = ".,;:!?"

# @mention detection (must be at start of text or preceded by whitespace)
MENTION_RE = re.compile(r"(?:^|(?<=\s))@(\w+)")

# Shared alignment flags
ALIGN_LEFT_VCENTER = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
ALIGN_WRAP = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap


# One laid-out piece of message text: (text, x, y, width, word_start, word_end).
# word_start/word_end are the absolute character range of the whole word the
# piece came from, so a word broken across lines keeps a single link identity.
_Chunk = tuple[str, int, int, int, int, int]

_ZERO_WIDTH_JOINER = "\u200d"


def _trim_url(url: str) -> str:
    """Drop sentence punctuation that follows a URL rather than belonging to it.

    "see https://example.com/page." links to ".../page", and a closing
    parenthesis is kept only while it balances one inside the URL.
    """
    while url:
        last = url[-1]
        if last in _URL_TRAILING_PUNCTUATION:
            url = url[:-1]
        elif last == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        else:
            break
    return url


def _can_break_before(text: str, index: int) -> bool:
    """Whether a line may break before text[index] without splitting a glyph.

    Combining marks and variation selectors belong to the character before
    them, and a zero-width joiner glues its two neighbours into one emoji.
    """
    char = text[index]
    if unicodedata.category(char).startswith("M") or char == _ZERO_WIDTH_JOINER:
        return False
    return text[index - 1] != _ZERO_WIDTH_JOINER


@dataclass(slots=True)
class PrefixLayout:
    """Prefix layout coordinates computed once for paint() and hit-testing."""

    rect_x: int  # Content area left edge (after PADDING_H)
    rect_y: int  # Content area top edge (after line_spacing)
    available_width: int  # Content area width

    line_height: int  # max(fm.height(), badge_size)
    badge_size: int
    emote_height: int
    fm: QFontMetrics  # Main font metrics (font_size applied)
    scale: float  # Device pixel ratio

    ts_end_x: int  # x after timestamp (= rect_x if no timestamp)
    system_text_lines: int  # Lines consumed by system text (0 if none)
    has_content: bool  # False if system-only message (no user text)

    reply_rect: QRect  # Bounding rect of reply context line (empty if none)

    content_y: int  # y of the badges/username/text line
    badge_rects: list[tuple[QRect, ChatBadge]]  # (bounding_rect, badge)
    notebook_rect: QRect | None

    username_rect: QRect  # Username only (no colon/space)
    text_start_x: int  # x after username + colon/space — where message text begins


@dataclass(slots=True)
class _FontBundle:
    """Cached font variants and their metrics, keyed on font_size."""

    font_size: int
    main: QFont
    main_fm: QFontMetrics
    timestamp: QFont
    timestamp_fm: QFontMetrics
    bold: QFont
    bold_fm: QFontMetrics
    italic: QFont
    italic_fm: QFontMetrics
    reply: QFont
    reply_fm: QFontMetrics


class ChatMessageDelegate(QStyledItemDelegate):
    """Delegate for rendering chat messages in a QListView.

    Paints badges, colored usernames, message text with inline emotes,
    and handles moderation display (strikethrough + opacity).
    Emotes and badges scale to match the configured font size.
    """

    def __init__(self, settings: BuiltinChatSettings, parent: QWidget | None = None):
        super().__init__(parent)
        self.settings = settings
        self._image_store: EmoteCache | None = None
        self._animation_time_ms: int = 0
        # Cache for sizeHint calculations: (msg_id, width, settings_hash) -> QSize
        self._size_cache: dict[tuple[object, ...], QSize] = {}
        self._font_bundle: _FontBundle | None = None
        self._size_cache_max = 2000
        self._scaled_cache: dict[tuple[str, int], QPixmap] = {}
        self._scaled_cache_max = 1200
        self._scaled_animated_cache: dict[tuple[str, int], list[QPixmap]] = {}
        self._scaled_animated_cache_max = 400
        # Theme colors (updated via apply_theme)
        self._load_theme_colors()

    def _load_theme_colors(self) -> None:
        """Load colors from the current theme."""
        theme = get_theme()
        self._text_primary_color = QColor(theme.text_primary)
        self._url_color = QColor(theme.chat_url)
        self._url_color_selected = QColor(theme.chat_url_selected)
        self._system_message_color = QColor(theme.chat_system_message)
        self._text_muted_color = QColor(theme.text_muted)
        self._alt_row_even = QColor(theme.chat_alt_row_even)
        self._alt_row_odd = QColor(theme.chat_alt_row_odd)
        self._mention_highlight = QColor(theme.chat_mention_highlight)
        self._hype_chat_accent = QColor(218, 165, 32)
        self._mention_accent = QColor(255, 165, 0)
        self._chat_bg = QColor(theme.chat_bg)
        self._contrast_cache: dict[tuple[int, int], QColor] = {}

    @staticmethod
    def _relative_luminance(color: QColor) -> float:
        """WCAG 2.0 relative luminance."""

        def linearize(c: int) -> float:
            v = c / 255.0
            return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

        return (
            0.2126 * linearize(color.red())
            + 0.7152 * linearize(color.green())
            + 0.0722 * linearize(color.blue())
        )

    @staticmethod
    def _contrast_ratio(l1: float, l2: float) -> float:
        """WCAG 2.0 contrast ratio between two luminance values."""
        lighter, darker = max(l1, l2), min(l1, l2)
        return (lighter + 0.05) / (darker + 0.05)

    @staticmethod
    def _composite_alpha(overlay: QColor, base: QColor) -> QColor:
        """Composite an ARGB overlay onto an opaque base."""
        a = overlay.alphaF()
        return QColor(
            int(overlay.red() * a + base.red() * (1 - a)),
            int(overlay.green() * a + base.green() * (1 - a)),
            int(overlay.blue() * a + base.blue() * (1 - a)),
        )

    def _ensure_contrast(self, color: QColor, bg: QColor) -> QColor:
        """Adjust username color lightness so it meets WCAG 3.0:1 contrast against bg."""
        key = (color.rgb(), bg.rgb())
        if key in self._contrast_cache:
            return self._contrast_cache[key]

        # Evict oldest 25% when cache is full
        if len(self._contrast_cache) >= 500:
            keys = list(self._contrast_cache.keys())
            for k in keys[: len(keys) // 4]:
                del self._contrast_cache[k]

        fg_lum = self._relative_luminance(color)
        bg_lum = self._relative_luminance(bg)

        if self._contrast_ratio(fg_lum, bg_lum) >= 3.0:
            self._contrast_cache[key] = color
            return color

        # Adjust HSL lightness toward readable range
        hsl: tuple[float, ...] = color.getHslF()  # type: ignore[assignment]
        h: float = hsl[0]
        s: float = hsl[1]
        l: float = hsl[2]  # noqa: E741
        a: float = hsl[3]
        dark_bg = bg_lum < 0.5
        for _ in range(20):
            l = min(l + 0.05, 0.9) if dark_bg else max(l - 0.05, 0.15)  # noqa: E741
            adjusted = QColor.fromHslF(h, s, l, a)
            if self._contrast_ratio(self._relative_luminance(adjusted), bg_lum) >= 3.0:
                self._contrast_cache[key] = adjusted
                return adjusted

        adjusted = QColor.fromHslF(h, s, l, a)
        self._contrast_cache[key] = adjusted
        return adjusted

    def _resolve_display_name(self, message: ChatMessage) -> str:
        """Return display name with nickname if set, e.g. 'nickname (original)'."""
        original = message.user.display_name
        user_key = f"{message.user.platform.value}:{message.user.id}"
        nickname = self.settings.user_nicknames.get(user_key)
        if nickname:
            return f"{nickname} ({original})"
        return original

    def _has_user_note(self, message: ChatMessage) -> bool:
        """Check if the message author has a user note attached."""
        user_key = f"{message.user.platform.value}:{message.user.id}"
        return user_key in self.settings.user_notes

    def _draw_notebook_icon(self, painter: QPainter, x: int, y: int, size: int) -> None:
        """Draw a small notebook icon at the given position using QPainter."""
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Body: warm muted tan/brown rounded rect
        body_color = QColor(180, 155, 110)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(body_color)
        painter.drawRoundedRect(x, y, size, size, 2, 2)

        # Binding strip on left edge
        binding_w = max(size // 5, 2)
        painter.setBrush(QColor(140, 115, 80))
        painter.drawRoundedRect(x, y, binding_w, size, 1, 1)

        # Ruled lines inside the body
        painter.setPen(QColor(120, 100, 70))
        line_x_start = x + binding_w + 1
        line_x_end = x + size - 1
        num_lines = 3
        for i in range(1, num_lines + 1):
            ly = y + (size * i) // (num_lines + 1)
            painter.drawLine(line_x_start, ly, line_x_end, ly)

        painter.restore()

    def _draw_fallback_badge(
        self, painter: QPainter, badge_id: str, x: int, y: int, size: int
    ) -> None:
        """Draw a QPainter fallback badge icon for YouTube badges without image URLs."""
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        cx = x + size / 2.0
        cy = y + size / 2.0
        r = size / 2.0

        if badge_id == "owner":
            # Gold circle with a crown silhouette
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 214, 0))
            painter.drawEllipse(x, y, size, size)
            # Crown: 3 points on top, flat base
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(50, 40, 0))
            m = size * 0.2  # margin
            path = QPainterPath()
            base_y = cy + r * 0.35
            top_y = cy - r * 0.45
            mid_y = cy - r * 0.05
            path.moveTo(x + m, base_y)
            path.lineTo(x + m, mid_y)
            path.lineTo(cx - r * 0.25, top_y)
            path.lineTo(cx, mid_y)
            path.lineTo(cx + r * 0.25, top_y)
            path.lineTo(x + size - m, mid_y)
            path.lineTo(x + size - m, base_y)
            path.closeSubpath()
            painter.drawPath(path)

        elif badge_id == "moderator":
            # Blue circle with a wrench/sword icon
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(94, 132, 241))
            painter.drawEllipse(x, y, size, size)
            # Sword: vertical line with cross-guard
            pen = QPen(QColor(255, 255, 255))
            pen.setWidthF(max(size * 0.12, 1.0))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            # Blade
            painter.drawLine(int(cx), int(cy - r * 0.5), int(cx), int(cy + r * 0.35))
            # Cross-guard
            painter.drawLine(
                int(cx - r * 0.3),
                int(cy - r * 0.05),
                int(cx + r * 0.3),
                int(cy - r * 0.05),
            )
            # Handle
            pen.setWidthF(max(size * 0.15, 1.0))
            painter.setPen(pen)
            painter.drawLine(int(cx), int(cy + r * 0.35), int(cx), int(cy + r * 0.55))

        elif badge_id == "verified":
            # Blue circle with a checkmark
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(94, 132, 241))
            painter.drawEllipse(x, y, size, size)
            pen = QPen(QColor(255, 255, 255))
            pen.setWidthF(max(size * 0.14, 1.0))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            path = QPainterPath()
            path.moveTo(cx - r * 0.35, cy)
            path.lineTo(cx - r * 0.05, cy + r * 0.3)
            path.lineTo(cx + r * 0.35, cy - r * 0.3)
            painter.drawPath(path)

        elif badge_id == "member":
            # Green circle with a star
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(43, 166, 64))
            painter.drawEllipse(x, y, size, size)
            # 5-point star
            import math

            painter.setBrush(QColor(255, 255, 255))
            star = QPainterPath()
            star_r = r * 0.5
            inner_r = star_r * 0.4
            for i in range(5):
                angle = math.radians(-90 + i * 72)
                px = cx + star_r * math.cos(angle)
                py = cy + star_r * math.sin(angle)
                if i == 0:
                    star.moveTo(px, py)
                else:
                    star.lineTo(px, py)
                inner_angle = math.radians(-90 + i * 72 + 36)
                ipx = cx + inner_r * math.cos(inner_angle)
                ipy = cy + inner_r * math.sin(inner_angle)
                star.lineTo(ipx, ipy)
            star.closeSubpath()
            painter.drawPath(star)

        painter.restore()

    def apply_theme(self) -> None:
        """Apply theme colors (call when theme changes).

        Note: We intentionally do NOT invalidate the size cache here because
        theme colors don't affect message height - only layout-affecting settings
        (font size, badges, timestamps) require size recalculation.
        """
        self._load_theme_colors()

    def set_image_store(self, store: EmoteCache) -> None:
        """Set the shared image store."""
        self._image_store = store
        self._scaled_cache.clear()
        self._scaled_animated_cache.clear()

    def set_animated_cache(self, cache: dict[str, list[QPixmap]]) -> None:
        """Legacy no-op: animated frames are now fetched from the image store."""
        self._scaled_cache.clear()
        self._scaled_animated_cache.clear()

    def set_animation_frame(self, elapsed_ms: int) -> None:
        """Set the current global animation time (ms)."""
        self._animation_time_ms = elapsed_ms

    def invalidate_size_cache(self) -> None:
        """Clear the sizeHint cache when settings change or on resize."""
        self._size_cache.clear()
        self._font_bundle = None

    def _get_settings_hash(self) -> tuple[object, ...]:
        """Return a tuple of settings that affect message sizing.

        Built on every call, never memoised: it is part of the size cache key,
        and the settings object is shared and changed from the gear menu,
        Preferences and zoom without this delegate being told. A remembered
        tuple kept serving row heights computed under the old settings.
        """
        return (
            self.settings.font_size,
            self.settings.line_spacing,
            self.settings.show_timestamps,
            self.settings.timestamp_format,
            self.settings.show_badges,
            self.settings.show_mod_badges,
            self.settings.show_emotes,
            self.settings.moderated_message_display,
        )

    def _is_text_replaced(self, message: ChatMessage) -> bool:
        """True when paint() shows "<message deleted>" instead of the text."""
        return message.is_moderated and self.settings.moderated_message_display == "truncated"

    @staticmethod
    def _system_text_line_count(
        fb: _FontBundle, system_text: str, width: int, line_height: int
    ) -> int:
        """Number of line_height rows the word-wrapped system text needs.

        paint() draws the text word-wrapped, so it is measured the same way.
        Dividing the unwrapped width by the row width came up a line short
        whenever a word had to move to the next line, clipping the last line.
        """
        if width <= 0 or line_height <= 0:
            return 1
        bound = fb.italic_fm.boundingRect(
            QRect(0, 0, width, 10000),
            Qt.TextFlag.TextWordWrap,
            system_text,
        )
        return max(1, math.ceil(bound.height() / line_height))

    def _get_font_bundle(self, base_font: QFont) -> _FontBundle:
        """Get or create cached font bundle for the current font_size."""
        size = self.settings.font_size
        if self._font_bundle is not None and self._font_bundle.font_size == size:
            return self._font_bundle

        font = QFont(base_font)
        font.setPointSize(size)

        ts_font = QFont(font)
        ts_font.setPointSize(max(size - 2, 4))

        bold_font = QFont(font)
        bold_font.setBold(True)

        italic_font = QFont(font)
        italic_font.setItalic(True)

        reply_font = QFont(font)
        reply_font.setItalic(True)
        reply_font.setPointSize(max(size - 1, 4))

        self._font_bundle = _FontBundle(
            font_size=size,
            main=font,
            main_fm=QFontMetrics(font),
            timestamp=ts_font,
            timestamp_fm=QFontMetrics(ts_font),
            bold=bold_font,
            bold_fm=QFontMetrics(bold_font),
            italic=italic_font,
            italic_fm=QFontMetrics(italic_font),
            reply=reply_font,
            reply_fm=QFontMetrics(reply_font),
        )
        return self._font_bundle

    def _is_badge_visible(self, badge: ChatBadge) -> bool:
        """Check if a badge should be displayed given current settings."""
        is_mod = badge.name in MOD_BADGE_NAMES
        if not self.settings.show_badges and not is_mod:
            return False
        if not self.settings.show_mod_badges and is_mod:
            return False
        return True

    def _get_emote_height(self, fm: QFontMetrics) -> int:
        """Get emote height scaled to font size."""
        return int(fm.height() * 1.3)

    def _current_scale(self, painter: QPainter) -> float:
        try:
            return float(painter.device().devicePixelRatioF())
        except Exception:
            return 1.0

    def _current_scale_from_option(self, option: QStyleOptionViewItem) -> float:
        widget = option.widget
        if widget is not None:
            try:
                return float(widget.devicePixelRatioF())
            except Exception:
                return 1.0
        return 1.0

    def _get_image_ref_for_scale(self, emote: ChatEmote, scale: float) -> Any:
        if not self._image_store or not getattr(emote, "image_set", None):
            return None
        image_set = emote.image_set.bind(self._image_store)  # type: ignore[union-attr]
        emote.image_set = image_set
        return image_set.get_image_or_loaded(scale=scale)

    def _get_image_ref(self, emote: ChatEmote, painter: QPainter) -> Any:
        return self._get_image_ref_for_scale(emote, self._current_scale(painter))

    def _get_badge_image_ref_for_scale(self, badge: ChatBadge, scale: float) -> Any:
        if not self._image_store or not getattr(badge, "image_set", None):
            return None
        image_set = badge.image_set.bind(self._image_store)  # type: ignore[union-attr]
        badge.image_set = image_set
        return image_set.get_image_or_loaded(scale=scale)

    def _get_loaded_pixmap(self, image_ref: Any) -> QPixmap | None:
        if not image_ref:
            return None
        frames = image_ref.store.get_frames(image_ref.key)
        if frames:
            return frames[0]  # type: ignore[no-any-return]
        if image_ref.is_loaded():
            pixmap = image_ref.store.get(image_ref.key)
            if pixmap and not pixmap.isNull():
                return pixmap  # type: ignore[no-any-return]
        return None

    @staticmethod
    def _scaled_width(pixmap: QPixmap, height: int) -> int:
        if pixmap.isNull() or pixmap.height() <= 0 or height <= 0:
            return 0
        return max(1, int(round(pixmap.width() * (height / pixmap.height()))))

    def _get_scaled_pixmap(
        self, key: str, pixmap: QPixmap, height: int, dpr: float = 1.0
    ) -> QPixmap:
        """Return a cached scaled pixmap for the given key/height."""
        physical_height = int(height * dpr)
        cache_key = (key, physical_height)
        cached = self._scaled_cache.get(cache_key)
        if cached and not cached.isNull():
            return cached
        smooth = Qt.TransformationMode.SmoothTransformation
        scaled = pixmap.scaledToHeight(physical_height, smooth)
        scaled.setDevicePixelRatio(dpr)
        if len(self._scaled_cache) >= self._scaled_cache_max:
            keys = list(self._scaled_cache.keys())
            for k in keys[: len(keys) // 4]:
                del self._scaled_cache[k]
        self._scaled_cache[cache_key] = scaled
        return scaled

    def _get_scaled_animated_frames(
        self, key: str, frames: list[QPixmap], height: int, dpr: float = 1.0
    ) -> list[QPixmap]:
        """Return cached scaled frames for an animated emote."""
        physical_height = int(height * dpr)
        cache_key = (key, physical_height)
        cached = self._scaled_animated_cache.get(cache_key)
        if cached:
            return cached
        smooth = Qt.TransformationMode.SmoothTransformation
        scaled = [frame.scaledToHeight(physical_height, smooth) for frame in frames]
        for frame in scaled:
            frame.setDevicePixelRatio(dpr)
        if len(self._scaled_animated_cache) >= self._scaled_animated_cache_max:
            keys = list(self._scaled_animated_cache.keys())
            for k in keys[: len(keys) // 4]:
                del self._scaled_animated_cache[k]
        self._scaled_animated_cache[cache_key] = scaled
        return scaled

    def _select_animated_frame(self, image_ref: Any, frames: list[QPixmap]) -> QPixmap | None:
        """Select the correct animation frame based on per-frame delays."""
        if not frames:
            return None
        delays = None
        if self._image_store and image_ref:
            delays = self._image_store.get_frame_delays(image_ref.key)
        if delays and len(delays) == len(frames):
            total = sum(delays)
            if total > 0:
                t = self._animation_time_ms % total
                idx = 0
                for delay in delays:
                    if t < delay:
                        break
                    t -= delay
                    idx += 1
                return frames[idx % len(frames)]
        # Fallback: fixed 50ms cadence
        idx = (self._animation_time_ms // 50) % len(frames)
        return frames[idx]

    def _get_badge_size(self, fm: QFontMetrics) -> int:
        """Get badge size scaled to font size."""
        return max(fm.height(), 10)

    def _compute_prefix_layout(
        self, option: QStyleOptionViewItem, message: ChatMessage
    ) -> PrefixLayout:
        """Compute prefix layout coordinates shared by paint() and hit-testing.

        Returns a PrefixLayout with positions for timestamp, system text, reply context,
        badges, notebook icon, username, and text start. Called once per paint/hit-test
        instead of duplicating the math in every method.
        """
        padding_v = self.settings.line_spacing
        opt_rect: QRect = option.rect
        rect = opt_rect.adjusted(PADDING_H, padding_v, -PADDING_H, -padding_v)
        rect_x = rect.x()
        rect_y = rect.y()
        available_width = rect.width()
        x = rect_x
        y = rect_y

        opt_font: QFont = option.font
        fb = self._get_font_bundle(opt_font)
        fm = fb.main_fm
        scale = self._current_scale_from_option(option)

        badge_size = self._get_badge_size(fm)
        emote_height = self._get_emote_height(fm)
        line_height = max(fm.height(), badge_size)

        # Timestamp
        ts_end_x = x
        if self.settings.show_timestamps:
            ts_end_x = x + (
                fb.timestamp_fm.horizontalAdvance(self.settings.ts_measure_text) + TIMESTAMP_PADDING
            )
            x = ts_end_x

        # System text
        system_text_lines = 0
        has_content = True
        if message.is_system and message.system_text:
            remaining = available_width - (x - rect_x)
            system_text_lines = self._system_text_line_count(
                fb, message.system_text, remaining, line_height
            )
            if message.text:
                y += line_height * system_text_lines
                x = rect_x
            else:
                has_content = False

        # Reply context (word-wrapped)
        reply_rect = QRect()
        if has_content and message.reply_parent_display_name:
            reply_text = message.reply_parent_text
            reply_str = f"Replying to @{message.reply_parent_display_name}: {reply_text}"
            remaining = int(available_width - (x - rect_x))
            # Use boundingRect with WordWrap for accurate wrapped height
            bound = fb.reply_fm.boundingRect(
                QRect(0, 0, remaining, 10000),
                Qt.TextFlag.TextWordWrap,
                reply_str,
            )
            reply_height = bound.height()
            reply_rect = QRect(int(x), int(y), remaining, reply_height)
            y += reply_height + 2
            x = rect_x

        # Content line starts here
        content_y = y

        # Badges
        badge_rects: list[tuple[QRect, ChatBadge]] = []
        if (
            has_content
            and message.user.badges
            and (self.settings.show_badges or self.settings.show_mod_badges)
        ):
            badge_y = y + (line_height - badge_size) // 2
            for badge in message.user.badges:
                if not self._is_badge_visible(badge):
                    continue
                image_ref = self._get_badge_image_ref_for_scale(badge, scale)
                pixmap = self._get_loaded_pixmap(image_ref)
                if (pixmap and not pixmap.isNull()) or badge.id in FALLBACK_BADGE_IDS:
                    badge_rects.append(
                        (
                            QRect(int(x), int(badge_y), badge_size, badge_size),
                            badge,
                        )
                    )
                    x += badge_size + BADGE_SPACING

        # Notebook icon
        notebook_rect = None
        if has_content and self._has_user_note(message):
            note_y = y + (line_height - badge_size) // 2
            notebook_rect = QRect(int(x), int(note_y), badge_size, badge_size)
            x += badge_size + BADGE_SPACING

        # Username
        username_rect = QRect()
        text_start_x = int(x)
        if has_content:
            name_text = self._resolve_display_name(message)
            name_width = fb.bold_fm.horizontalAdvance(name_text)
            username_rect = QRect(int(x), int(y), int(name_width), line_height)
            suffix = " " if message.is_action else ": "
            text_start_x = int(x) + fb.bold_fm.horizontalAdvance(name_text + suffix)

        return PrefixLayout(
            rect_x=rect_x,
            rect_y=rect_y,
            available_width=available_width,
            line_height=line_height,
            badge_size=badge_size,
            emote_height=emote_height,
            fm=fm,
            scale=scale,
            ts_end_x=ts_end_x,
            system_text_lines=system_text_lines,
            has_content=has_content,
            reply_rect=reply_rect,
            content_y=content_y,
            badge_rects=badge_rects,
            notebook_rect=notebook_rect,
            username_rect=username_rect,
            text_start_x=text_start_x,
        )

    def paint(  # noqa: N802
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        """Paint a chat message."""
        message: ChatMessage | None = index.data(MessageRole)
        if not message:
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Background
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        opt_rect: QRect = option.rect
        opt_palette = option.palette
        opt_font: QFont = option.font
        if is_selected:
            painter.fillRect(opt_rect, opt_palette.highlight())
        elif message.is_system:
            # System message background - semi-transparent purple
            sys_bg = QColor(self._system_message_color)
            sys_bg.setAlpha(40)
            painter.fillRect(opt_rect, sys_bg)
        elif message.is_hype_chat:
            hype_bg = QColor(self._hype_chat_accent)
            hype_bg.setAlpha(30)
            painter.fillRect(opt_rect, hype_bg)
            # Left accent bar for hype chat
            accent_rect = QRect(opt_rect.x(), opt_rect.y(), 3, opt_rect.height())
            painter.fillRect(accent_rect, self._hype_chat_accent)
        elif message.is_mention:
            painter.fillRect(opt_rect, self._mention_highlight)
            # Left accent bar for mentions
            accent_rect = QRect(opt_rect.x(), opt_rect.y(), 3, opt_rect.height())
            painter.fillRect(accent_rect, self._mention_accent)
        elif self.settings.show_alternating_rows:
            if index.row() % 2 == 0:
                color = self._alt_row_even
            else:
                color = self._alt_row_odd
            if color.alpha() > 0:
                painter.fillRect(opt_rect, color)

        # Apply moderation display mode
        mod_display = self.settings.moderated_message_display
        if message.is_moderated:
            if mod_display == "hidden":
                painter.restore()
                return
            painter.setOpacity(0.5)

        # Compute prefix layout (shared coordinates for all elements)
        layout = self._compute_prefix_layout(option, message)
        fb = self._get_font_bundle(opt_font)

        painter.setFont(fb.main)

        # Highlight text color for selected state
        highlight_color = opt_palette.highlightedText().color() if is_selected else None

        # Timestamp (optional)
        if self.settings.show_timestamps:
            ts_text = message.timestamp.astimezone().strftime(self.settings.ts_strftime)
            painter.setPen(highlight_color if is_selected else self._text_muted_color)
            painter.setFont(fb.timestamp)
            ts_width = fb.timestamp_fm.horizontalAdvance(ts_text) + TIMESTAMP_PADDING
            painter.drawText(
                layout.rect_x,
                layout.rect_y,
                ts_width,
                layout.line_height,
                ALIGN_LEFT_VCENTER,
                ts_text,
            )
            painter.setFont(fb.main)

        # System message text (USERNOTICE - subs, raids, etc.)
        if message.is_system and message.system_text:
            painter.setFont(fb.italic)
            painter.setPen(highlight_color if is_selected else self._system_message_color)
            remaining = layout.available_width - (layout.ts_end_x - layout.rect_x)
            painter.drawText(
                layout.ts_end_x,
                layout.rect_y,
                remaining,
                layout.line_height * layout.system_text_lines,
                ALIGN_WRAP,
                message.system_text,
            )
            painter.setFont(fb.main)
            if not layout.has_content:
                painter.restore()
                return

        # Reply context (word-wrapped, shown above the message)
        if message.reply_parent_display_name and not layout.reply_rect.isEmpty():
            painter.setFont(fb.reply)
            painter.setPen(highlight_color if is_selected else self._text_muted_color)
            reply_text = message.reply_parent_text
            reply_str = f"Replying to @{message.reply_parent_display_name}: {reply_text}"
            painter.drawText(layout.reply_rect, ALIGN_WRAP, reply_str)
            painter.setFont(fb.main)

        # Badges (draw at layout-computed positions)
        for badge_rect, badge in layout.badge_rects:
            bx, by = badge_rect.x(), badge_rect.y()
            if not badge.image_set or not self._image_store:
                if badge.id in FALLBACK_BADGE_IDS:
                    self._draw_fallback_badge(painter, badge.id, bx, by, layout.badge_size)
                continue
            image_set = badge.image_set.bind(self._image_store)
            badge.image_set = image_set
            image_ref = image_set.get_image_or_loaded(scale=self._current_scale(painter))
            pixmap = image_ref.pixmap_or_load() if image_ref else None
            if pixmap and not pixmap.isNull():
                painter.drawPixmap(bx, by, layout.badge_size, layout.badge_size, pixmap)

        # Notebook icon for users with notes
        if layout.notebook_rect:
            self._draw_notebook_icon(
                painter,
                layout.notebook_rect.x(),
                layout.notebook_rect.y(),
                layout.badge_size,
            )

        # Username
        painter.setFont(fb.bold)

        if self.settings.use_platform_name_colors:
            user_color = QColor(message.user.color) if message.user.color else QColor(180, 130, 255)
        else:
            user_color = QColor(100, 180, 220)

        if not is_selected:
            if message.is_mention:
                effective_bg = self._composite_alpha(self._mention_highlight, self._chat_bg)
            elif message.is_system:
                sys_bg = QColor(self._system_message_color)
                sys_bg.setAlpha(40)
                effective_bg = self._composite_alpha(sys_bg, self._chat_bg)
            elif message.is_hype_chat:
                hype_bg = QColor(self._hype_chat_accent)
                hype_bg.setAlpha(30)
                effective_bg = self._composite_alpha(hype_bg, self._chat_bg)
            elif self.settings.show_alternating_rows:
                row_color = self._alt_row_even if index.row() % 2 == 0 else self._alt_row_odd
                effective_bg = self._composite_alpha(row_color, self._chat_bg)
            else:
                effective_bg = self._chat_bg
            user_color = self._ensure_contrast(user_color, effective_bg)

        painter.setPen(highlight_color if is_selected else user_color)

        name_text = self._resolve_display_name(message)
        name_draw_width = layout.text_start_x - layout.username_rect.x()
        if message.is_action:
            painter.drawText(
                layout.username_rect.x(),
                layout.content_y,
                name_draw_width,
                layout.line_height,
                ALIGN_LEFT_VCENTER,
                name_text,
            )
        else:
            painter.drawText(
                layout.username_rect.x(),
                layout.content_y,
                name_draw_width,
                layout.line_height,
                ALIGN_LEFT_VCENTER,
                name_text + ": ",
            )

        # Message text (with inline emotes)
        painter.setFont(fb.main)
        if is_selected:
            painter.setPen(highlight_color)
        elif message.is_action:
            painter.setPen(user_color)
        else:
            painter.setPen(self._text_primary_color)

        # Truncated mode: replace text with "<message deleted>"
        if message.is_moderated and mod_display == "truncated":
            painter.setPen(highlight_color if is_selected else self._text_muted_color)
            remaining_width = layout.available_width - (layout.text_start_x - layout.rect_x)
            painter.drawText(
                layout.text_start_x,
                layout.content_y,
                remaining_width,
                layout.line_height,
                ALIGN_LEFT_VCENTER,
                "<message deleted>",
            )
            painter.restore()
            return

        msg_text = message.text
        text_x = layout.text_start_x
        text_y = layout.content_y
        wrap_x = layout.rect_x

        if self.settings.show_emotes and message.emote_positions:
            self._paint_text_with_emotes(
                painter,
                msg_text,
                message.emote_positions,
                text_x,
                text_y,
                layout.line_height,
                layout.emote_height,
                layout.available_width - (text_x - layout.rect_x),
                layout.fm,
                message.is_moderated,
                is_selected=is_selected,
                dpr=self._current_scale(painter),
                wrap_x=wrap_x,
            )
        else:
            remaining_width = layout.available_width - (text_x - layout.rect_x)
            self._paint_wrapped_text(
                painter,
                msg_text,
                text_x,
                text_y,
                remaining_width,
                layout.line_height,
                layout.fm,
                message.is_moderated,
                is_selected=is_selected,
                wrap_x=wrap_x,
            )

        painter.restore()

    def _paint_text_with_emotes(
        self,
        painter: QPainter,
        text: str,
        emote_positions: list[tuple[int, int, ChatEmote]],
        x: int,
        y: int,
        line_height: int,
        emote_height: int,
        available_width: int,
        fm: QFontMetrics,
        is_moderated: bool,
        is_selected: bool = False,
        dpr: float = 1.0,
        wrap_x: int | None = None,
    ) -> None:
        """Paint text with inline emotes, wrapping at available_width."""
        start_x = wrap_x if wrap_x is not None else x
        current_x = x
        current_y = y
        right_edge = x + available_width
        last_end = 0
        url_ranges = self._get_url_ranges(text)
        mention_ranges = self._get_mention_ranges(text)
        last_emote_rect: QRect | None = None

        for start, end, emote in emote_positions:
            # Draw text before emote (word-by-word wrapping)
            if start > last_end:
                prev_y = current_y
                segment = text[last_end:start]
                current_x, current_y = self._draw_wrapping_text(
                    painter,
                    segment,
                    current_x,
                    current_y,
                    start_x,
                    right_edge,
                    line_height,
                    fm,
                    is_moderated,
                    url_ranges=url_ranges,
                    mention_ranges=mention_ranges,
                    text_offset=last_end,
                    is_selected=is_selected,
                )
                if current_y != prev_y:
                    last_emote_rect = None

            # Draw emote (wrap whole emote if it doesn't fit)
            image_ref = self._get_image_ref(emote, painter)
            frames = image_ref.frames_or_load() if image_ref else None
            if frames and self.settings.animate_emotes:
                key = image_ref.key if image_ref else f"emote:{emote.provider}:{emote.id}"
                scaled_frames = self._get_scaled_animated_frames(key, frames, emote_height, dpr)
                pixmap = self._select_animated_frame(image_ref, scaled_frames)
            elif frames:
                key = image_ref.key if image_ref else f"emote:{emote.provider}:{emote.id}"
                scaled_frames = self._get_scaled_animated_frames(key, frames, emote_height, dpr)
                pixmap = scaled_frames[0] if scaled_frames else frames[0]
            else:
                pixmap = image_ref.pixmap_or_load() if image_ref else None
            if pixmap and not pixmap.isNull():
                if frames:
                    scaled = pixmap
                else:
                    key = image_ref.key if image_ref else f"emote:{emote.provider}:{emote.id}"
                    scaled = self._get_scaled_pixmap(key, pixmap, emote_height, dpr)
                emote_w = int(scaled.width() / scaled.devicePixelRatio())
                if emote.zero_width and last_emote_rect is not None:
                    overlay_x = int(last_emote_rect.x() + (last_emote_rect.width() - emote_w) / 2)
                    overlay_y = int(last_emote_rect.y())
                    painter.drawPixmap(overlay_x, overlay_y, scaled)
                    last_end = end
                    continue
                if current_x + emote_w > right_edge and current_x > start_x:
                    current_x = start_x
                    current_y += line_height
                    last_emote_rect = None
                emote_y = current_y + (line_height - emote_height) // 2
                painter.drawPixmap(int(current_x), int(emote_y), scaled)
                last_emote_rect = QRect(int(current_x), int(emote_y), int(emote_w), emote_height)
                current_x += emote_w
            else:
                emote_text = text[start:end] if end <= len(text) else emote.name
                # An emote whose image has not loaded is measured as one
                # unbreakable unit by sizeHint() and the hit-tests, so it is
                # drawn as one here too.
                current_x, current_y = self._draw_wrapping_text(
                    painter,
                    emote_text,
                    current_x,
                    current_y,
                    start_x,
                    right_edge,
                    line_height,
                    fm,
                    is_moderated,
                    is_selected=is_selected,
                    break_long_words=False,
                )
                last_emote_rect = None

            last_end = end

        # Draw remaining text after last emote
        if last_end < len(text):
            segment = text[last_end:]
            self._draw_wrapping_text(
                painter,
                segment,
                current_x,
                current_y,
                start_x,
                right_edge,
                line_height,
                fm,
                is_moderated,
                url_ranges=url_ranges,
                mention_ranges=mention_ranges,
                text_offset=last_end,
                is_selected=is_selected,
            )

    @staticmethod
    def _get_url_ranges(text: str) -> list[tuple[int, int, str]]:
        """Find all URLs in text, returning (start, end, url) tuples."""
        ranges: list[tuple[int, int, str]] = []
        for m in URL_RE.finditer(text):
            url = _trim_url(m.group())
            if url.endswith("://"):
                continue  # nothing but punctuation followed the scheme
            ranges.append((m.start(), m.start() + len(url), url))
        return ranges

    @staticmethod
    def _get_mention_ranges(text: str) -> list[tuple[int, int, str]]:
        """Find all @mentions in text, returning (start, end, username) tuples.

        start/end cover the full '@username' span; username is without '@'.
        """
        return [(m.start(), m.end(), m.group(1)) for m in MENTION_RE.finditer(text)]

    @staticmethod
    def _fit_prefix(text: str, width: int, fm: QFontMetrics) -> int:
        """How many leading characters of text fit in width (always at least 1)."""
        low, high = 1, len(text) - 1
        while low < high:
            mid = (low + high + 1) // 2
            if fm.horizontalAdvance(text[:mid]) <= width:
                low = mid
            else:
                high = mid - 1
        # Step back to a place where breaking does not split a glyph.
        cut = low
        while cut > 1 and not _can_break_before(text, cut):
            cut -= 1
        return cut if _can_break_before(text, cut) else low

    def _layout_words(
        self,
        text: str,
        current_x: int,
        current_y: int,
        start_x: int,
        right_edge: int,
        line_height: int,
        fm: QFontMetrics,
        text_offset: int = 0,
        break_long_words: bool = True,
    ) -> tuple[list[_Chunk], int, int]:
        """Lay text out word by word, wrapping at right_edge.

        Returns (chunks, current_x, current_y): the pieces to draw and the
        position after the last one. text_offset is where this segment starts
        in the full message text.

        This is the only place that decides where message text wraps. paint(),
        sizeHint() and every hit-test go through it, so what is drawn, how tall
        the row is and what a click lands on cannot drift apart.

        A word moves to the next line when it does not fit on the current one.
        A word wider than a whole line (a long URL, unbroken spam) is then
        broken by characters; drawn in one piece it ran past the right edge
        and was cut off by the viewport.
        """
        chunks: list[_Chunk] = []
        char_pos = 0
        for i, word in enumerate(text.split(" ")):
            # Add space before word (except first word if at line start after emote)
            draw_word = word if i == 0 else " " + word
            word_width = fm.horizontalAdvance(draw_word)

            # Absolute position of the word (excluding the leading space)
            word_start = text_offset + char_pos + (0 if i == 0 else 1)
            word_end = word_start + len(word)

            # Wrap if this word doesn't fit (but not if we're at the start of a line)
            if current_x + word_width > right_edge and current_x > start_x:
                current_x = start_x
                current_y += line_height
                # Remove leading space after wrap
                if draw_word.startswith(" "):
                    draw_word = draw_word[1:]
                    word_width = fm.horizontalAdvance(draw_word)

            if break_long_words:
                while current_x + word_width > right_edge and len(draw_word) > 1:
                    cut = self._fit_prefix(draw_word, right_edge - current_x, fm)
                    head = draw_word[:cut]
                    head_width = fm.horizontalAdvance(head)
                    chunks.append((head, current_x, current_y, head_width, word_start, word_end))
                    draw_word = draw_word[cut:]
                    word_width = fm.horizontalAdvance(draw_word)
                    current_x = start_x
                    current_y += line_height

            if draw_word:
                chunks.append((draw_word, current_x, current_y, word_width, word_start, word_end))
                current_x += word_width

            char_pos += len(word) if i == 0 else 1 + len(word)

        return chunks, current_x, current_y

    def _draw_wrapping_text(
        self,
        painter: QPainter,
        text: str,
        current_x: int,
        current_y: int,
        start_x: int,
        right_edge: int,
        line_height: int,
        fm: QFontMetrics,
        is_moderated: bool,
        url_ranges: list[tuple[int, int, str]] | None = None,
        mention_ranges: list[tuple[int, int, str]] | None = None,
        text_offset: int = 0,
        is_selected: bool = False,
        break_long_words: bool = True,
    ) -> tuple[int, int]:
        """Draw text word-by-word, wrapping to the next line as needed.

        Returns (current_x, current_y) after drawing.
        url_ranges are absolute (start, end, url) tuples in the full message text.
        mention_ranges are absolute (start, end, username) tuples in the full message text.
        text_offset is the position of this segment in the full message text.
        """
        chunks, end_x, end_y = self._layout_words(
            text,
            current_x,
            current_y,
            start_x,
            right_edge,
            line_height,
            fm,
            text_offset,
            break_long_words,
        )
        for draw_word, x, y, word_width, word_start, word_end in chunks:
            # Check if word is part of a URL
            in_url = False
            if url_ranges and not is_moderated:
                for url_start, url_end, _ in url_ranges:
                    if word_start < url_end and word_end > url_start:
                        in_url = True
                        break

            # Check if word is an @mention
            in_mention = False
            if not in_url and mention_ranges and not is_moderated:
                for m_start, m_end, _ in mention_ranges:
                    if word_start < m_end and word_end > m_start:
                        in_mention = True
                        break

            if in_url:
                saved_pen = painter.pen()
                url_color = self._url_color_selected if is_selected else self._url_color
                painter.setPen(url_color)
                font = painter.font()
                font.setUnderline(True)
                painter.setFont(font)
                painter.drawText(x, y, word_width + 2, line_height, ALIGN_LEFT_VCENTER, draw_word)
                font.setUnderline(False)
                painter.setFont(font)
                painter.setPen(saved_pen)
            elif in_mention:
                saved_pen = painter.pen()
                mention_color = self._url_color_selected if is_selected else self._url_color
                painter.setPen(mention_color)
                painter.drawText(x, y, word_width + 2, line_height, ALIGN_LEFT_VCENTER, draw_word)
                painter.setPen(saved_pen)
            elif is_moderated:
                self._draw_strikethrough_text(painter, x, y, word_width, line_height, draw_word, fm)
            else:
                painter.drawText(x, y, word_width + 2, line_height, ALIGN_LEFT_VCENTER, draw_word)

        return end_x, end_y

    def _paint_wrapped_text(
        self,
        painter: QPainter,
        text: str,
        x: int,
        y: int,
        available_width: int,
        line_height: int,
        fm: QFontMetrics,
        is_moderated: bool,
        is_selected: bool = False,
        wrap_x: int | None = None,
    ) -> None:
        """Paint text with word wrapping."""
        right_edge = x + available_width
        start_x = wrap_x if wrap_x is not None else x
        url_ranges = self._get_url_ranges(text)
        mention_ranges = self._get_mention_ranges(text)
        self._draw_wrapping_text(
            painter,
            text,
            x,
            y,
            start_x,
            right_edge,
            line_height,
            fm,
            is_moderated,
            url_ranges=url_ranges,
            mention_ranges=mention_ranges,
            text_offset=0,
            is_selected=is_selected,
        )

    def _draw_strikethrough_text(
        self,
        painter: QPainter,
        x: int,
        y: int,
        width: int,
        height: int,
        text: str,
        fm: QFontMetrics,
    ) -> None:
        """Draw text with strikethrough for moderated messages."""
        font = painter.font()
        font.setStrikeOut(True)
        painter.setFont(font)
        painter.drawText(x, y, width, height, ALIGN_LEFT_VCENTER, text)
        font.setStrikeOut(False)
        painter.setFont(font)

    def sizeHint(  # noqa: N802
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QSize:
        """Calculate the size needed for a message.

        Uses caching to avoid expensive recalculation on every layout pass.
        Cache is keyed by message ID, available width, and relevant settings.
        """
        message: ChatMessage | None = index.data(MessageRole)
        opt_rect: QRect = option.rect
        if not message:
            return QSize(opt_rect.width(), 24)

        # Hidden moderated messages take zero height
        if message.is_moderated and self.settings.moderated_message_display == "hidden":
            return QSize(opt_rect.width(), 0)

        # Calculate available width early for cache lookup
        rect_width = opt_rect.width()
        if rect_width <= 0:
            parent = self.parent()
            if parent and hasattr(parent, "viewport"):
                rect_width = parent.viewport().width()
            else:
                rect_width = 400
        available_width = max(rect_width - PADDING_H * 2, 200)

        # Check cache. is_moderated is part of the key because deleting a
        # message changes its height ("truncated" shows a single line).
        cache_key = (
            message.id,
            available_width,
            message.is_moderated,
            self._get_settings_hash(),
        )
        if cache_key in self._size_cache:
            return self._size_cache[cache_key]

        # Cache miss - calculate size
        padding_v = self.settings.line_spacing
        opt_font: QFont = option.font
        fb = self._get_font_bundle(opt_font)
        fm = fb.main_fm
        scale = self._current_scale_from_option(option)

        badge_size = self._get_badge_size(fm)
        emote_height = self._get_emote_height(fm)
        text_line_height = max(fm.height(), badge_size)  # what paint() advances by
        line_height = text_line_height + padding_v

        # Prefix width (timestamp + badges + username)
        prefix_width = 0
        ts_width_only = 0
        if self.settings.show_timestamps:
            ts_w = (
                fb.timestamp_fm.horizontalAdvance(self.settings.ts_measure_text) + TIMESTAMP_PADDING
            )
            prefix_width += ts_w
            ts_width_only = ts_w
        if message.user.badges and (self.settings.show_badges or self.settings.show_mod_badges):
            badge_count = sum(1 for b in message.user.badges if self._is_badge_visible(b))
            prefix_width += badge_count * (badge_size + BADGE_SPACING)

        if self._has_user_note(message):
            prefix_width += badge_size + BADGE_SPACING

        suffix = ": " if not message.is_action else " "
        name_text = self._resolve_display_name(message) + suffix
        prefix_width += fb.bold_fm.horizontalAdvance(name_text)

        # Calculate number of lines needed via wrapping simulation
        # First line has reduced width (after prefix); wrapped lines get full width
        first_line_width = available_width - prefix_width
        if first_line_width <= 0:
            first_line_width = available_width

        if self._is_text_replaced(message):
            # paint() draws "<message deleted>" on one line instead of the text
            lines = 1
        elif self.settings.show_emotes and message.emote_positions:
            lines = self._compute_wrapped_lines_with_emotes(
                message.text,
                message.emote_positions,
                first_line_width,
                fm,
                emote_height,
                scale,
                wrap_width=available_width,
            )
        else:
            text_width = fm.horizontalAdvance(message.text)
            lines = 1
            if text_width > first_line_width:
                # Simulate word wrapping
                lines = self._compute_wrapped_lines(
                    message.text, first_line_width, fm, wrap_width=available_width
                )

        # Reply context (word-wrapped height)
        # Use width after timestamp offset, matching the paint layout
        extra_reply_height = 0
        if message.reply_parent_display_name:
            reply_str = (
                f"Replying to @{message.reply_parent_display_name}: {message.reply_parent_text}"
            )
            reply_available = int(available_width - ts_width_only)
            bound = fb.reply_fm.boundingRect(
                QRect(0, 0, reply_available, 10000),
                Qt.TextFlag.TextWordWrap,
                reply_str,
            )
            extra_reply_height = bound.height() + 2

        # System messages need extra lines for system_text
        # System text is drawn after timestamp only (before badges/username), so use ts_width_only
        extra_lines = 0
        if message.is_system and message.system_text:
            sys_available = max(available_width - ts_width_only, 200)
            extra_lines = self._system_text_line_count(
                fb, message.system_text, sys_available, text_line_height
            )
            if not message.text:
                lines = 0  # Only system text, no user message line

        height = max(
            line_height * (lines + extra_lines) + extra_reply_height + padding_v * 2,
            emote_height + padding_v * 2,
        )
        result = QSize(available_width, height)

        # Store in cache (with size limit - evict oldest 25% when full)
        if len(self._size_cache) >= self._size_cache_max:
            keys = list(self._size_cache.keys())
            for k in keys[: len(keys) // 4]:
                del self._size_cache[k]
        self._size_cache[cache_key] = result

        return result

    def helpEvent(  # noqa: N802
        self,
        event: QHelpEvent,
        view: QAbstractItemView,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        """Show emote tooltip on hover."""
        if not isinstance(event, QHelpEvent):
            return super().helpEvent(event, view, option, index)

        message: ChatMessage | None = index.data(MessageRole)
        if not message or not message.emote_positions:
            QToolTip.hideText()
            return True

        emote = self._get_emote_at_position(event.pos(), option, message)
        if emote:
            provider_names = {
                "twitch": "Twitch",
                "kick": "Kick",
                "7tv": "7TV",
                "bttv": "BTTV",
                "ffz": "FFZ",
            }
            provider = provider_names.get(emote.provider, emote.provider)
            # A Kick emote's name is whatever the chatter typed inside
            # [emote:id:name], so it must not reach the tooltip as markup.
            QToolTip.showText(event.globalPos(), plain_tooltip(f"{emote.name}\n({provider})"))
        else:
            QToolTip.hideText()
        return True

    def _get_username_rect(self, option: QStyleOptionViewItem, message: ChatMessage) -> QRect:
        """Get the bounding rect of the username in a message item."""
        layout = self._compute_prefix_layout(option, message)
        if not layout.has_content:
            return QRect()
        return layout.username_rect

    def _get_emote_at_position(
        self, pos: QPoint, option: QStyleOptionViewItem, message: ChatMessage
    ) -> ChatEmote | None:
        """Find which emote (if any) is at the given position, accounting for wrapping."""
        if self._is_text_replaced(message):
            return None  # the emotes are not painted
        layout = self._compute_prefix_layout(option, message)
        if not layout.has_content:
            return None

        text = message.text
        last_end = 0
        start_x = layout.rect_x
        current_x = layout.text_start_x
        current_y = layout.content_y
        right_edge = layout.rect_x + layout.available_width
        last_emote_rect: QRect | None = None

        for start, end, emote in message.emote_positions:
            # Advance past text before emote (with wrapping)
            if start > last_end:
                prev_y = current_y
                segment = text[last_end:start]
                current_x, current_y = self._advance_wrapping_text(
                    segment,
                    current_x,
                    current_y,
                    start_x,
                    right_edge,
                    layout.line_height,
                    layout.fm,
                )
                if current_y != prev_y:
                    last_emote_rect = None

            # Emote rect (with wrapping)
            image_ref = self._get_image_ref_for_scale(emote, layout.scale)
            pixmap = self._get_loaded_pixmap(image_ref)
            if pixmap and not pixmap.isNull():
                emote_w = self._scaled_width(pixmap, layout.emote_height)
            else:
                emote_text = text[start:end] if end <= len(text) else emote.name
                emote_w = layout.fm.horizontalAdvance(emote_text)

            if emote.zero_width and last_emote_rect is not None:
                overlay_x = int(last_emote_rect.x() + (last_emote_rect.width() - emote_w) / 2)
                emote_rect = QRect(
                    int(overlay_x),
                    int(last_emote_rect.y()),
                    int(emote_w),
                    layout.emote_height,
                )
                if emote_rect.contains(pos):
                    return emote
                last_end = end
                continue
            if current_x + emote_w > right_edge and current_x > start_x:
                current_x = start_x
                current_y += layout.line_height
                last_emote_rect = None

            emote_y_pos = current_y + (layout.line_height - layout.emote_height) // 2
            emote_rect = QRect(int(current_x), int(emote_y_pos), int(emote_w), layout.emote_height)
            if emote_rect.contains(pos):
                return emote
            current_x += emote_w
            last_emote_rect = emote_rect
            last_end = end

        return None

    def _get_url_at_position(
        self, pos: QPoint, option: QStyleOptionViewItem, message: ChatMessage
    ) -> str | None:
        """Find which URL (if any) is at the given position, accounting for wrapping.

        A moderated message has no links: paint() draws its text struck
        through with no link styling, or replaces it with "<message deleted>",
        so a click must not open a URL the user can no longer see as one.
        """
        if message.is_moderated:
            return None
        url_ranges = self._get_url_ranges(message.text)
        if not url_ranges:
            return None

        layout = self._compute_prefix_layout(option, message)
        if not layout.has_content:
            return None

        text = message.text
        start_x = layout.rect_x
        current_x = layout.text_start_x
        current_y = layout.content_y
        right_edge = layout.rect_x + layout.available_width
        has_base_emote = False

        if message.emote_positions:
            last_end = 0
            for em_start, em_end, emote in message.emote_positions:
                if em_start > last_end:
                    segment = text[last_end:em_start]
                    prev_y = current_y
                    result = self._check_url_words_at_pos(
                        segment,
                        current_x,
                        current_y,
                        start_x,
                        right_edge,
                        layout.line_height,
                        layout.fm,
                        pos,
                        url_ranges,
                        last_end,
                    )
                    if result:
                        return result
                    current_x, current_y = self._advance_wrapping_text(
                        segment,
                        current_x,
                        current_y,
                        start_x,
                        right_edge,
                        layout.line_height,
                        layout.fm,
                    )
                    if current_y != prev_y:
                        has_base_emote = False
                # Skip emote
                image_ref = self._get_image_ref_for_scale(emote, layout.scale)
                pixmap = self._get_loaded_pixmap(image_ref)
                if pixmap and not pixmap.isNull():
                    emote_w = self._scaled_width(pixmap, layout.emote_height)
                else:
                    emote_text = text[em_start:em_end] if em_end <= len(text) else emote.name
                    emote_w = layout.fm.horizontalAdvance(emote_text)
                if emote.zero_width and has_base_emote:
                    last_end = em_end
                    continue
                if current_x + emote_w > right_edge and current_x > start_x:
                    current_x = start_x
                    current_y += layout.line_height
                    has_base_emote = False
                current_x += emote_w
                has_base_emote = True
                last_end = em_end

            if last_end < len(text):
                segment = text[last_end:]
                result = self._check_url_words_at_pos(
                    segment,
                    current_x,
                    current_y,
                    start_x,
                    right_edge,
                    layout.line_height,
                    layout.fm,
                    pos,
                    url_ranges,
                    last_end,
                )
                if result:
                    return result
        else:
            result = self._check_url_words_at_pos(
                text,
                current_x,
                current_y,
                start_x,
                right_edge,
                layout.line_height,
                layout.fm,
                pos,
                url_ranges,
                0,
            )
            if result:
                return result

        return None

    def _check_url_words_at_pos(
        self,
        text: str,
        current_x: int,
        current_y: int,
        start_x: int,
        right_edge: int,
        line_height: int,
        fm: QFontMetrics,
        pos: QPoint,
        url_ranges: list[tuple[int, int, str]],
        text_offset: int,
    ) -> str | None:
        """Check if pos hits any URL word in the given text segment."""
        return self._range_value_at_pos(
            text,
            current_x,
            current_y,
            start_x,
            right_edge,
            line_height,
            fm,
            pos,
            url_ranges,
            text_offset,
        )

    def _range_value_at_pos(
        self,
        text: str,
        current_x: int,
        current_y: int,
        start_x: int,
        right_edge: int,
        line_height: int,
        fm: QFontMetrics,
        pos: QPoint,
        ranges: list[tuple[int, int, str]],
        text_offset: int,
    ) -> str | None:
        """Return the value of the URL or mention range drawn under pos, if any.

        ranges are absolute (start, end, value) tuples in the full message text.
        """
        chunks, _, _ = self._layout_words(
            text, current_x, current_y, start_x, right_edge, line_height, fm, text_offset
        )
        for _, x, y, word_width, word_start, word_end in chunks:
            for range_start, range_end, value in ranges:
                if word_start < range_end and word_end > range_start:
                    if QRect(x, y, word_width, line_height).contains(pos):
                        return value
                    break
        return None

    def _advance_wrapping_text(
        self,
        text: str,
        current_x: int,
        current_y: int,
        start_x: int,
        right_edge: int,
        line_height: int,
        fm: QFontMetrics,
    ) -> tuple[int, int]:
        """Advance position through text with word wrapping (no drawing).

        Returns (current_x, current_y) after the text.
        """
        _, current_x, current_y = self._layout_words(
            text, current_x, current_y, start_x, right_edge, line_height, fm
        )
        return current_x, current_y

    def _get_badge_at_position(
        self, pos: QPoint, option: QStyleOptionViewItem, message: ChatMessage
    ) -> ChatBadge | None:
        """Find which badge (if any) is at the given position."""
        has_badges = message.user.badges and (
            self.settings.show_badges or self.settings.show_mod_badges
        )
        has_note = self._has_user_note(message)
        if not has_badges and not has_note:
            return None

        layout = self._compute_prefix_layout(option, message)
        if not layout.has_content:
            return None

        for badge_rect, badge in layout.badge_rects:
            if badge_rect.contains(pos):
                return badge

        if layout.notebook_rect and layout.notebook_rect.contains(pos):
            user_key = f"{message.user.platform.value}:{message.user.id}"
            note_text = self.settings.user_notes.get(user_key, "")
            return ChatBadge(id="note", name="note", image_url="", title=note_text)

        return None

    def _get_reply_context_rect(self, option: QStyleOptionViewItem, message: ChatMessage) -> QRect:
        """Get the bounding rect of the reply context line, if present."""
        if not message.reply_parent_display_name:
            return QRect()
        layout = self._compute_prefix_layout(option, message)
        return layout.reply_rect

    def _get_mention_at_position(
        self, pos: QPoint, option: QStyleOptionViewItem, message: ChatMessage
    ) -> str | None:
        """Find which @mention (if any) is at the given position.

        Returns the bare username (without @) if hit, else None. A moderated
        message has no mentions, for the same reason it has no links.
        """
        if message.is_moderated:
            return None
        mention_ranges = self._get_mention_ranges(message.text)
        if not mention_ranges:
            return None

        layout = self._compute_prefix_layout(option, message)
        if not layout.has_content:
            return None

        text = message.text
        start_x = layout.rect_x
        current_x = layout.text_start_x
        current_y = layout.content_y
        right_edge = layout.rect_x + layout.available_width
        has_base_emote = False

        if message.emote_positions:
            last_end = 0
            for em_start, em_end, emote in message.emote_positions:
                if em_start > last_end:
                    segment = text[last_end:em_start]
                    prev_y = current_y
                    result = self._check_mention_words_at_pos(
                        segment,
                        current_x,
                        current_y,
                        start_x,
                        right_edge,
                        layout.line_height,
                        layout.fm,
                        pos,
                        mention_ranges,
                        last_end,
                    )
                    if result:
                        return result
                    current_x, current_y = self._advance_wrapping_text(
                        segment,
                        current_x,
                        current_y,
                        start_x,
                        right_edge,
                        layout.line_height,
                        layout.fm,
                    )
                    if current_y != prev_y:
                        has_base_emote = False
                # Skip emote
                image_ref = self._get_image_ref_for_scale(emote, layout.scale)
                pixmap = self._get_loaded_pixmap(image_ref)
                if pixmap and not pixmap.isNull():
                    emote_w = self._scaled_width(pixmap, layout.emote_height)
                else:
                    emote_text = text[em_start:em_end] if em_end <= len(text) else emote.name
                    emote_w = layout.fm.horizontalAdvance(emote_text)
                if emote.zero_width and has_base_emote:
                    last_end = em_end
                    continue
                if current_x + emote_w > right_edge and current_x > start_x:
                    current_x = start_x
                    current_y += layout.line_height
                    has_base_emote = False
                current_x += emote_w
                has_base_emote = True
                last_end = em_end

            if last_end < len(text):
                segment = text[last_end:]
                result = self._check_mention_words_at_pos(
                    segment,
                    current_x,
                    current_y,
                    start_x,
                    right_edge,
                    layout.line_height,
                    layout.fm,
                    pos,
                    mention_ranges,
                    last_end,
                )
                if result:
                    return result
        else:
            result = self._check_mention_words_at_pos(
                text,
                current_x,
                current_y,
                start_x,
                right_edge,
                layout.line_height,
                layout.fm,
                pos,
                mention_ranges,
                0,
            )
            if result:
                return result

        return None

    def _check_mention_words_at_pos(
        self,
        text: str,
        current_x: int,
        current_y: int,
        start_x: int,
        right_edge: int,
        line_height: int,
        fm: QFontMetrics,
        pos: QPoint,
        mention_ranges: list[tuple[int, int, str]],
        text_offset: int,
    ) -> str | None:
        """Check if pos hits any @mention word in the given text segment."""
        return self._range_value_at_pos(
            text,
            current_x,
            current_y,
            start_x,
            right_edge,
            line_height,
            fm,
            pos,
            mention_ranges,
            text_offset,
        )

    def _compute_wrapped_lines(
        self,
        text: str,
        content_width: int,
        fm: QFontMetrics,
        wrap_width: int | None = None,
    ) -> int:
        """Compute how many lines text needs with word wrapping."""
        if wrap_width is None:
            wrap_width = content_width
        _, lines, _ = self._advance_line_count(text, 0, 1, content_width, fm, wrap_width)
        return lines

    def _compute_wrapped_lines_with_emotes(
        self,
        text: str,
        emote_positions: list[tuple[int, int, ChatEmote]],
        content_width: int,
        fm: QFontMetrics,
        emote_height: int,
        scale: float,
        wrap_width: int | None = None,
    ) -> int:
        """Compute how many lines text+emotes need with word wrapping.

        content_width is the available width for the first line.
        wrap_width is the available width for subsequent lines (defaults to content_width).
        """
        if wrap_width is None:
            wrap_width = content_width
        lines = 1
        current_x = 0
        line_width = content_width  # First line
        last_end = 0
        has_base_emote = False

        for start, end, emote in emote_positions:
            # Text before emote
            if start > last_end:
                segment = text[last_end:start]
                prev_lines = lines
                current_x, lines, line_width = self._advance_line_count(
                    segment, current_x, lines, line_width, fm, wrap_width
                )
                if lines != prev_lines:
                    has_base_emote = False

            # Emote width
            image_ref = self._get_image_ref_for_scale(emote, scale)
            pixmap = self._get_loaded_pixmap(image_ref)
            if pixmap and not pixmap.isNull():
                emote_w = self._scaled_width(pixmap, emote_height)
            else:
                emote_text = text[start:end] if end <= len(text) else emote.name
                emote_w = fm.horizontalAdvance(emote_text)

            if emote.zero_width and has_base_emote:
                last_end = end
                continue

            if current_x + emote_w > line_width and (current_x > 0 or line_width < wrap_width):
                lines += 1
                current_x = 0
                line_width = wrap_width
                has_base_emote = False
            current_x += emote_w
            has_base_emote = True
            last_end = end

        # Remaining text
        if last_end < len(text):
            segment = text[last_end:]
            _, lines, _ = self._advance_line_count(
                segment, current_x, lines, line_width, fm, wrap_width
            )

        return lines

    def _advance_line_count(
        self,
        text: str,
        current_x: int,
        lines: int,
        line_width: int,
        fm: QFontMetrics,
        wrap_width: int | None = None,
    ) -> tuple[int, int, int]:
        """Advance line count through text with word wrapping (no drawing).

        current_x is measured from the start of the text area of the current
        line, which is line_width wide; later lines are wrap_width wide.
        Returns (current_x, lines, line_width).
        """
        if wrap_width is None:
            wrap_width = line_width
        # Restate the position in paint()'s terms (a full-width line whose
        # first part is taken by the prefix) so _layout_words can do the
        # wrapping, exactly as it does for painting.
        indent = max(0, wrap_width - line_width)
        _, end_x, end_line = self._layout_words(
            text, current_x + indent, lines, 0, wrap_width, 1, fm
        )
        if end_line != lines:
            return end_x, end_line, wrap_width
        return end_x - indent, lines, line_width
