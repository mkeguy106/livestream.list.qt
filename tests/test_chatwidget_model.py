"""The message model and the search that indexes it."""

# ruff: noqa: F811
# (pytest fixtures are imported by name and then requested by that same name)

from __future__ import annotations

from typing import Any

from test_chatwidget_support import (  # noqa: F401
    chat_env,
    make_message,
    make_settings,
    make_widget,
    no_real_browser,
    qapp,
)

from livestream_list.chat.models import ModerationEvent
from livestream_list.gui.chat.message_model import ChatMessageModel


def _texts(model: ChatMessageModel) -> list[str]:
    return [m.text for m in model.get_all_messages()]


def _batch(start: int, count: int) -> list[Any]:
    return [make_message(f"msg{i}", msg_id=f"id{i}") for i in range(start, start + count)]


# --- trimming ----------------------------------------------------------------


def test_batch_larger_than_the_buffer_keeps_the_newest(qapp: Any) -> None:
    # Scrollback 500 with 1000 history lines made opening a channel raise
    # "pop from an empty deque" halfway through a row removal.
    model = ChatMessageModel(max_messages=5)
    model.add_messages(_batch(0, 12))
    assert _texts(model) == ["msg7", "msg8", "msg9", "msg10", "msg11"]
    assert model.rowCount() == 5


def test_batch_larger_than_the_buffer_replaces_existing_rows(qapp: Any) -> None:
    model = ChatMessageModel(max_messages=5)
    model.add_messages(_batch(0, 3))
    model.add_messages(_batch(100, 9))
    assert _texts(model) == ["msg104", "msg105", "msg106", "msg107", "msg108"]


def test_batch_that_exactly_fills_the_buffer(qapp: Any) -> None:
    model = ChatMessageModel(max_messages=5)
    model.add_messages(_batch(0, 2))
    model.add_messages(_batch(10, 5))
    assert _texts(model) == ["msg10", "msg11", "msg12", "msg13", "msg14"]


def test_ordinary_overflow_still_trims_from_the_front(qapp: Any) -> None:
    model = ChatMessageModel(max_messages=5)
    model.add_messages(_batch(0, 4))
    model.add_messages(_batch(4, 3))
    assert _texts(model) == ["msg2", "msg3", "msg4", "msg5", "msg6"]


def test_paused_trim_lets_the_buffer_grow_then_flushes(qapp: Any) -> None:
    model = ChatMessageModel(max_messages=5)
    model._trim_paused = True
    model.add_messages(_batch(0, 12))
    assert model.rowCount() == 12
    model._trim_paused = False
    model.flush_trim()
    assert _texts(model) == ["msg7", "msg8", "msg9", "msg10", "msg11"]


# --- moderation ---------------------------------------------------------------


def test_full_chat_clear_marks_every_message(qapp: Any) -> None:
    # Twitch /clear arrives as ModerationEvent(type="clear"); it was ignored.
    model = ChatMessageModel(max_messages=50)
    model.add_messages(_batch(0, 4))
    changed: list[tuple[int, int]] = []
    model.dataChanged.connect(lambda top, bottom: changed.append((top.row(), bottom.row())))

    model.apply_moderation(ModerationEvent(type="clear"))

    assert all(m.is_moderated for m in model.get_all_messages())
    assert changed == [(0, 3)]


def test_clear_on_an_empty_chat_is_a_no_op(qapp: Any) -> None:
    model = ChatMessageModel(max_messages=50)
    model.apply_moderation(ModerationEvent(type="clear"))
    assert model.rowCount() == 0


def test_messages_after_a_clear_are_not_marked(qapp: Any) -> None:
    model = ChatMessageModel(max_messages=50)
    model.add_messages(_batch(0, 2))
    model.apply_moderation(ModerationEvent(type="clear"))
    model.add_messages(_batch(2, 1))
    assert [m.is_moderated for m in model.get_all_messages()] == [True, True, False]


# --- search --------------------------------------------------------------------


def _matched_texts(widget: Any) -> list[str]:
    return [widget._model.get_message(row).text for row in widget._search_matches]


def test_search_matches_follow_rows_when_the_buffer_trims(chat_env: Any) -> None:
    # Matches were stored as row numbers computed once; after a trim they
    # pointed at unrelated messages.
    widget = make_widget(make_settings(max_messages=100))
    messages = _batch(0, 100)
    messages[90] = make_message("the needle", msg_id="needle")
    widget.add_messages(messages)
    widget._search_input.setText("needle")
    assert _matched_texts(widget) == ["the needle"]

    widget.add_messages(_batch(1000, 30))
    # Jumping to a match scrolls up, which defers trimming; going back to the
    # bottom is when the 30 oldest rows are actually removed.
    widget._scroll_to_bottom()

    assert _matched_texts(widget) == ["the needle"]
    assert widget._search_matches == [60]
    assert widget._search_count_label.text() == "1/1"


def test_search_picks_up_new_matching_messages(chat_env: Any) -> None:
    widget = make_widget()
    widget.add_messages([make_message("first needle", msg_id="a"), make_message("hay", msg_id="b")])
    widget._search_input.setText("needle")
    assert widget._search_count_label.text() == "1/1"

    widget.add_messages(
        [make_message("more hay", msg_id="c"), make_message("second needle", msg_id="d")]
    )

    assert _matched_texts(widget) == ["first needle", "second needle"]
    assert widget._search_count_label.text() == "1/2"  # the current match did not move


def test_search_drops_matches_that_are_trimmed_away(chat_env: Any) -> None:
    widget = make_widget(make_settings(max_messages=10))
    widget.add_messages([make_message("old needle", msg_id="old")] + _batch(0, 8))
    widget.add_messages([make_message("new needle", msg_id="new")])
    widget._search_input.setText("needle")
    assert _matched_texts(widget) == ["old needle", "new needle"]

    widget.add_messages(_batch(100, 3))
    widget._scroll_to_bottom()  # flush the deferred trim

    assert _matched_texts(widget) == ["new needle"]
    assert widget._search_count_label.text() == "1/1"


def test_search_survives_a_model_reset(chat_env: Any) -> None:
    widget = make_widget(make_settings(max_messages=5))
    widget.add_messages([make_message("needle one", msg_id="n1")])
    widget._search_input.setText("needle")
    widget._scroll_to_bottom()  # trimming is live again

    replacement = _batch(0, 9)
    replacement[8] = make_message("needle two", msg_id="n2")
    widget.add_messages(replacement)  # larger than the buffer: the model resets

    assert _matched_texts(widget) == ["needle two"]


def test_closed_search_stops_tracking(chat_env: Any) -> None:
    widget = make_widget()
    widget.add_messages([make_message("needle", msg_id="a")])
    widget._search_input.setText("needle")
    widget._close_search()
    widget.add_messages([make_message("needle again", msg_id="b")])
    assert widget._search_matches == []
    assert widget._search_count_label.text() == ""
