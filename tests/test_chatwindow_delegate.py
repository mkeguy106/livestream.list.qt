"""Layout rules of the chat message delegate.

Painting, the row height and click hit-testing each walk the message text.
These tests pin the places where they disagreed: deleted messages that stayed
clickable, row heights that ignored a settings change, system notices and
over-long words that were clipped.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication, QListView, QStyleOptionViewItem  # noqa: E402

from livestream_list.chat.models import ChatEmote, ChatMessage, ChatUser  # noqa: E402
from livestream_list.core.models import StreamPlatform  # noqa: E402
from livestream_list.core.settings import BuiltinChatSettings  # noqa: E402
from livestream_list.gui.chat.message_delegate import (  # noqa: E402
    PADDING_H,
    ChatMessageDelegate,
)

URL = "https://evil.example/login"
ROW_WIDTH = 364
BACKGROUND = QColor("#102030")


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication([])
    if not isinstance(app, QApplication):
        pytest.skip("a non-widget Qt application already exists in this process")
    return app


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ".cache"))


class _Index:
    """Stands in for a QModelIndex: the delegate only asks for data and row."""

    def __init__(self, message: ChatMessage, row: int = 0) -> None:
        self._message = message
        self._row = row

    def data(self, _role: int) -> ChatMessage:
        return self._message

    def row(self) -> int:
        return self._row


class _Bench:
    """A delegate with its view and settings, plus the calls tests repeat."""

    def __init__(self) -> None:
        self.settings = BuiltinChatSettings()
        self.settings.show_alternating_rows = False
        self.view = QListView()
        self.view.resize(ROW_WIDTH + 16, 600)
        self.delegate = ChatMessageDelegate(self.settings, self.view)

    def option(self, width: int = ROW_WIDTH, height: int = 200) -> QStyleOptionViewItem:
        option = QStyleOptionViewItem()
        option.rect = QRect(0, 0, width, height)
        option.font = self.view.font()
        option.widget = self.view
        return option

    def height(self, message: ChatMessage, width: int = ROW_WIDTH) -> int:
        return self.delegate.sizeHint(self.option(width), _Index(message)).height()  # type: ignore[arg-type]

    def row_option(self, message: ChatMessage, width: int = ROW_WIDTH) -> QStyleOptionViewItem:
        return self.option(width, self.height(message, width))

    def hits(self, message: ChatMessage, probe: str, width: int = ROW_WIDTH) -> set[object]:
        """Everything the given hit-test returns over a grid covering the row."""
        option = self.row_option(message, width)
        test = getattr(self.delegate, probe)
        found: set[object] = set()
        for y in range(0, option.rect.height(), 3):
            for x in range(0, width, 3):
                value = test(QPoint(x, y), option, message)
                if value is not None:
                    found.add(value.name if isinstance(value, ChatEmote) else value)
        return found

    def paint(self, message: ChatMessage, width: int, canvas_width: int) -> QImage:
        """Paint the row at the top-left of a canvas larger than the row."""
        height = self.height(message, width)
        image = QImage(canvas_width, height + 200, QImage.Format.Format_RGB32)
        image.fill(BACKGROUND)
        painter = QPainter(image)
        try:
            self.delegate.paint(painter, self.option(width, height), _Index(message))  # type: ignore[arg-type]
        finally:
            painter.end()
        return image


def _is_blank(image: QImage, area: QRect) -> bool:
    blank = QImage(area.size(), image.format())
    blank.fill(BACKGROUND)
    return image.copy(area) == blank


@pytest.fixture
def bench(qapp: QApplication) -> _Bench:
    return _Bench()


def _msg(text: str, **fields: object) -> ChatMessage:
    user = ChatUser(
        id="u1", name="someuser", display_name="SomeUser", platform=StreamPlatform.TWITCH
    )
    fields.setdefault("id", f"m{abs(hash((text, tuple(sorted(fields)))))}")
    return ChatMessage(
        user=user,
        text=text,
        timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        platform=StreamPlatform.TWITCH,
        **fields,  # type: ignore[arg-type]
    )


# --- deleted messages ------------------------------------------------------


def test_a_live_message_has_a_clickable_link_and_mention(bench: _Bench):
    message = _msg(f"@friend free skins {URL} now")
    assert bench.hits(message, "_get_url_at_position") == {URL}
    assert bench.hits(message, "_get_mention_at_position") == {"friend"}


@pytest.mark.parametrize("mode", ["truncated", "strikethrough"])
def test_a_deleted_message_has_no_clickable_link_or_mention(bench: _Bench, mode: str):
    bench.settings.moderated_message_display = mode
    message = _msg(f"@friend free skins {URL} now", is_moderated=True)
    assert bench.hits(message, "_get_url_at_position") == set()
    assert bench.hits(message, "_get_mention_at_position") == set()


def test_a_replaced_deleted_message_has_no_emote_tooltips(bench: _Bench):
    text = "Kappa was here"
    emote = ChatEmote(id="25", name="Kappa", url_template="", provider="twitch")
    live = _msg(text, emote_positions=[(0, 5, emote)])
    deleted = _msg(text, emote_positions=[(0, 5, emote)], is_moderated=True)

    assert bench.hits(live, "_get_emote_at_position") == {"Kappa"}
    bench.settings.moderated_message_display = "truncated"
    assert bench.hits(deleted, "_get_emote_at_position") == set()
    # Strikethrough still paints the emote, so its tooltip stays.
    bench.settings.moderated_message_display = "strikethrough"
    assert bench.hits(deleted, "_get_emote_at_position") == {"Kappa"}


def test_a_replaced_deleted_message_is_one_line_tall(bench: _Bench):
    bench.settings.moderated_message_display = "truncated"
    one_line = bench.height(_msg("x"))
    assert bench.height(_msg("word " * 60, is_moderated=True)) == one_line


def test_row_shrinks_when_its_message_is_deleted(bench: _Bench):
    bench.settings.moderated_message_display = "truncated"
    message = _msg("word " * 60)
    tall = bench.height(message)

    message.is_moderated = True  # what the model does, followed by dataChanged

    assert bench.height(message) < tall
    assert bench.height(message) == bench.height(_msg("x"))


# --- settings changes ------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("show_timestamps", True),
        ("font_size", 20),
        ("line_spacing", 12),
        ("moderated_message_display", "hidden"),
    ],
)
def test_row_height_follows_a_settings_change(bench: _Bench, setting: str, value: object):
    """The size cache must not serve a height computed under old settings."""
    bench.settings.show_timestamps = False
    message = _msg(
        "this is a moderately long chat message that wraps onto a couple of lines "
        "in a narrow chat window okay",
        is_moderated=setting == "moderated_message_display",
    )
    bench.height(message)  # prime the cache

    setattr(bench.settings, setting, value)
    stale_prone = bench.height(message)

    fresh = _Bench()
    fresh.settings.show_timestamps = False
    setattr(fresh.settings, setting, value)
    assert stale_prone == fresh.height(message)


# --- system notices --------------------------------------------------------

SYSTEM_TEXTS = [
    "SomeLongUserName123 subscribed with Prime. They've subscribed for 14 months, "
    "currently on a 3 month streak!",
    "AnotherViewerNameHere is gifting 5 Tier 1 Subs to StreamerChannelName's community! "
    "They've gifted a total of 250 in the channel!",
    "xX_SuperLongDisplayName_Xx gifted a Tier 1 sub to YetAnotherVeryLongRecipientName! "
    "They have given 12 Gift Subs in the channel!",
]


@pytest.mark.parametrize("text", SYSTEM_TEXTS)
def test_system_notice_gets_room_for_every_wrapped_line(bench: _Bench, text: str):
    message = _msg("", is_system=True, system_text=text)
    font_bundle = bench.delegate._get_font_bundle(bench.view.font())
    too_short = []
    for width in range(300, 560, 4):
        option = bench.row_option(message, width)
        layout = bench.delegate._compute_prefix_layout(option, message)
        needed = font_bundle.italic_fm.boundingRect(
            QRect(0, 0, layout.available_width, 10000), Qt.TextFlag.TextWordWrap, text
        ).height()
        drawn_into = layout.line_height * layout.system_text_lines
        if drawn_into < needed or option.rect.height() < needed:
            too_short.append((width, needed, drawn_into, option.rect.height()))
    assert too_short == []


# --- words wider than the row ----------------------------------------------


def test_words_that_fit_are_never_split(bench: _Bench):
    text = " ".join(["the quick brown fox jumps over the lazy dog"] * 4)
    fm = bench.delegate._get_font_bundle(bench.view.font()).main_fm
    chunks, _, _ = bench.delegate._layout_words(text, 90, 0, 8, 300, 20, fm)
    assert [chunk[0].strip() for chunk in chunks] == text.split()


def test_a_word_wider_than_the_row_is_broken_across_lines(bench: _Bench):
    word = "https://example.com/" + "a-very-long-path-segment/" * 12
    fm = bench.delegate._get_font_bundle(bench.view.font()).main_fm
    chunks, _, end_y = bench.delegate._layout_words(f"look {word} wow", 90, 0, 8, 300, 20, fm)

    assert all(x + width <= 300 for _, x, _, width, _, _ in chunks)
    assert "".join(chunk[0] for chunk in chunks).replace(" ", "") == f"look{word}wow"
    assert end_y > 40  # it really did take several lines


def test_breaking_keeps_combining_marks_with_their_letter(bench: _Bench):
    word = "é" * 200  # 200 x "e" + combining acute accent
    fm = bench.delegate._get_font_bundle(bench.view.font()).main_fm
    chunks, _, _ = bench.delegate._layout_words(word, 8, 0, 8, 300, 20, fm)

    assert len(chunks) > 1
    assert all(not chunk[0].startswith("́") for chunk in chunks)


@pytest.mark.parametrize("width", [220, 300, 364, 500])
@pytest.mark.parametrize("with_emote", [False, True])
def test_long_word_is_painted_inside_the_row_it_was_sized_for(
    bench: _Bench, width: int, with_emote: bool
):
    long_word = "W" * 120
    text = f"Kappa look {long_word} wow"
    emote = ChatEmote(id="25", name="Kappa", url_template="", provider="twitch")
    message = _msg(text, emote_positions=[(0, 5, emote)] if with_emote else [])

    row_height = bench.height(message, width)
    canvas = bench.paint(message, width, canvas_width=width + 2500)

    past_right_edge = QRect(width - PADDING_H + 3, 0, 2500, canvas.height())
    below_row = QRect(0, row_height, canvas.width(), canvas.height() - row_height)
    last_line = QRect(0, row_height // 2, width, row_height - row_height // 2)
    assert _is_blank(canvas, past_right_edge), "text ran past the right edge of the row"
    assert _is_blank(canvas, below_row), "text ran below the row"
    assert not _is_blank(canvas, last_line), "nothing was painted on the wrapped lines"


@pytest.mark.parametrize("width", [220, 300, 364, 500])
def test_every_piece_of_a_broken_link_is_clickable(bench: _Bench, width: int):
    url = "https://example.com/" + "x" * 150
    message = _msg(f"see {url} thanks")
    option = bench.row_option(message, width)
    layout = bench.delegate._compute_prefix_layout(option, message)
    chunks, _, _ = bench.delegate._layout_words(
        message.text,
        layout.text_start_x,
        layout.content_y,
        layout.rect_x,
        layout.rect_x + layout.available_width,
        layout.line_height,
        layout.fm,
    )
    url_chunks = [chunk for chunk in chunks if chunk[0].strip() in url and len(chunk[0]) > 6]
    assert len(url_chunks) > 1

    for _, x, y, chunk_width, _, _ in url_chunks:
        centre = QPoint(x + chunk_width // 2, y + layout.line_height // 2)
        assert bench.delegate._get_url_at_position(centre, option, message) == url
    # The row is exactly as tall as the lines the pieces occupy.
    last_line_bottom = max(y for _, _, y, _, _, _ in chunks) + layout.line_height
    assert last_line_bottom <= option.rect.height()


# --- link detection --------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see https://example.com/page.", ["https://example.com/page"]),
        ("see https://example.com/page, ok", ["https://example.com/page"]),
        ("(https://example.com/a)", ["https://example.com/a"]),
        (
            "wiki https://en.wikipedia.org/wiki/Foo_(bar)",
            ["https://en.wikipedia.org/wiki/Foo_(bar)"],
        ),
        (
            "wiki (https://en.wikipedia.org/wiki/Foo_(bar))",
            ["https://en.wikipedia.org/wiki/Foo_(bar)"],
        ),
        ("list https://example.com/a?b=1,2 end", ["https://example.com/a?b=1,2"]),
        ("really https://example.com/wow!?", ["https://example.com/wow"]),
        ("http://a.example https://b.example/x", ["http://a.example", "https://b.example/x"]),
        ("nothing here https://... ok", []),
    ],
)
def test_links_end_before_trailing_punctuation(text: str, expected: list[str]):
    ranges = ChatMessageDelegate._get_url_ranges(text)
    assert [url for _, _, url in ranges] == expected
    assert all(text[start:end] == url for start, end, url in ranges)
