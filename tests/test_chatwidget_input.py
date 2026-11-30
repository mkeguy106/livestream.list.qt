"""The chat input: autocorrect, completers, sending.

A fake spell checker stands in for hunspell/pyspellchecker so these tests do
not depend on which backend, or which dictionary, the machine has. Like the
real one, it reports Python (code point) offsets.
"""

# ruff: noqa: F811
# (pytest fixtures are imported by name and then requested by that same name)

from __future__ import annotations

import re
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from test_chatwidget_support import (  # noqa: F401
    chat_env,
    make_livestream,
    make_message,
    make_widget,
    no_real_browser,
    qapp,
)

from livestream_list.chat.models import ChatEmote, ChatRoomState
from livestream_list.core.models import StreamPlatform
from livestream_list.gui.chat.chat_widget import ChatInput, sanitize_outgoing
from livestream_list.gui.chat.spell_completer import SpellCompleter

EMOJI = "\U0001f600"  # one code point, two UTF-16 units


class FakeDictionary:
    def __init__(self) -> None:
        self.user_words: list[str] = []

    def add_username(self, name: str) -> None:
        pass

    def add_user_word(self, word: str) -> None:
        self.user_words.append(word)

    def set_emote_names(self, names: set[str]) -> None:
        pass


class FakeChecker:
    FIXES = {"teh": "the", "dont": "don't", "helo": "hello"}

    def __init__(self) -> None:
        self.dictionary = FakeDictionary()

    def check_text(self, text: str) -> list[tuple[int, int, str]]:
        return [
            (m.start(), m.end(), m.group())
            for m in re.finditer(r"[A-Za-z']+", text)
            if m.group().lower() in self.FIXES
        ]

    def get_confident_correction(self, word: str) -> str | None:
        return self.FIXES.get(word.lower())

    def get_suggestions(self, word: str, max_count: int = 5) -> list[str]:
        fix = self.FIXES.get(word.lower())
        return [fix] if fix else []


def _input_with_checker(autocorrect: bool = True) -> ChatInput:
    inp = ChatInput()
    inp.set_spell_checker(FakeChecker())  # type: ignore[arg-type]
    inp.set_autocorrect_enabled(autocorrect)
    return inp


def _check_now(inp: ChatInput) -> None:
    inp._check_timer.stop()
    inp._run_check()


def _widget_with_spellcheck() -> Any:
    widget = make_widget()
    checker = FakeChecker()
    completer = SpellCompleter(widget._input, checker, parent=widget)  # type: ignore[arg-type]
    widget._spell_checker = checker
    widget._spell_completer = completer
    widget._input.add_completer(completer)
    widget._input.set_spell_checker(checker, completer)
    widget._input.set_autocorrect_enabled(True)
    return widget


def _kappa() -> dict[str, ChatEmote]:
    return {
        "Kappa": ChatEmote(id="k", name="Kappa", url_template="", provider="twitch"),
        "Madge": ChatEmote(id="m", name="Madge", url_template="", provider="7tv"),
    }


# --- autocorrect and UTF-16 offsets --------------------------------------------


def test_autocorrect_without_emoji(qapp: Any) -> None:
    inp = _input_with_checker()
    inp.setText("teh cat")
    _check_now(inp)
    assert inp.text() == "the cat"


@pytest.mark.parametrize("count", [1, 2, 3])
def test_autocorrect_replaces_the_right_letters_after_emoji(qapp: Any, count: int) -> None:
    # "😀 teh cat" used to become "😀tenh cat": the checker's code point
    # offsets were handed to setSelection, which counts UTF-16 units.
    inp = _input_with_checker()
    inp.setText(EMOJI * count + " teh cat sat")
    _check_now(inp)
    assert inp.text() == EMOJI * count + " the cat sat"


def test_autocorrect_keeps_the_caret_where_the_user_left_it(qapp: Any) -> None:
    inp = _input_with_checker()
    text = EMOJI + " dont be late"
    inp.setText(text)
    assert inp.cursorPosition() == len(text) + 1  # Qt counts the emoji twice
    _check_now(inp)
    assert inp.text() == EMOJI + " don't be late"
    assert inp.cursorPosition() == len(inp.text()) + 1  # still at the end


def test_autocorrect_leaves_the_word_under_the_caret_alone_after_emoji(qapp: Any) -> None:
    inp = _input_with_checker()
    inp.setText(EMOJI + EMOJI + " teh cat")
    # Caret right after "teh" in Qt units: 2 emoji (4 units) + space + 3 letters.
    inp.setCursorPosition(8)
    _check_now(inp)
    assert inp.text() == EMOJI + EMOJI + " teh cat"


def test_autocorrect_can_be_undone(qapp: Any) -> None:
    inp = _input_with_checker()
    inp.setText(EMOJI + " teh cat")
    _check_now(inp)
    assert inp.isUndoAvailable()
    inp.undo()
    assert inp.text() == EMOJI + " teh cat"


def test_misspelling_ranges_stay_in_code_points_for_painting(qapp: Any) -> None:
    inp = _input_with_checker(autocorrect=False)
    text = EMOJI + " teh cat"
    inp.setText(text)
    _check_now(inp)
    ((start, end),) = inp._misspelled_ranges
    assert text[start:end] == "teh"
    inp.resize(300, 30)
    inp.grab()  # paints the underline; must not raise


def test_autocorrect_announces_the_change_once(qapp: Any) -> None:
    # Signals were blocked during the edit and never re-emitted, so the
    # character counter and the completers kept describing the old text.
    inp = _input_with_checker()
    inp.setText("dont be late")
    seen: list[str] = []
    inp.textChanged.connect(seen.append)
    _check_now(inp)
    assert seen == ["don't be late"]


def test_counter_and_completer_follow_autocorrect(chat_env: Any) -> None:
    widget = _widget_with_spellcheck()
    widget.show()
    widget._emote_completer.set_emotes(_kappa())
    inp = widget._input
    QTest.keyClicks(inp, "dont be :Kap")
    _check_now(inp)
    assert inp.text() == "don't be :Kap"
    assert widget._char_counter.text() == str(500 - len(inp.text()))
    QTest.keyClick(inp, Qt.Key.Key_Tab)
    assert inp.text() == "don't be Kappa "


# --- completers -----------------------------------------------------------------


def test_emote_completion_after_emoji(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    widget._emote_completer.set_emotes(_kappa())
    inp = widget._input
    inp.insert(EMOJI + " ")
    QTest.keyClicks(inp, ":Kap")
    QTest.keyClick(inp, Qt.Key.Key_Tab)
    assert inp.text() == EMOJI + " Kappa "
    assert inp.cursorPosition() == len(inp.text()) + 1


def test_emote_completion_can_be_undone(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    widget._emote_completer.set_emotes(_kappa())
    inp = widget._input
    QTest.keyClicks(inp, "hi :Kap")
    QTest.keyClick(inp, Qt.Key.Key_Tab)
    assert inp.text() == "hi Kappa "
    inp.undo()
    assert inp.text() == "hi :Kap"


def test_mention_completion_after_emoji(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    widget.add_messages([make_message("hello", name="Alice")])
    inp = widget._input
    inp.insert(EMOJI + " ")
    QTest.keyClicks(inp, "@al")
    QTest.keyClick(inp, Qt.Key.Key_Tab)
    assert inp.text() == EMOJI + " @Alice "
    assert inp.isUndoAvailable()


def test_spell_suggestion_replaces_the_right_word_after_emoji(chat_env: Any) -> None:
    widget = _widget_with_spellcheck()
    widget.show()
    widget._input.set_autocorrect_enabled(False)
    inp = widget._input
    text = EMOJI + " helo there"
    inp.setText(text)
    _check_now(inp)
    ((start, end),) = inp._misspelled_ranges
    completer = widget._spell_completer
    completer.show_suggestions_at_word(start, end)
    completer._on_item_activated(completer._list.item(0))
    assert inp.text() == EMOJI + " hello there"
    assert inp.isUndoAvailable()


def test_spell_popup_closes_when_the_text_changes_under_it(chat_env: Any) -> None:
    widget = _widget_with_spellcheck()
    widget.show()
    widget._input.set_autocorrect_enabled(False)
    inp = widget._input
    inp.setText("helo there")
    _check_now(inp)
    ((start, end),) = inp._misspelled_ranges
    completer = widget._spell_completer
    completer.show_suggestions_at_word(start, end)
    assert completer.isVisible()
    inp.setCursorPosition(0)
    inp.insert("oh ")  # the stored word range no longer points at "helo"
    assert not completer.isVisible()


def test_emote_picker_inserts_at_the_caret_after_emoji(chat_env: Any) -> None:
    widget = make_widget()
    inp = widget._input
    inp.setText(EMOJI + "hi there")
    inp.setCursorPosition(4)  # after "hi" in Qt units
    widget._insert_emote("Kappa")
    assert inp.text() == EMOJI + "hi Kappa  there"
    assert inp.isUndoAvailable()


def test_clicking_a_title_command_can_be_undone(chat_env: Any) -> None:
    widget = make_widget(livestream=make_livestream(title="Join us !discord"))
    inp = widget._input
    inp.setText("half a thought")
    widget._on_title_link_clicked("cmd:!discord")
    assert inp.text() == "!discord"
    inp.undo()
    assert inp.text() == "half a thought"


# --- keys: popups before history -------------------------------------------------


def test_arrow_keys_move_the_popup_selection_not_the_history(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    widget.add_messages([make_message("x", name="Alice"), make_message("y", name="Alan")])
    inp = widget._input
    inp.add_to_history("previous message")
    QTest.keyClicks(inp, "hey @al")
    popup = widget._mention_completer
    assert popup.isVisible() and popup._list.currentRow() == 0

    QTest.keyClick(inp, Qt.Key.Key_Down)
    assert popup._list.currentRow() == 1
    QTest.keyClick(inp, Qt.Key.Key_Up)

    assert inp.text() == "hey @al"
    assert popup.isVisible() and popup._list.currentRow() == 0


def test_history_still_works_without_a_popup(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    inp = widget._input
    inp.add_to_history("previous message")
    QTest.keyClicks(inp, "draft")
    QTest.keyClick(inp, Qt.Key.Key_Up)
    assert inp.text() == "previous message"
    QTest.keyClick(inp, Qt.Key.Key_Down)
    assert inp.text() == "draft"


def test_history_moves_past_a_line_that_ends_in_a_mention(chat_env: Any) -> None:
    # Recalling "lol @Bob" opened the mention popup, which then took the next
    # Up and Down: the history was stuck on that line until Escape.
    widget = make_widget()
    widget.show()
    widget.add_messages([make_message("x", name="Bob")])
    inp = widget._input
    for line in ["first message", "lol @Bob", "third"]:
        inp.add_to_history(line)

    seen = []
    for key in [Qt.Key.Key_Up, Qt.Key.Key_Up, Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Down]:
        QTest.keyClick(inp, key)
        seen.append(inp.text())

    assert seen == ["third", "lol @Bob", "first message", "lol @Bob", "third"]
    assert not widget._mention_completer.isVisible()


def test_escape_closes_the_popup_before_cancelling_a_reply(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    target = make_message("hello", name="Alice")
    widget.add_messages([target])
    widget._start_reply(target)
    inp = widget._input
    QTest.keyClicks(inp, "@al")
    assert widget._mention_completer.isVisible()

    QTest.keyClick(inp, Qt.Key.Key_Escape)
    assert not widget._mention_completer.isVisible()
    assert widget._reply_to_msg is target

    QTest.keyClick(inp, Qt.Key.Key_Escape)
    assert widget._reply_to_msg is None


def test_enter_sends_an_emoticon_instead_of_completing_an_emote(chat_env: Any) -> None:
    # "lol :D" + Enter used to become "lol Madge " and send nothing.
    widget = make_widget()
    widget.show()
    widget._emote_completer.set_emotes(_kappa())
    sent: list[str] = []
    widget.message_sent.connect(lambda key, text, reply: sent.append(text))
    QTest.keyClicks(widget._input, "lol :D")
    QTest.keyClick(widget._input, Qt.Key.Key_Return)
    assert sent == ["lol :D"]


def test_enter_completes_a_longer_emote_prefix(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    widget._emote_completer.set_emotes(_kappa())
    sent: list[str] = []
    widget.message_sent.connect(lambda key, text, reply: sent.append(text))
    QTest.keyClicks(widget._input, "lol :Kap")
    QTest.keyClick(widget._input, Qt.Key.Key_Return)
    assert widget._input.text() == "lol Kappa "
    assert sent == []


def test_enter_completes_a_one_letter_match_the_user_picked(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    widget._emote_completer.set_emotes(_kappa())
    QTest.keyClicks(widget._input, ":a")  # matches Kappa and Madge
    QTest.keyClick(widget._input, Qt.Key.Key_Down)
    QTest.keyClick(widget._input, Qt.Key.Key_Return)
    assert widget._input.text() in ("Kappa ", "Madge ")


def test_numpad_enter_completes_like_return(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    widget.add_messages([make_message("x", name="Alice")])
    QTest.keyClicks(widget._input, "@ali")
    QTest.keyClick(widget._input, Qt.Key.Key_Enter)
    assert widget._input.text() == "@Alice "


# --- sending ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("line1\nPRIVMSG #other :spam\r\nline3", "line1 PRIVMSG #other :spam line3"),
        ("a\r\n\r\nb", "a b"),
        ("a\N{LINE SEPARATOR}b\N{PARAGRAPH SEPARATOR}c", "a b c"),
        ("tab\tstays", "tab\tstays"),
        ("  padded \n", "padded"),
        ("nul\x00byte", "nulbyte"),
        ("\n\r\n", ""),
    ],
)
def test_outgoing_text_has_no_line_breaks(raw: str, clean: str) -> None:
    assert sanitize_outgoing(raw) == clean


def test_pasted_line_breaks_do_not_reach_the_connection(chat_env: Any) -> None:
    widget = make_widget()
    sent: list[str] = []
    widget.message_sent.connect(lambda key, text, reply: sent.append(text))
    widget._input.setText("line1\nPRIVMSG #other :spam\r\nline3")
    widget._on_send()
    assert sent == ["line1 PRIVMSG #other :spam line3"]
    assert widget._input._message_history[0] == "line1 PRIVMSG #other :spam line3"


def test_sending_while_disconnected_keeps_the_text(chat_env: Any) -> None:
    widget = make_widget()
    widget.show()
    widget.set_connected()
    sent: list[str] = []
    widget.message_sent.connect(lambda key, text, reply: sent.append(text))

    widget.set_disconnected()
    widget._input.setText("do not lose me")
    widget._on_send()

    assert sent == []
    assert widget._input.text() == "do not lose me"
    assert widget._auth_banner.isVisible()
    assert "not sent" in widget._auth_banner.text().lower()

    widget.set_connected()
    assert not widget._auth_banner.isVisible()
    widget._on_send()
    assert sent == ["do not lose me"]
    assert widget._input.text() == ""


@pytest.mark.parametrize("state", ["reconnecting", "failed"])
def test_other_offline_states_also_hold_the_message(chat_env: Any, state: str) -> None:
    widget = make_widget()
    widget.set_connected()
    sent: list[str] = []
    widget.message_sent.connect(lambda key, text, reply: sent.append(text))
    if state == "reconnecting":
        widget.set_reconnecting(5.0)
    else:
        widget.set_reconnect_failed()
    widget._input.setText("hold this")
    widget._on_send()
    assert sent == []
    assert widget._input.text() == "hold this"


def test_a_fresh_widget_can_send(chat_env: Any) -> None:
    # A widget is not told "connected" when it is built for a channel that is
    # already connected, so only an explicit disconnect may block sending.
    widget = make_widget()
    sent: list[str] = []
    widget.message_sent.connect(lambda key, text, reply: sent.append(text))
    widget._input.setText("hello")
    widget._on_send()
    assert sent == ["hello"]


# --- slow mode ---------------------------------------------------------------------


def test_learning_about_slow_mode_does_not_lock_the_input(chat_env: Any) -> None:
    # The ROOMSTATE at join used to disable the input for the whole interval.
    widget = make_widget()
    widget.update_room_state(ChatRoomState(slow=120))
    assert widget._input.isEnabled()
    assert not widget._slow_mode_timer.isActive()


def test_slow_mode_turned_on_mid_session_does_not_lock_the_input(chat_env: Any) -> None:
    widget = make_widget()
    widget.update_room_state(ChatRoomState(slow=0))
    widget.update_room_state(ChatRoomState(slow=30))
    assert widget._input.isEnabled()


def test_sending_in_slow_mode_starts_the_countdown(chat_env: Any) -> None:
    widget = make_widget()
    widget.update_room_state(ChatRoomState(slow=30))
    widget._input.setText("hello")
    widget._on_send()
    assert not widget._input.isEnabled()
    assert widget._slow_mode_timer.isActive()
    assert widget._slow_mode_remaining == 30


def test_slow_mode_reported_right_after_a_send_starts_the_countdown(chat_env: Any) -> None:
    # YouTube only reveals the interval in the response to the first message.
    widget = make_widget(livestream=make_livestream(StreamPlatform.YOUTUBE))
    widget._input.setText("hello")
    widget._on_send()
    assert widget._input.isEnabled()
    widget.update_room_state(ChatRoomState(slow=20))
    assert not widget._input.isEnabled()
    assert 18 <= widget._slow_mode_remaining <= 20


@pytest.mark.parametrize("badge", ["moderator", "vip", "broadcaster"])
def test_exempt_users_are_not_locked_by_slow_mode(chat_env: Any, badge: str) -> None:
    widget = make_widget()
    widget.update_room_state(ChatRoomState(slow=30))
    # The local echo of our own message carries our badges, as ChatManager sends it.
    widget.message_sent.connect(
        lambda key, text, reply: widget.add_messages(
            [make_message(text, msg_id="echo", user_id="self", name="Me", badges=[badge])]
        )
    )
    widget._input.setText("hello")
    widget._on_send()
    assert widget._input.isEnabled()
    assert not widget._slow_mode_timer.isActive()


def test_exemption_learned_from_a_late_echo_lifts_the_lock(chat_env: Any) -> None:
    """The echo arrives after the send is confirmed, not during message_sent."""
    widget = make_widget()
    widget.update_room_state(ChatRoomState(slow=30))
    widget._input.setText("hello")
    widget._on_send()
    assert not widget._input.isEnabled()

    widget.add_messages(
        [make_message("hello", msg_id="echo", user_id="self", name="Me", badges=["moderator"])]
    )
    assert widget._input.isEnabled()
    assert not widget._slow_mode_timer.isActive()


def test_subscribers_are_still_locked_by_slow_mode(chat_env: Any) -> None:
    widget = make_widget()
    widget.update_room_state(ChatRoomState(slow=30))
    widget.message_sent.connect(
        lambda key, text, reply: widget.add_messages(
            [make_message(text, msg_id="echo", user_id="self", name="Me", badges=["subscriber"])]
        )
    )
    widget._input.setText("hello")
    widget._on_send()
    assert not widget._input.isEnabled()
