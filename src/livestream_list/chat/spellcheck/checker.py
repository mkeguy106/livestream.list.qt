"""Spellcheck wrapper with hunspell (Linux) and pyspellchecker (cross-platform) backends."""

from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .dictionary import CustomDictionary

logger = logging.getLogger(__name__)

# Pattern to detect URLs
_URL_RE = re.compile(r"(https?://|www\.)\S+", re.IGNORECASE)

# Standard hunspell dictionary search paths
_DICT_SEARCH_PATHS = [
    "/usr/share/hunspell",
    "/usr/share/myspell",
    "/usr/share/myspell/dicts",
    "/app/share/hunspell",  # Flatpak
]

# PyInstaller bundled dictionaries
if hasattr(sys, "_MEIPASS"):
    _DICT_SEARCH_PATHS.insert(0, os.path.join(sys._MEIPASS, "hunspell"))

# Windows: dictionaries next to the executable
if sys.platform == "win32":
    _exe_dir = os.path.dirname(sys.executable)
    _DICT_SEARCH_PATHS.insert(0, os.path.join(_exe_dir, "hunspell"))
    # Also check beside the package source (dev installs)
    _DICT_SEARCH_PATHS.insert(0, str(Path(__file__).parent.parent.parent.parent / "hunspell"))


def _find_hunspell_dict(lang: str = "en_US") -> tuple[str, str]:
    """Find hunspell dictionary files (.dic and .aff) on the system.

    Returns (dic_path, aff_path).
    Raises FileNotFoundError if not found.
    """
    search_paths = list(_DICT_SEARCH_PATHS)

    # Also check DICPATH env var
    dicpath = os.environ.get("DICPATH")
    if dicpath:
        search_paths.extend(dicpath.split(os.pathsep))

    for directory in search_paths:
        dic = Path(directory) / f"{lang}.dic"
        aff = Path(directory) / f"{lang}.aff"
        if dic.exists() and aff.exists():
            return str(dic), str(aff)

    raise FileNotFoundError(
        f"Hunspell dictionary '{lang}' not found. "
        f"Install hunspell-en-us (Debian/Ubuntu) or hunspell-en_us (Arch)."
    )


def _damerau_levenshtein(a: str, b: str) -> int:
    """Compute Damerau-Levenshtein distance (transpositions count as 1 edit)."""
    len_a, len_b = len(a), len(b)
    # Use a dict-based DP to handle the transposition case
    d: dict[tuple[int, int], int] = {}
    for i in range(-1, len_a + 1):
        d[i, -1] = i + 1
    for j in range(-1, len_b + 1):
        d[-1, j] = j + 1
    for i in range(len_a):
        for j in range(len_b):
            cost = 0 if a[i] == b[j] else 1
            d[i, j] = min(
                d[i - 1, j] + 1,  # deletion
                d[i, j - 1] + 1,  # insertion
                d[i - 1, j - 1] + cost,  # substitution
            )
            # Transposition
            if i > 0 and j > 0 and a[i] == b[j - 1] and a[i - 1] == b[j]:
                d[i, j] = min(d[i, j], d[i - 2, j - 2] + 1)
    return d[len_a - 1, len_b - 1]


def _load_bundled_words() -> list[str]:
    """Load the bundled adult word list so these words aren't flagged."""
    words: list[str] = []
    # Try importlib.resources first (works for installed packages)
    try:
        from importlib.resources import files

        data_dir = files("livestream_list.chat.spellcheck") / "data"
        adult_path = data_dir / "adult.txt"
        text = adult_path.read_text(encoding="utf-8")
        words = [w.strip() for w in text.splitlines() if w.strip()]
    except Exception:
        # Fallback to __file__-relative path
        try:
            data_file = Path(__file__).parent / "data" / "adult.txt"
            if data_file.exists():
                text = data_file.read_text(encoding="utf-8")
                words = [w.strip() for w in text.splitlines() if w.strip()]
        except Exception:
            pass
    return words


class _SpellBackend:
    """Thin wrapper providing a unified API over hunspell or pyspellchecker."""

    def __init__(self) -> None:
        self.name: str = ""
        self._engine: Any = None
        self._init_backend()

    def _init_backend(self) -> None:
        # Try hunspell first (fast C extension, Linux/Flatpak only)
        try:
            import hunspell as _hunspell  # type: ignore[import-not-found]

            dic_path, aff_path = _find_hunspell_dict()
            self._engine = _hunspell.HunSpell(dic_path, aff_path)
            self.name = "hunspell"
            return
        except (ImportError, FileNotFoundError, OSError):
            pass

        # Fall back to pyspellchecker (pure Python, cross-platform)
        try:
            from spellchecker import SpellChecker as PySpellChecker

            self._engine = PySpellChecker(distance=1)
            self.name = "pyspellchecker"
            return
        except (ImportError, ValueError, FileNotFoundError):
            # ValueError/FileNotFoundError: pyspellchecker can't find its bundled
            # dictionary (e.g. en.json.gz missing in PyInstaller builds)
            pass

        raise ImportError("No spellcheck backend available (tried hunspell, pyspellchecker)")

    def check(self, word: str) -> bool:
        if self.name == "hunspell":
            return self._engine.spell(word)  # type: ignore[no-any-return]
        # pyspellchecker: word is known if it's in the frequency dictionary
        return word.lower() in self._engine

    def suggest(self, word: str) -> list[str]:
        if self.name == "hunspell":
            return self._engine.suggest(word)  # type: ignore[no-any-return]
        # pyspellchecker returns an unordered set or None
        candidates = self._engine.candidates(word)
        if not candidates:
            return []
        # Closest first, so get_confident_correction works correctly. Many
        # candidates tie at distance 1 ("teh": the, tea, ten, teth...), and
        # autocorrect applies the first one, so break ties by how common the
        # word is; the name makes the order independent of set order.
        frequency = self._engine.word_frequency
        lower = word.lower()
        return sorted(
            candidates,
            key=lambda s: (_damerau_levenshtein(lower, s.lower()), -frequency[s], s),
        )

    @property
    def adds_are_cheap(self) -> bool:
        """True if adding one word at a time is affordable on the GUI thread.

        hunspell's add is a hash insert. pyspellchecker rebuilds its letter
        set from the whole 160k-word dictionary on every load_words call,
        about 22 ms however few words are added.
        """
        return self.name == "hunspell"

    def add(self, word: str) -> None:
        if self.name == "hunspell":
            self._engine.add(word)
        else:
            self._engine.word_frequency.load_words([word.lower()])

    def add_batch(self, words: list[str]) -> None:
        """Add multiple words at once (much faster for pyspellchecker)."""
        if not words:
            return
        if self.name == "hunspell":
            for word in words:
                self._engine.add(word)
        else:
            self._engine.word_frequency.load_words([w.lower() for w in words])


def caret_inside(start: int, end: int, caret: int) -> bool:
    """True if the text cursor sits within the word spanning [start, end].

    Inclusive at both ends. A caret resting exactly on either edge means the
    user has navigated there to edit the word, so autocorrect must leave it
    alone — otherwise deleting a character rewrites the word out from under
    them and throws the caret past it.
    """
    return start <= caret <= end


def choose_confident_correction(word: str, suggestions: Sequence[str]) -> str | None:
    """Pick the suggestion safe to apply silently, or None to leave the word.

    This is the autocorrect decision only. The click-to-correct popup offers
    the full suggestion list regardless — the bar is higher here because
    autocorrect rewrites text the user did not ask it to touch.

    Applies, in order:
      1. Apostrophe expansions win outright (dont -> don't). High confidence,
         and names essentially never collide with a contraction.
      2. Capitalized words are left alone. A capitalized word is a name far
         more often than a typo, and silently turning "Kaydop" into "Gaydo"
         is worse than leaving a typo underlined.
      3. Multi-word suggestions are rejected. Splitting "arejay" into
         "are jay" is the most disruptive edit autocorrect can make.
      4. Otherwise accept a lone suggestion, or a top suggestion within
         Damerau-Levenshtein distance 1 (covers transposition and one-char
         slips).
    """
    candidates = [s for s in suggestions if s.lower() != word.lower()]
    if not candidates:
        return None

    # 1. Apostrophe expansion — allowed even for capitalized words.
    for suggestion in candidates:
        stripped = suggestion.replace("'", "").replace("\u2019", "")
        if stripped.lower() == word.lower():
            return suggestion

    # 2. Never silently rewrite something that looks like a name.
    if word[:1].isupper():
        return None

    top = candidates[0]

    # 3. Never split a word in two.
    if " " in top:
        return None

    if len(candidates) == 1:
        return top
    if _damerau_levenshtein(word.lower(), top.lower()) <= 1:
        return top
    return None


class SpellChecker:
    """Wraps spellcheck backend with custom dictionary and chat-aware skip rules."""

    def __init__(self, dictionary: CustomDictionary | None = None) -> None:
        self._spell = _SpellBackend()
        self._dict = dictionary or CustomDictionary()
        logger.info("Spellcheck backend: %s", self._spell.name)

        # Load bundled adult words into backend
        bundled = _load_bundled_words()
        if bundled:
            self._spell.add_batch(bundled)
            logger.debug("Loaded %d bundled words into spellcheck backend", len(bundled))

        # Sync existing custom dictionary words into backend
        custom = list(self._dict.all_words)
        if custom:
            self._spell.add_batch(custom)

        # Register callback so future dictionary additions sync to backend
        self._dict.set_on_words_added(self._on_dict_words_added)
        # A username arrives with every chatter's first message. They are
        # whitelisted by the dictionary itself (_should_skip), so the backend
        # only needs them where adding one costs nothing.
        if self._spell.adds_are_cheap:
            self._dict.set_on_username_added(self._spell.add)

    def _on_dict_words_added(self, words: set[str]) -> None:
        """Callback when new words are added to the custom dictionary."""
        self._spell.add_batch(list(words))

    @property
    def dictionary(self) -> CustomDictionary:
        return self._dict

    def _should_skip(self, word: str) -> bool:
        """Return True if the word should never be flagged."""
        if not word or len(word) <= 1:
            return True
        # Mentions, emote triggers, commands
        if word[0] in ("@", ":", "!"):
            return True
        # Contains any digit — emote names (callsi4Fireanim), numbers, etc.
        # Real English words never contain digits.
        if any(c.isdigit() for c in word):
            return True
        # All caps (LOL, GG, LMAO, etc.)
        if word.isupper():
            return True
        # URLs
        if "://" in word or word.lower().startswith("www."):
            return True
        # Custom dictionary (emotes, usernames, user words)
        if self._dict.contains(word):
            return True
        return False

    def check_word(self, word: str) -> bool:
        """Return True if the word is correctly spelled or whitelisted."""
        if self._should_skip(word):
            return True
        return self._spell.check(word)

    def check_text(self, text: str) -> list[tuple[int, int, str]]:
        """Check text and return misspelled word ranges.

        Returns list of (start_pos, end_pos, word) for each misspelled word.
        """
        results: list[tuple[int, int, str]] = []
        if not text:
            return results

        # Find URL spans to exclude
        url_spans: list[tuple[int, int]] = []
        for m in _URL_RE.finditer(text):
            url_spans.append((m.start(), m.end()))

        # Find word boundaries
        i = 0
        length = len(text)
        while i < length:
            # Skip non-word characters
            if not text[i].isalpha() and not text[i].isdigit() and text[i] not in ("@", ":", "!"):
                i += 1
                continue

            # Find word start
            start = i
            # For @/:!/ prefix, include it in the word for skip detection
            if text[i] in ("@", ":", "!"):
                i += 1
                if i >= length or not text[i].isalpha():
                    continue

            # Find word end (digits included so emote names like
            # "callsi4Fireanim" stay as one token)
            while i < length and (text[i].isalpha() or text[i].isdigit() or text[i] == "'"):
                i += 1

            # An apostrophe belongs to a word only inside it (don't). At the
            # end it is a closing quote or a plural possessive ('hello', dogs'),
            # and keeping it made a correct word a typo that autocorrect then
            # "fixed" by deleting the quote.
            end = i
            while end > start + 1 and text[end - 1] == "'":
                end -= 1

            word = text[start:end]

            # Skip if inside a URL span
            in_url = False
            for url_start, url_end in url_spans:
                if start >= url_start and end <= url_end:
                    in_url = True
                    break
            if in_url:
                continue

            if not self.check_word(word):
                # For words with prefix chars, only underline the alpha part
                actual_start = start
                if text[start] in ("@", ":", "!"):
                    actual_start = start + 1
                results.append((actual_start, end, text[actual_start:end]))

        return results

    def get_suggestions(self, word: str, max_count: int = 5) -> list[str]:
        """Get correction suggestions for a misspelled word."""
        suggestions = self._spell.suggest(word)
        return suggestions[:max_count]

    def get_best_correction(self, word: str) -> str | None:
        """Get the single best correction for a word."""
        suggestions = self._spell.suggest(word)
        if suggestions and suggestions[0].lower() != word.lower():
            return suggestions[0]
        return None

    def get_confident_correction(self, word: str) -> str | None:
        """Get a correction only when it is safe to apply without asking.

        Delegates the decision to :func:`choose_confident_correction`; see
        there for the rules and why each exists.
        """
        if self._should_skip(word):
            return None
        return choose_confident_correction(word, self._spell.suggest(word))

    def add_words(self, words: set[str]) -> None:
        """Whitelist words in the custom dictionary (emotes/usernames)."""
        self._dict.set_emote_names(words)
