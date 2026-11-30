"""Python counts code points, Qt counts UTF-16 units; the conversion must be exact."""

from __future__ import annotations

from livestream_list.core.text_offsets import from_utf16_offset, to_utf16_offset, utf16_len


def test_plain_text_offsets_are_unchanged() -> None:
    text = "teh cat sat"
    assert utf16_len(text) == len(text)
    for i in range(len(text) + 1):
        assert to_utf16_offset(text, i) == i
        assert from_utf16_offset(text, i) == i


def test_each_emoji_before_the_offset_adds_one_unit() -> None:
    text = "😀😀 teh cat"
    start = text.index("teh")
    assert start == 3
    assert to_utf16_offset(text, start) == 5
    assert utf16_len(text) == len(text) + 2


def test_round_trip_through_qt_offsets() -> None:
    text = "a😀b𝓌c é"
    for i in range(len(text) + 1):
        assert from_utf16_offset(text, to_utf16_offset(text, i)) == i


def test_offset_inside_a_surrogate_pair_rounds_down() -> None:
    text = "😀x"
    assert from_utf16_offset(text, 1) == 0
    assert from_utf16_offset(text, 2) == 1


def test_out_of_range_offsets_are_clamped() -> None:
    text = "😀x"
    assert to_utf16_offset(text, -5) == 0
    assert to_utf16_offset(text, 99) == 3
    assert from_utf16_offset(text, -5) == 0
    assert from_utf16_offset(text, 99) == 2
