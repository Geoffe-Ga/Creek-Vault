"""The first words of a note, for a page written about that note.

A praxis or a paradox page is only of use if it says what the writing said. Its
source's title often doesn't: a scan's is its file name.
"""

from __future__ import annotations

import re
from typing import Final

_LINE_MARKER: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*(?:[#>]+[ \t]*|[-*+][ \t]*(?:\[[ xX]\][ \t]*)?)",
    re.MULTILINE,
)
"""Markdown heading, quote, list and task-checkbox prefixes on a line."""

_EMBED: Final[re.Pattern[str]] = re.compile(r"!\[\[[^\]\n]*\]\]")
"""An embedded picture or page, which opens the note of every scan (#2435)."""

_CODES: Final[re.Pattern[str]] = re.compile(r"\*\*|`")
"""Bold and code marks, which open the note of every function."""

_LINK: Final[re.Pattern[str]] = re.compile(
    r"\[\[(?:[^\[\]|\n]*\|)?(?P<shown>[^\[\]\n]*)\]\]"
)
"""A link to another note, with the words it shows."""

_HEADING: Final[re.Pattern[str]] = re.compile(r"^[ \t]*#{1,6}[ \t].*$", re.MULTILINE)
"""A heading's whole line."""


def plain_lines(body: str) -> list[str]:
    """Return *body*'s lines of words, without Markdown marks or empty lines.

    Args:
        body: A note's markdown body.

    Returns:
        Each line that holds words, its whitespace collapsed.
    """
    plain = _LINE_MARKER.sub("", _CODES.sub("", _EMBED.sub("", body)))
    return [
        line for line in (" ".join(raw.split()) for raw in plain.splitlines()) if line
    ]


def cut_on_a_word(text: str, limit: int) -> str:
    """Return *text*, or its longest start within *limit* that ends a word.

    Args:
        text: Whitespace-collapsed prose.
        limit: The most characters to return.

    Returns:
        *text* unchanged when it fits; otherwise its longest prefix within the
        cap that ends before a space, or a hard cut when there is no space.
    """
    if len(text) <= limit:
        return text
    cut = text[: limit + 1].rfind(" ")
    return text[:cut].rstrip() if cut > 0 else text[:limit]


def opening_words(body: str, limit: int) -> str:
    """Return the first words of a note, on one line.

    Headings are left out where the note says anything else, because a page
    that quotes a note shows its title already.

    Args:
        body: A note's markdown body.
        limit: The most characters to return, the closing ``…`` included.

    Returns:
        The words, or ``""`` for a note that has none.
    """
    unlinked = _LINK.sub(r"\g<shown>", _EMBED.sub("", body))
    lines = plain_lines(_HEADING.sub("", unlinked)) or plain_lines(unlinked)
    words = " ".join(lines)
    if len(words) <= limit:
        return words
    return cut_on_a_word(words, limit - 1) + "…"


__all__ = ["cut_on_a_word", "opening_words", "plain_lines"]
