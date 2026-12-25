"""A passage in parts, so a local model rewrites only what is prose (#2487).

A small local model asked for "only the rewritten passage" adds a preamble and
a note about its own work, and drops headings and links it was told to keep.
So Creek asks it for less. The passage is cut into paragraphs and list items,
and everything that must come back exactly as it was (a heading, a footnote,
a quotation, code, a table) stays with Creek and is never the model's to lose.
The model gives back one text for each part, held to a JSON schema, and Creek
puts the passage together again.

A cloud model gets the passage whole, as before.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from creek.author.revoice_style import (
    citation_markers,
    citation_spans,
    link_labels,
)
from creek.classify.structured import object_schema, text_schema

if TYPE_CHECKING:
    from creek.classify.llm.answer_schema import JSONSchema

_KEPT_LINE: Final = re.compile(
    r"^\s*(?:#{1,6}[ \t]|\[\^[^\]]+\]:|\||>|(?:[-*_][ \t]*){3,}$"
    r"|!\[[^\]]*\]\([^)]*\)\s*$|!\[\[[^\]]*\]\]\s*$)"
)
"""A line that comes back as it was: a heading, footnote, table row, quotation,
rule or image."""
_ITEM: Final = re.compile(r"^\s*(?:[-*+]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?(?=\S)")
"""The mark that opens a list item, with its checkbox."""
_FENCE: Final = re.compile(r"^\s*(```|~~~)")
_SHORTEST_ROOM: Final = 400
_ROOM_PER_CHARACTER: Final = 3


@dataclass(frozen=True)
class PassageParts:
    """A passage cut into what the model rewrites and what it never sees.

    Attributes:
        blocks: The passage's blocks in order; joined, they are the passage.
        prose: Which of them, by position, are the model's to rewrite.
    """

    blocks: tuple[str, ...]
    prose: tuple[int, ...]

    @property
    def schema(self) -> JSONSchema:
        """The answer's shape: one text for each part, named by its number."""
        return object_schema(
            {
                str(number): text_schema(
                    max(_SHORTEST_ROOM, _ROOM_PER_CHARACTER * len(self.blocks[at]))
                )
                for number, at in enumerate(self.prose, 1)
            }
        )

    def render(self) -> str:
        """Return the numbered parts, each with the marks it has to keep."""
        shown: list[str] = []
        for number, at in enumerate(self.prose, 1):
            part = self.blocks[at].strip()
            spans = " and ".join(citation_spans(part))
            keep = f", with {spans} copied exactly" if spans else ""
            shown.append(f"Part {number}{keep}:\n{part}")
        return "\n\n".join(shown)

    def join(self, answer: str) -> str | None:
        """Put the passage together from the model's *answer*.

        Args:
            answer: The JSON the model returned.

        Returns:
            The whole rewritten passage, or ``None`` when a part is missing.
        """
        try:
            parts = json.loads(answer)
        except json.JSONDecodeError:
            return None
        if not isinstance(parts, dict):
            return None
        blocks = list(self.blocks)
        for number, at in enumerate(self.prose, 1):
            text = parts.get(str(number))
            if not isinstance(text, str) or not text.strip():
                return None
            blocks[at] = _fit(self.blocks[at], text)
        return "".join(blocks)


def _fit(source: str, text: str) -> str:
    """Return the rewrite *text* in the place of *source*.

    A part of one line stays one line, or a list item would fall out of its
    list. A link whose words are still there gets its address back: a small
    model writes "the seed packet" and leaves the brackets out.
    """
    rewritten = text.strip()
    if "\n" not in source.strip():
        rewritten = " ".join(rewritten.split())
    for link, words, target in link_labels(source):
        if words and target not in citation_markers(rewritten):
            label = re.compile(rf"(?<!\w){re.escape(words)}(?!\w)", re.IGNORECASE)
            whole = link.replace("\\", r"\\")
            rewritten = label.sub(whole, rewritten, count=1)
    return rewritten + source[len(source.rstrip()) :]


def split_passage(text: str) -> PassageParts:
    """Cut *text* into paragraphs and list items of prose, and what's between.

    Args:
        text: The caller's passage.

    Returns:
        Its parts. With no prose, there is nothing to rewrite.
    """
    blocks: list[str] = []
    prose: list[int] = []
    fenced = False

    def add(piece: str, *, is_prose: bool) -> None:
        """Add *piece* to the last block when it is of the same kind."""
        if blocks and (prose[-1:] == [len(blocks) - 1]) == is_prose:
            blocks[-1] += piece
        else:
            blocks.append(piece)
            if is_prose:
                prose.append(len(blocks) - 1)

    for line in text.splitlines(keepends=True):
        fence = _FENCE.match(line) is not None
        if fenced or fence or not line.strip() or _KEPT_LINE.match(line):
            add(line, is_prose=False)
        else:
            item = _ITEM.match(line)
            mark = item.group() if item else ""
            if mark:
                add(mark, is_prose=False)
            add(line[len(mark) :], is_prose=True)
        fenced = fenced != fence
    return PassageParts(tuple(blocks), tuple(prose))


__all__ = ["PassageParts", "split_passage"]
