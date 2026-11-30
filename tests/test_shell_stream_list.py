"""Tests for the stream list model and row delegate.

Driven offscreen: the model and delegate need a QApplication (fonts, signals)
but no window system.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime, timezone

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, QRect, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from livestream_list.core.models import Channel, Livestream, StreamPlatform
from livestream_list.core.settings import Settings
from livestream_list.gui.stream_list.stream_delegate import StreamRowDelegate, leading_items_to_drop
from livestream_list.gui.stream_list.stream_model import SelectionRole, StreamListModel


@pytest.fixture(scope="module")
def qapp():
    app = QCoreApplication.instance()
    if app is not None and not isinstance(app, QApplication):
        # A QGuiApplication left behind by another test cannot host widgets.
        app.shutdown()
        app = None
    return app or QApplication([])


def _twitch(name: str, live: bool = False) -> Livestream:
    ls = Livestream(channel=Channel(channel_id=name, platform=StreamPlatform.TWITCH))
    if live:
        _go_live(ls)
    return ls


def _go_live(ls: Livestream) -> None:
    ls.live = True
    ls.title = "A stream title"
    ls.game = "Some Game"
    ls.viewers = 12
    ls.start_time = datetime.now(timezone.utc)


def _youtube_live(channel_id: str = "UCabc", video_id: str = "VID123") -> Livestream:
    channel = Channel(channel_id=channel_id, platform=StreamPlatform.YOUTUBE)
    return Livestream(channel=channel, live=True, video_id=video_id, title="t")


def _model(qapp, streams: list[Livestream]) -> StreamListModel:
    model = StreamListModel()
    model.set_streams(streams)
    model.set_selection_mode(True)
    return model


# --- selection is a set of channels -----------------------------------------


def test_selecting_a_live_youtube_row_selects_its_channel(qapp):
    # A live YouTube row is keyed "youtube:<id>:<video_id>", but the trash
    # works on channels ("youtube:<id>"). Handing it the row key removed the
    # row from view and left the channel in channels.json.
    stream = _youtube_live()
    assert stream.stream_key == "youtube:UCabc:VID123"
    model = _model(qapp, [stream])

    model.toggle_selection(model.index(0))

    assert model.get_selected_keys() == ["youtube:UCabc"]
    assert model.index(0).data(SelectionRole) is True


def test_two_streams_of_one_channel_tick_together(qapp):
    model = _model(qapp, [_youtube_live(video_id="A"), _youtube_live(video_id="B")])

    model.toggle_selection(model.index(0))

    assert model.index(1).data(SelectionRole) is True
    assert model.get_selection_count() == 1


def test_selection_survives_rows_being_filtered_out(qapp):
    # Typing in the name filter resets the model with fewer rows. That used
    # to silently drop every ticked channel the filter hid.
    a, b, c = _twitch("a"), _twitch("b"), _twitch("c")
    model = _model(qapp, [a, b, c])
    model.toggle_selection(model.index(0))
    model.toggle_selection(model.index(1))

    model.set_streams([c])
    assert model.get_selection_count() == 2

    model.set_streams([a, b, c])
    assert model.index(0).data(SelectionRole) is True
    assert model.index(2).data(SelectionRole) is False


def test_prune_selection_forgets_channels_that_no_longer_exist(qapp):
    model = _model(qapp, [_twitch("a"), _twitch("b")])
    model.select_all()

    model.prune_selection({"twitch:b"})

    assert model.get_selected_keys() == ["twitch:b"]


def test_every_selection_change_is_announced(qapp):
    # The "N selected" label listens to this. Ticking a checkbox goes through
    # toggle_selection, which used to change the selection without telling
    # anyone, so the label stayed at "0 selected".
    model = _model(qapp, [_twitch("a"), _twitch("b"), _twitch("c")])
    seen: list[int] = []
    model.selection_changed.connect(lambda: seen.append(model.get_selection_count()))

    model.toggle_selection(model.index(0))
    model.select_range(1, 2)
    model.prune_selection({"twitch:a", "twitch:b"})
    model.deselect_all()
    model.select_all()
    model.set_selection_mode(False)

    assert seen == [1, 3, 2, 0, 3, 0]


def test_row_for_stream_key_follows_the_current_order(qapp):
    a, b = _twitch("a"), _twitch("b")
    model = _model(qapp, [a, b])
    assert model.row_for_stream_key("twitch:b") == 1

    model.set_streams([b, a])
    assert model.row_for_stream_key("twitch:b") == 0
    assert model.row_for_stream_key("twitch:gone") is None


# --- row height --------------------------------------------------------------


def _row_height(delegate: StreamRowDelegate, model: StreamListModel, row: int) -> int:
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 600, 0)
    return delegate.sizeHint(option, model.index(row)).height()


def test_row_grows_when_its_channel_goes_live(qapp):
    # The size cache was keyed on (stream, width, settings) only, so a row
    # first measured offline kept its one-line height after going live and
    # the title line was painted over by the next row.
    stream = _twitch("a")
    model = _model(qapp, [stream])
    delegate = StreamRowDelegate(Settings())

    offline = _row_height(delegate, model, 0)
    _go_live(stream)
    live = _row_height(delegate, model, 0)

    assert live > offline


def test_row_shrinks_again_when_its_channel_goes_offline(qapp):
    stream = _twitch("a", live=True)
    model = _model(qapp, [stream])
    delegate = StreamRowDelegate(Settings())

    live = _row_height(delegate, model, 0)
    stream.live = False
    offline = _row_height(delegate, model, 0)

    assert offline < live


def test_live_row_without_title_or_game_stays_one_line(qapp):
    bare = _twitch("a")
    bare.live = True
    titled = _twitch("b", live=True)
    model = _model(qapp, [bare, titled])
    delegate = StreamRowDelegate(Settings())

    assert _row_height(delegate, model, 0) < _row_height(delegate, model, 1)


# --- stop button --------------------------------------------------------------


def _release_at(rect: QRect) -> QMouseEvent:
    pos = QPointF(rect.center())
    return QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        pos,
        pos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )


def test_stop_button_names_the_stream_the_launcher_is_playing(qapp):
    # StreamlinkLauncher tracks what it plays by stream_key. The stop button
    # sent the channel key instead, which for a live YouTube stream matched
    # nothing: the player kept running under a "Playback stopped" status.
    stream = _youtube_live()
    model = StreamListModel()
    model.set_streams([stream])
    model.update_playing_keys({stream.stream_key})
    delegate = StreamRowDelegate(Settings())
    play_rect = QRect(100, 0, 20, 20)
    delegate._button_rects[0] = {"play": play_rect}
    stopped: list[str] = []
    delegate.stop_clicked.connect(stopped.append)

    handled = delegate.editorEvent(
        _release_at(play_rect), model, QStyleOptionViewItem(), model.index(0)
    )

    assert handled is True
    assert stopped == ["youtube:UCabc:VID123"]


# --- fitting the optional row text ------------------------------------------


def test_everything_is_drawn_when_there_is_room():
    assert leading_items_to_drop([50, 60], spacing=10, available=200) == 0


def test_leading_items_are_dropped_until_the_rest_fits():
    # [duration, "Playing"]: the duration goes first, "Playing" stays.
    assert leading_items_to_drop([50, 60], spacing=10, available=100) == 1


def test_nothing_is_drawn_when_not_even_the_last_item_fits():
    assert leading_items_to_drop([50, 60], spacing=10, available=40) == 2


def test_no_items_is_fine():
    assert leading_items_to_drop([], spacing=10, available=0) == 0
