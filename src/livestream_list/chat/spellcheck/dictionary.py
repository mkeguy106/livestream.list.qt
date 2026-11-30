"""Custom dictionary management for spellcheck."""

import logging
import os
from collections.abc import Callable
from pathlib import Path

from ...core.settings import get_data_dir

logger = logging.getLogger(__name__)

DICT_FILENAME = "spellcheck_dictionary.txt"

# Every chat tab builds its own CustomDictionary, but the user's words are one
# file. All instances for a file share one set, so a word added in one tab is
# known in the others and no tab saves a stale copy over the file.
_shared_user_words: dict[Path, set[str]] = {}


class CustomDictionary:
    """Three-layer custom dictionary: user words, emote names, usernames.

    User words are persisted to disk and shared by every instance. Emote names
    and usernames are dynamic, per instance, and rebuilt as new data comes in.
    """

    def __init__(self) -> None:
        self._user_words: set[str] = _shared_user_words.setdefault(self._dict_path(), set())
        self._emote_names: set[str] = set()
        self._usernames: set[str] = set()
        self._on_words_added: Callable[[set[str]], None] | None = None
        self._on_username_added: Callable[[str], None] | None = None
        self._load_user_words()

    def set_on_words_added(self, callback: Callable[[set[str]], None]) -> None:
        """Register a callback invoked when user words or emote names are added."""
        self._on_words_added = callback

    def set_on_username_added(self, callback: Callable[[str], None]) -> None:
        """Register a callback invoked for each new username.

        Kept apart from set_on_words_added because usernames arrive one at a
        time, one per new chatter, and a listener may not be able to afford
        that (see SpellChecker).
        """
        self._on_username_added = callback

    @property
    def all_words(self) -> set[str]:
        """Return the union of all custom words (lowercased)."""
        return self._user_words | self._emote_names | self._usernames

    def _dict_path(self) -> Path:
        return get_data_dir() / DICT_FILENAME

    def _load_user_words(self) -> None:
        """Merge the user words on disk into the shared set."""
        path = self._dict_path()
        if not path.exists():
            return
        try:
            text = path.read_text(encoding="utf-8")
            self._user_words.update(w.strip().lower() for w in text.splitlines() if w.strip())
        except Exception as e:
            logger.warning(f"Failed to load custom dictionary: {e}")

    def _save_user_words(self) -> None:
        """Persist user words to disk."""
        path = self._dict_path()
        tmp_path = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Temp file plus rename: a write cut short must not truncate the
            # words already saved.
            tmp_path.write_text("\n".join(sorted(self._user_words)), encoding="utf-8")
            os.replace(tmp_path, path)
        except Exception as e:
            logger.warning(f"Failed to save custom dictionary: {e}")
            try:
                tmp_path.unlink()
            except OSError:
                pass

    def add_user_word(self, word: str) -> None:
        """Add a word to the user dictionary (persisted)."""
        lower = word.lower()
        if lower not in self._user_words:
            # Another running copy of the app may have saved words since this
            # one last read the file; fold them in rather than write over them.
            self._load_user_words()
            self._user_words.add(lower)
            self._save_user_words()
            if self._on_words_added:
                self._on_words_added({lower})

    def set_emote_names(self, names: set[str]) -> None:
        """Replace the emote name set."""
        new_names = {n.lower() for n in names}
        added = new_names - self._emote_names
        self._emote_names = new_names
        if added and self._on_words_added:
            self._on_words_added(added)

    def add_username(self, name: str) -> None:
        """Add a username to the dynamic dictionary."""
        if name:
            lower = name.lower()
            if lower not in self._usernames:
                self._usernames.add(lower)
                if self._on_username_added:
                    self._on_username_added(lower)

    def contains(self, word: str) -> bool:
        """Check if a word is in any custom dictionary layer."""
        lower = word.lower()
        return lower in self._user_words or lower in self._emote_names or lower in self._usernames
