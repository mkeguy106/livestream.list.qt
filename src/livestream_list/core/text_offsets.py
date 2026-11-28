"""Converting text offsets between Python and Qt.

Python indexes strings by code point. Qt (``QLineEdit.cursorPosition``,
``setSelection``, ``QString`` in general) indexes by UTF-16 code unit. The two
agree until the text contains a character outside the Basic Multilingual
Plane (most emoji), which is one code point but two UTF-16 units. Mixing the
two shifts every later offset by one per such character: an autocorrect that
replaces the wrong letters, an underline drawn under the wrong word.

Convert at the boundary, in whichever direction the value is travelling.
"""

from __future__ import annotations


def utf16_len(text: str) -> int:
    """Length of ``text`` in UTF-16 code units, which is how Qt counts it."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def to_utf16_offset(text: str, index: int) -> int:
    """Convert a Python (code point) offset into ``text`` to a Qt offset."""
    index = max(0, min(index, len(text)))
    return utf16_len(text[:index])


def from_utf16_offset(text: str, offset: int) -> int:
    """Convert a Qt (UTF-16) offset into ``text`` to a Python offset.

    An offset that falls between the two halves of a surrogate pair is
    rounded down to the start of that character.
    """
    if offset <= 0:
        return 0
    units = 0
    for i, ch in enumerate(text):
        width = 2 if ord(ch) > 0xFFFF else 1
        if units + width > offset:
            return i
        units += width
    return len(text)
