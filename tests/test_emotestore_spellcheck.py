"""Spellcheck: suggestion order, the custom dictionary, and the tokenizer.

A fake backend stands in for hunspell/pyspellchecker wherever the behaviour
under test is the wrapper's own, so these run the same whichever backend (or
none) is installed. The one test that needs real pyspellchecker skips without
it.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

import livestream_list.chat.spellcheck.checker as checker_module
import livestream_list.chat.spellcheck.dictionary as dictionary_module
from livestream_list.chat.spellcheck.checker import (
    SpellChecker,
    _SpellBackend,
    choose_confident_correction,
)
from livestream_list.chat.spellcheck.dictionary import DICT_FILENAME, CustomDictionary

KNOWN_WORDS = {"i", "said", "hello", "to", "them", "the", "dogs", "bowls", "don't", "now", "x"}


class FakeBackend:
    """Records what the wrapper asks of the backend."""

    name = "pyspellchecker"

    def __init__(self) -> None:
        self.checked: list[str] = []
        self.added: list[str] = []
        self.batches: list[list[str]] = []

    def check(self, word: str) -> bool:
        self.checked.append(word)
        return word.lower() in KNOWN_WORDS

    def suggest(self, word: str) -> list[str]:
        return []

    def add(self, word: str) -> None:
        self.added.append(word)

    def add_batch(self, words: list[str]) -> None:
        self.batches.append(list(words))

    @property
    def adds_are_cheap(self) -> bool:
        return self.name == "hunspell"


class FakeHunspellBackend(FakeBackend):
    name = "hunspell"


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(dictionary_module, "get_data_dir", lambda: tmp_path)
    return tmp_path


def _checker(monkeypatch: pytest.MonkeyPatch, backend_cls: type[FakeBackend] = FakeBackend):
    monkeypatch.setattr(checker_module, "_SpellBackend", backend_cls)
    monkeypatch.setattr(checker_module, "_load_bundled_words", lambda: [])
    checker = SpellChecker()
    backend = checker._spell
    assert isinstance(backend, FakeBackend)
    return checker, backend


def _saved_words(data_dir: Path) -> list[str]:
    return (data_dir / DICT_FILENAME).read_text(encoding="utf-8").split()


# --- suggestion order on pyspellchecker ---------------------------------------
# pyspellchecker hands back an unordered set. Sorted by edit distance alone,
# ties kept set order, and autocorrect applied whichever came first: "teh"
# became "teth" or "tea" rather than "the".


class _FakeEngine:
    def __init__(self, candidates: set[str], frequencies: dict[str, int]) -> None:
        self._candidates = candidates
        self.word_frequency = Counter(frequencies)

    def candidates(self, word: str) -> set[str]:
        return set(self._candidates)


def _pyspell_backend(engine: object) -> _SpellBackend:
    backend = _SpellBackend.__new__(_SpellBackend)
    backend.name = "pyspellchecker"
    backend._engine = engine
    return backend


def test_equally_close_suggestions_are_ordered_by_how_common_they_are() -> None:
    frequencies = {"the": 23_000_000, "tea": 60_000, "ten": 150_000, "teth": 12, "eh": 9_000}
    backend = _pyspell_backend(_FakeEngine(set(frequencies), frequencies))

    assert backend.suggest("teh") == ["the", "ten", "tea", "eh", "teth"]
    assert choose_confident_correction("teh", backend.suggest("teh")) == "the"


def test_closer_suggestion_still_beats_a_more_common_one() -> None:
    frequencies = {"hello": 500, "the": 23_000_000}
    backend = _pyspell_backend(_FakeEngine(set(frequencies), frequencies))

    assert backend.suggest("helo") == ["hello", "the"]


def test_suggestion_order_does_not_depend_on_set_order() -> None:
    frequencies = {"aaa": 5, "aab": 5, "aac": 5}
    backend = _pyspell_backend(_FakeEngine(set(frequencies), frequencies))

    assert backend.suggest("aax") == ["aaa", "aab", "aac"]


@pytest.mark.parametrize(
    ("typo", "expected"),
    [("teh", "the"), ("thier", "their"), ("taht", "that"), ("adn", "and"), ("yuo", "you")],
)
def test_real_pyspellchecker_corrects_common_typos(typo: str, expected: str) -> None:
    spellchecker = pytest.importorskip("spellchecker")
    backend = _pyspell_backend(_real_engine(spellchecker))

    assert backend.suggest(typo)[0] == expected
    assert choose_confident_correction(typo, backend.suggest(typo)) == expected


_engine_cache: list[object] = []


def _real_engine(spellchecker: object) -> object:
    if not _engine_cache:
        # distance=1 as in the app: distance 2 freezes the UI for long words.
        _engine_cache.append(spellchecker.SpellChecker(distance=1))  # type: ignore[attr-defined]
    return _engine_cache[0]


# --- usernames ----------------------------------------------------------------
# Every first message from a chatter adds their name. On pyspellchecker each
# single-word add rescans the whole 160k-word dictionary: 22 ms on the GUI
# thread per new chatter.


def test_new_chatter_costs_no_backend_work_on_pyspellchecker(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checker, backend = _checker(monkeypatch)

    for index in range(50):
        checker.dictionary.add_username(f"Chatter{chr(ord('a') + index % 26)}{'x' * index}")
    checker.dictionary.add_username("Kaydop")

    assert backend.added == []
    assert backend.batches == []
    # ...and the name is still never flagged.
    assert checker.check_text("kaydop said hello") == []
    assert checker.get_confident_correction("kaydop") is None


def test_hunspell_still_learns_usernames(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Adding one word is cheap there, so nothing changes for the Flatpak build.
    checker, backend = _checker(monkeypatch, FakeHunspellBackend)

    checker.dictionary.add_username("Kaydop")
    checker.dictionary.add_username("kaydop")

    assert backend.added == ["kaydop"]


def test_emote_names_and_user_words_still_reach_the_backend(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checker, backend = _checker(monkeypatch)

    checker.dictionary.set_emote_names({"KEKW"})
    checker.dictionary.add_user_word("Frobnicate")

    assert backend.batches == [["kekw"], ["frobnicate"]]


def test_contains_checks_every_layer(data_dir: Path) -> None:
    dictionary = CustomDictionary()
    dictionary.add_user_word("Frobnicate")
    dictionary.set_emote_names({"KEKW"})
    dictionary.add_username("Kaydop")

    assert dictionary.contains("frobnicate")
    assert dictionary.contains("kekw")
    assert dictionary.contains("KAYDOP")
    assert not dictionary.contains("hello")
    assert dictionary.all_words == {"frobnicate", "kekw", "kaydop"}


# --- one dictionary file, many chat tabs ---------------------------------------
# Each tab builds its own SpellChecker, and so its own CustomDictionary. Saving
# a word from one tab used to write that tab's copy over the file.


def test_tabs_do_not_overwrite_each_others_words(data_dir: Path) -> None:
    tab_a = CustomDictionary()
    tab_b = CustomDictionary()

    tab_a.add_user_word("frobnicate")
    tab_b.add_user_word("quuxify")

    assert _saved_words(data_dir) == ["frobnicate", "quuxify"]


def test_word_added_in_one_tab_is_known_in_the_others(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tab_a, _ = _checker(monkeypatch)
    tab_b, _ = _checker(monkeypatch)
    assert tab_b.check_text("frobnicate now") == [(0, 10, "frobnicate")]

    tab_a.dictionary.add_user_word("frobnicate")

    assert tab_b.check_text("frobnicate now") == []
    # A tab opened afterwards knows it too.
    tab_c, _ = _checker(monkeypatch)
    assert tab_c.check_text("frobnicate now") == []


def test_words_saved_by_another_running_copy_are_kept(data_dir: Path) -> None:
    dictionary = CustomDictionary()
    dictionary.add_user_word("mine")
    # A second instance of the app (--allow-multiple) saves a word of its own.
    (data_dir / DICT_FILENAME).write_text("mine\ntheirs", encoding="utf-8")

    dictionary.add_user_word("another")

    assert _saved_words(data_dir) == ["another", "mine", "theirs"]
    assert dictionary.contains("theirs")


def test_emote_names_and_usernames_stay_per_tab(data_dir: Path) -> None:
    tab_a = CustomDictionary()
    tab_b = CustomDictionary()

    tab_a.set_emote_names({"KEKW"})
    tab_a.add_username("Kaydop")

    assert not tab_b.contains("kekw")
    assert not tab_b.contains("kaydop")


def test_failed_save_keeps_the_existing_file(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dictionary = CustomDictionary()
    dictionary.add_user_word("first")

    def refuse(_src: object, _dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(dictionary_module.os, "replace", refuse)
    dictionary.add_user_word("second")

    assert _saved_words(data_dir) == ["first"]
    assert [p.name for p in data_dir.iterdir()] == [DICT_FILENAME]


# --- trailing apostrophes -----------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["I said 'hello' to them", "the dogs' bowls", "don't' x", "hello''' to them"],
)
def test_closing_quote_is_not_part_of_the_word(
    text: str, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checker, backend = _checker(monkeypatch)

    assert checker.check_text(text) == []
    assert all(not word.endswith("'") for word in backend.checked)


def test_misspelled_word_before_a_quote_is_flagged_without_the_quote(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checker, _ = _checker(monkeypatch)

    assert checker.check_text("said 'helo' to them") == [(6, 10, "helo")]
    # A mention is skipped whether or not a quote follows it.
    assert checker.check_text("@helo' x") == []


def test_apostrophe_inside_a_word_is_kept(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checker, backend = _checker(monkeypatch)

    assert checker.check_text("don't") == []
    assert backend.checked == ["don't"]


def test_offsets_are_python_code_points(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The chat input converts to Qt's UTF-16 offsets at its own boundary.
    checker, _ = _checker(monkeypatch)

    assert checker.check_text("\U0001f600 helo") == [(2, 6, "helo")]
