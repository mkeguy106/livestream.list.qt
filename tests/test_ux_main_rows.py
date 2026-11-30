"""Stream rows: what the single-letter buttons say, and selection mode's checkbox."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime, timezone

import pytest
from PySide6.QtCore import QCoreApplication, QRect
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem

from livestream_list.core.models import Channel, Livestream, StreamPlatform
from livestream_list.core.settings import Settings
from livestream_list.gui.stream_list.stream_delegate import StreamRowDelegate
from livestream_list.gui.stream_list.stream_model import StreamListModel
from livestream_list.gui.theme import ThemeManager, get_theme


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        app.shutdown()
        app = None
    return app or QApplication([])


@pytest.fixture(autouse=True)
def default_theme(qapp):
    ThemeManager._settings = None
    ThemeManager._custom_theme_colors = None
    ThemeManager.invalidate_cache()
    yield


def stream(
    name: str = "Somebody",
    platform: StreamPlatform = StreamPlatform.TWITCH,
    live: bool = True,
    title: str = "A stream title",
    **channel_fields,
) -> Livestream:
    channel = Channel(
        channel_id=name.lower(), platform=platform, display_name=name, **channel_fields
    )
    ls = Livestream(channel=channel)
    if live:
        ls.live = True
        ls.title = title
        ls.game = "Some Game"
        ls.viewers = 12
        ls.start_time = datetime.now(timezone.utc)
    return ls


def delegate_for(settings: Settings | None = None) -> StreamRowDelegate:
    return StreamRowDelegate(settings or Settings())


# --- tooltips ---------------------------------------------------------------------


def test_favorite_tooltip_says_which_way_the_click_goes(qapp):
    delegate = delegate_for()

    assert delegate.button_tooltip("favorite", stream(), False) == "Add to favorites"
    assert (
        delegate.button_tooltip("favorite", stream(favorite=True), False) == "Remove from favorites"
    )


def test_play_tooltip_follows_the_button(qapp):
    settings = Settings()
    settings.streamlink.player = "/usr/bin/mpv"
    delegate = delegate_for(settings)

    assert delegate.button_tooltip("play", stream(), False) == "Play in mpv"
    # While playing the button is a stop square; it used to still say "Play"
    assert delegate.button_tooltip("play", stream(), True) == "Stop playback"
    assert "offline" in delegate.button_tooltip("play", stream(live=False), False)


def test_play_tooltip_copes_with_no_player_set(qapp):
    settings = Settings()
    settings.streamlink.player = ""

    assert delegate_for(settings).button_tooltip("play", stream(), False) == (
        "Play in the video player"
    )


def test_auto_play_tooltip_explains_the_feature_and_its_state(qapp):
    settings = Settings()
    delegate = delegate_for(settings)

    off = delegate.button_tooltip("auto_launch", stream(), False)
    on = delegate.button_tooltip("auto_launch", stream(auto_launch=True), False)
    settings.streamlink.auto_play_enabled = False
    paused = delegate.button_tooltip("auto_launch", stream(auto_launch=True), False)

    for text in (off, on, paused):
        assert text.startswith("Auto-play: start the player automatically")
    assert off.endswith("(off)")
    assert on.endswith("(on)")
    assert "paused for all channels" in paused


def test_browser_and_chat_tooltips_say_what_opens(qapp):
    delegate = delegate_for()

    assert delegate.button_tooltip("browser", stream(), False) == "Open channel page in browser"
    assert delegate.button_tooltip("chat", stream(), False) == "Open chat"


@pytest.mark.parametrize(
    ("platform", "label"),
    [
        (StreamPlatform.TWITCH, "Twitch"),
        (StreamPlatform.YOUTUBE, "YouTube"),
        (StreamPlatform.KICK, "Kick"),
        (StreamPlatform.CHATURBATE, "Chaturbate"),
    ],
)
def test_platform_letter_tooltip_names_the_platform(qapp, platform, label):
    assert StreamRowDelegate.hint_tooltip("platform", stream(platform=platform)) == label


def test_live_dot_tooltip(qapp):
    assert StreamRowDelegate.hint_tooltip("live", stream()) == "Live"
    assert StreamRowDelegate.hint_tooltip("live", stream(live=False)) == "Offline"


# --- painting ---------------------------------------------------------------------

WIDTH = 460  # the main window's minimum width


def paint_row(
    delegate: StreamRowDelegate,
    model: StreamListModel,
    row: int = 0,
    highlighted: bool = False,
) -> QImage:
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, WIDTH, 0)
    height = delegate.sizeHint(option, model.index(row)).height()
    option.rect = QRect(0, 0, WIDTH, height)
    if highlighted:
        option.state |= QStyle.StateFlag.State_Selected
    image = QImage(WIDTH, height, QImage.Format.Format_ARGB32)
    image.fill(QColor("#000000"))
    painter = QPainter(image)
    delegate.paint(painter, option, model.index(row))
    painter.end()
    return image


def selection_model(streams: list[Livestream]) -> StreamListModel:
    model = StreamListModel()
    model.set_streams(streams)
    model.set_selection_mode(True)
    return model


def count(image: QImage, rect: QRect, color: str) -> int:
    wanted = QColor(color).rgb()
    return sum(
        1
        for y in range(rect.top(), rect.bottom() + 1)
        for x in range(rect.left(), rect.right() + 1)
        if image.pixel(x, y) == wanted
    )


def test_title_line_is_not_drawn_under_the_selection_checkbox(qapp):
    # The checkbox is centred on the whole two-line row. The title line used
    # to start at the row's left edge, straight through the box.
    delegate = delegate_for()
    with_title = selection_model([stream(title="W" * 60)])
    without_title = selection_model([stream(title="")])
    # Same row height for both, so the pictures can be compared
    without_title._streams[0].game = "."

    long_title = paint_row(delegate, with_title)
    checkbox = delegate._button_rects[0]["checkbox"]
    bare = paint_row(delegate, without_title)

    assert long_title.height() == bare.height()
    column = QRect(0, 0, checkbox.right() + 1, long_title.height())
    differing = sum(
        1
        for y in range(column.top(), column.bottom() + 1)
        for x in range(column.left(), column.right() + 1)
        if long_title.pixel(x, y) != bare.pixel(x, y)
    )
    assert differing == 0


def test_title_still_starts_at_the_left_edge_outside_selection_mode(qapp):
    delegate = delegate_for()
    model = StreamListModel()
    model.set_streams([stream(title="W" * 60)])
    bare_model = StreamListModel()
    bare_stream = stream(title="")
    bare_stream.game = "."
    bare_model.set_streams([bare_stream])

    long_title = paint_row(delegate, model)
    bare = paint_row(delegate, bare_model)

    left_strip = [
        (x, y)
        for y in range(long_title.height() // 2, long_title.height())
        for x in range(12, 40)
        if long_title.pixel(x, y) != bare.pixel(x, y)
    ]
    assert left_strip, "the title should use the full width when there is no checkbox"


def test_selected_row_shows_an_accent_box_not_a_red_cross(qapp):
    theme = get_theme()
    delegate = delegate_for()
    model = selection_model([stream(), stream("Other")])
    model.toggle_selection(model.index(0))

    ticked = paint_row(delegate, model, 0)
    ticked_box = QRect(delegate._button_rects[0]["checkbox"])
    unticked = paint_row(delegate, model, 1)
    unticked_box = QRect(delegate._button_rects[1]["checkbox"])

    assert count(ticked, ticked_box, theme.status_error) == 0
    assert count(ticked, ticked_box, theme.accent) > 40
    assert count(unticked, unticked_box, theme.accent) == 0


def test_tick_stays_visible_on_the_highlighted_row(qapp):
    # The highlighted row's background is the selection color, which the
    # default themes make the same as the accent the box is filled with.
    theme = get_theme()
    assert theme.selection_bg == theme.accent
    delegate = delegate_for()
    model = selection_model([stream()])

    empty = paint_row(delegate, model, 0, highlighted=True)
    model.toggle_selection(model.index(0))
    ticked = paint_row(delegate, model, 0, highlighted=True)
    box = QRect(delegate._button_rects[0]["checkbox"])

    changed = sum(
        1
        for y in range(box.top(), box.bottom() + 1)
        for x in range(box.left(), box.right() + 1)
        if empty.pixel(x, y) != ticked.pixel(x, y)
    )
    assert changed > 20
    # The outline is drawn in the highlight's text color, so the box itself shows
    assert count(empty, box, theme.selection_text) > 0 or changed > 40


def test_platform_letter_and_live_dot_have_tooltip_areas_that_are_not_buttons(qapp):
    delegate = delegate_for()
    model = StreamListModel()
    model.set_streams([stream()])

    paint_row(delegate, model)

    assert set(delegate._hint_rects[0]) == {"live", "platform"}
    assert "platform" not in delegate._button_rects[0]
    delegate.clear_button_rects()
    assert delegate._hint_rects == {}
