r"""The words of a Rich Text file, without its formatting codes (#2433).

RTF is what TextEdit and WordPad save by default. The format is plain ASCII:
``\word`` codes, ``{groups}`` that limit how far a code reaches, and the text in
between. Reading it for its words needs four things: which groups hold no text
(the font table, pictures), which codes stand for a character or a line break,
and the two ways of writing a letter outside ASCII, ``\'e9`` and ``\u8217``.
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field, replace
from typing import Final

_SIGNATURE: Final[bytes] = b"{\\rtf"

_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"\\(?P<word>[a-zA-Z]{1,32})(?P<number>-?\d{1,10})?[ ]?"
    r"|\\'(?P<byte>[0-9a-fA-F]{2})"
    r"|\\(?P<symbol>.)"
    r"|(?P<brace>[{}])"
    r"|(?P<break>[\r\n]+)"
    r"|(?P<text>[^\\{}\r\n]+)",
    re.DOTALL,
)

_SILENT_GROUPS: Final[frozenset[str]] = frozenset(
    {
        *("fonttbl", "colortbl", "stylesheet", "listtable", "listoverridetable"),
        *("info", "generator", "themedata", "colorschememapping", "latentstyles"),
        *("datastore", "rsidtbl", "xmlnstbl", "pict", "object", "fldinst"),
        *("header", "headerl", "headerr", "headerf"),
        *("footer", "footerl", "footerr", "footerf"),
    }
)
r"""Groups that hold no text of the document's own. ``\*`` marks the rest."""

_PARAGRAPH: Final[str] = "\n\n"

_WORDS: Final[dict[str, str]] = {
    **dict.fromkeys(("par", "sect", "page"), _PARAGRAPH),
    **dict.fromkeys(("line", "row"), "\n"),
    **dict.fromkeys(("tab", "cell"), "\t"),
    "emdash": "\u2014",
    "endash": "\u2013",
    "bullet": "\u2022",
    "lquote": "\u2018",
    "rquote": "\u2019",
    "ldblquote": "\u201c",
    "rdblquote": "\u201d",
}
"""Codes that stand for text."""

_SYMBOLS: Final[dict[str, str]] = {
    **{literal: literal for literal in "\\{}"},
    **dict.fromkeys("\r\n", _PARAGRAPH),
    "~": "\u00a0",
    "_": "\u2011",
}
"""Escaped characters. TextEdit ends a paragraph with an escaped line break."""


_BULLET_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*[\u2022\u25e6\u25aa]\t", re.MULTILINE
)
"""How RTF writes a list item: the mark itself, then a tab."""


@dataclass(frozen=True)
class _Group:
    """What is in force inside one pair of braces.

    Attributes:
        silent: Whether the group's text belongs to the document.
        fallback: How many characters follow a Unicode code for old readers.
    """

    silent: bool = False
    fallback: int = 1


@dataclass
class _Reader:
    """Collects a file's words, one token at a time."""

    codepage: str = "cp1252"
    group: _Group = field(default_factory=_Group)
    outer: list[_Group] = field(default_factory=list)
    words: list[str] = field(default_factory=list)
    encoded: bytearray = field(default_factory=bytearray)
    skip: int = 0

    def read(self, source: str) -> str:
        """Return the words of *source*, the whole file.

        Args:
            source: The file, one character for each byte.

        Returns:
            Its text, with a blank line between paragraphs.
        """
        position = 0
        while token := _TOKEN_RE.match(source, position):
            position = token.end()
            if token["byte"] is None:
                self._decode()
            if token["word"] == "bin":
                position += max(0, int(token["number"] or 0))
            elif token["word"] is not None:
                self._word(token["word"], token["number"])
            elif token["brace"] is not None:
                self._brace(token["brace"])
            else:
                self._character(token)
        self._decode()
        text = "".join(self.words).encode("utf-16", "surrogatepass")
        return _tidied(text.decode("utf-16", "replace"))

    def _brace(self, brace: str) -> None:
        """Enter or leave a group."""
        self.skip = 0
        if brace == "{":
            self.outer.append(self.group)
        elif self.outer:
            self.group = self.outer.pop()

    def _word(self, word: str, number: str | None) -> None:
        """Act on one ``\\word`` code."""
        if word in _SILENT_GROUPS:
            self.group = replace(self.group, silent=True)
        elif word == "u" and number is not None:
            self._put(chr(int(number) % 0x10000))
            self.skip = self.group.fallback
        elif word == "uc":
            self.group = replace(self.group, fallback=int(number or 1))
        elif word == "ansicpg":
            self._use(f"cp{number}")
        else:
            self._put(_WORDS.get(word, ""))

    def _character(self, token: re.Match[str]) -> None:
        """Take in a letter, an escaped character or a run of plain text."""
        if token["byte"] is not None:
            if self.skip:
                self.skip -= 1
            elif not self.group.silent:
                self.encoded.append(int(token["byte"], 16))
        elif token["symbol"] == "*":
            self.group = replace(self.group, silent=True)
        elif token["symbol"] is not None:
            self._put(_SYMBOLS.get(token["symbol"], ""))
        elif token["text"] is not None:
            self._put(token["text"][self.skip :])
            self.skip = max(0, self.skip - len(token["text"]))

    def _put(self, text: str) -> None:
        """Keep *text* unless the group holds none of the document's own."""
        if not self.group.silent:
            self.words.append(text)

    def _use(self, codepage: str) -> None:
        """Read the bytes that follow as *codepage*, when Python knows it."""
        try:
            self.codepage = codecs.lookup(codepage).name
        except LookupError:
            return

    def _decode(self) -> None:
        """Turn the bytes gathered so far into letters.

        Together, because one letter can take two of them.
        """
        if self.encoded:
            self._put(self.encoded.decode(self.codepage, "replace"))
            self.encoded.clear()


def _tidied(text: str) -> str:
    """Return *text* as Markdown: list marks, line breaks and blank lines."""
    lines = (line.rstrip() for line in text.replace("\u2028", "\n").split("\n"))
    listed = _BULLET_RE.sub("- ", "\n".join(lines))
    return re.sub(r"\n{3,}", _PARAGRAPH, listed).strip()


def rtf_to_text(raw: bytes) -> str | None:
    """Return the words of a Rich Text file.

    Args:
        raw: The file's bytes.

    Returns:
        Its text, or ``None`` when the bytes aren't RTF, whatever the file is
        called.
    """
    if not raw.lstrip().startswith(_SIGNATURE):
        return None
    return _Reader().read(raw.decode("latin-1"))


__all__ = ["rtf_to_text"]
