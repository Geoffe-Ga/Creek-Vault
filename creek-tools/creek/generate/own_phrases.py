"""Which phrases a writer repeats, counted from the words they wrote.

A voice profile tells the model to lean on them and the lexicon lists them, so a
piece of a web address must not count as one, nor must "in the" (#2569).
"""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING, Final

from creek.link.naming import STOPWORDS

if TYPE_CHECKING:
    from collections.abc import Iterable

_IMAGE: Final = re.compile(r"!\[[^\]]*\]\([^)]*\)|!\[\[[^\]]*\]\]")
_LINK_TARGET: Final = re.compile(r"(?<=\])\([^)\s]*(?:\s+\"[^\"]*\")?\)")
_WIKILINK_TARGET: Final = re.compile(r"\[\[[^\]|]*\|(?=[^\]]*\]\])")
_ADDRESS: Final = re.compile(
    r"\b(?:https?://|www\.)[^\s<>)\]]+"
    r"|\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
    r"|\b(?:[a-z0-9-]+\.)+(?:com|org|net|io|ai|co|gov|edu|dev|app)\b(?:/[^\s<>)\]]*)?",
    re.IGNORECASE,
)
_HTML_TAG: Final = re.compile(r"</?[a-z][^<>]*>", re.IGNORECASE)
_WORD: Final = re.compile(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)*")
_ENDINGS: Final[frozenset[str]] = frozenset({"d", "ll", "m", "re", "s", "t", "ve"})
"""What follows the apostrophe in a contraction such as *it's* or *they've*."""

_SHORT_FORMS: Final[frozenset[str]] = frozenset(
    {"didn", "doesn", "isn", "ll", "wasn", "won", "wouldn", "couldn", "aren", "ain"}
)
"""What comes before the *'t* in the contractions the stop words leave out."""


def _is_filler(word: str) -> bool:
    """Return whether *word* says nothing alone, such as *the* or *it's*."""
    start, _, ending = word.partition("'")
    return (start in STOPWORDS or (start in _SHORT_FORMS and bool(ending))) and (
        not ending or ending in _ENDINGS
    )


def written_words(text: str) -> list[str]:
    """Return *text*'s words in lowercase, as a reader sees them.

    A link counts by the words it shows. Its address, a picture and an HTML tag
    are no words of the writer's.

    Args:
        text: Markdown prose.

    Returns:
        The words in order, each with its apostrophe.
    """
    for pattern in (_IMAGE, _LINK_TARGET, _WIKILINK_TARGET, _HTML_TAG, _ADDRESS):
        text = pattern.sub(" ", text)
    return [word.replace("\u2019", "'").lower() for word in _WORD.findall(text)]


def count_phrases(texts: Iterable[str], shortest: int, longest: int) -> Counter[str]:
    """Count every phrase in *texts* of *shortest* to *longest* words.

    A phrase made only of small words, such as "in the", is everybody's and is
    left out.

    Args:
        texts: Markdown prose, one entry a note.
        shortest: The fewest words in a phrase.
        longest: The most words in a phrase.

    Returns:
        Each phrase with how often it occurs, in the order first met.
    """
    counts: Counter[str] = Counter()
    for text in texts:
        words = written_words(text)
        filler = [_is_filler(word) for word in words]
        for length in range(shortest, longest + 1):
            for start in range(len(words) - length + 1):
                if not all(filler[start : start + length]):
                    counts[" ".join(words[start : start + length])] += 1
    return counts
