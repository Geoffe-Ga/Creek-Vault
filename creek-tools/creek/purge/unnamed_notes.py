"""Which weekly Unnamed digests go when a note they quote does (#2369).

``creek report --type unnamed`` quotes the title and the first words of every
fragment note under ``10-Liminal/Unnamed``. No scrub can find those words, so
the whole digest goes.

A digest keeps the id of each note it quotes, and is judged by that alone: two
notes can share a title. One written before it kept ids is judged by whatever
it does say of a note: the file it links to, the title and the excerpt.

This module only decides. :class:`~creek.purge.engine.PurgeEngine` owns the
walk, the containment check, the dry run and the record of what was deleted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from creek.generate.unnamed import (
    DIGEST_TYPE,
    DIGESTS_SUBFOLDER,
    UNNAMED_SUBPATH,
    excerpt_from_body,
    excerpt_line,
    heading_line,
)

UNNAMED_RELDIR: Final[Path] = Path(*UNNAMED_SUBPATH)
"""The folder a digest reads fragment notes from, and is written beneath."""

_IS_DIGEST: Final[re.Pattern[str]] = re.compile(
    rf"^type:\s*[\"']?{re.escape(DIGEST_TYPE)}[\"']?\s*$", re.MULTILINE
)

_LINK: Final[re.Pattern[str]] = re.compile(r"^- Link:(?P<to>.*)$", re.MULTILINE)
"""The line of an entry that says which note it quotes."""

_KEPT_ID: Final[re.Pattern[str]] = re.compile(
    r"%%(?P<beside>frag-[\w-]+)%%$|^(?:\[\[)?(?P<bare>frag-[\w-]+)(?:\]\])?$"
)
"""An id beside the link, or in place of one for a note that gets none."""

_LINKED_FILE: Final[re.Pattern[str]] = re.compile(r"\[\[(?:[^\[\]|]*/)?([^\[\]|/]+)")

_SCRUBBED: Final[str] = "[purged]"
"""What an earlier purge left where an id was. A test holds it to the engine's."""


@dataclass(frozen=True)
class QuotedNote:
    """What a digest can have said of a note that is being erased.

    Attributes:
        note_id: The note's id, or ``""`` for none.
        names: Every name its page answers to, and its id, case-folded.
        lines: The lines that quote its title and its first words.
    """

    note_id: str
    names: frozenset[str]
    lines: frozenset[str]

    @classmethod
    def of(cls, note_id: str, title: str, names: list[str], body: str) -> QuotedNote:
        """Return what a digest says of the note with this id, title and body.

        Args:
            note_id: The note's id, or ``""`` for none.
            title: Its title.
            names: Every name its page answers to.
            body: Its body.

        Returns:
            The note, as a digest quotes it.
        """
        excerpt = excerpt_from_body(body)
        lines = {heading_line(title)} if title.strip() else set()
        if excerpt:
            lines.add(excerpt_line(excerpt))
        return cls(
            note_id=note_id,
            names=frozenset(name.casefold() for name in (note_id, *names) if name),
            lines=frozenset(line.strip() for line in lines),
        )


@dataclass(frozen=True)
class UnnamedDigest:
    """One digest, and the notes it quotes.

    Attributes:
        page: Its file.
        ids: The ids it kept.
        linked: The files its other entries link to, case-folded.
        lines: Every line of it, or none when it kept the id of every note.
        orphaned: Whether an earlier purge took an entry's link and left the
            words beneath it, as it did before #2369.
    """

    page: Path
    ids: frozenset[str]
    linked: frozenset[str]
    lines: frozenset[str]
    orphaned: bool

    def quotes(self, note: QuotedNote) -> bool:
        """Whether this digest goes with *note*.

        Args:
            note: The note being erased.

        Returns:
            ``True`` when it quotes the note, or one erased before it.
        """
        return (
            self.orphaned
            or note.note_id in self.ids
            or not self.linked.isdisjoint(note.names)
            or not self.lines.isdisjoint(note.lines)
        )


def read_digest(page: Path, data: bytes) -> UnnamedDigest | None:
    """Return the digest *data* holds, or ``None`` when it is another page.

    Args:
        page: A page under :data:`UNNAMED_RELDIR`.
        data: Its bytes.

    Returns:
        The digest. A page the owner keeps in the same folder is not one.
    """
    text = data.decode("utf-8", errors="replace")
    if _IS_DIGEST.search(_header(text)) is None:
        return None
    ids: set[str] = set()
    linked: set[str] = set()
    orphaned = False
    unidentified = False
    for entry in _LINK.finditer(text):
        target = entry["to"].strip()
        kept = _KEPT_ID.search(target)
        if kept is not None:
            ids.add(kept["beside"] or kept["bare"])
        elif not target or _SCRUBBED in target:
            orphaned = True
        else:
            unidentified = True
            linked.update(name.casefold() for name in _LINKED_FILE.findall(target))
    lines = {line.strip() for line in text.split("\n")} if unidentified else set()
    return UnnamedDigest(
        page=page,
        ids=frozenset(ids),
        linked=frozenset(linked),
        lines=frozenset(lines),
        orphaned=orphaned,
    )


def _header(text: str) -> str:
    """Return a page's front matter, or ``""`` when it has none."""
    body = text.lstrip("\ufeff")
    return body.partition("\n---")[0] if body.startswith("---") else ""


def digest_reads_notes_in(page: Path, unnamed: Path) -> bool:
    """Whether a fragment note at *page* would be quoted in a digest.

    Args:
        page: A page under *unnamed*.
        unnamed: The vault's :data:`UNNAMED_RELDIR`.

    Returns:
        ``False`` beneath a ``Digests`` folder, which is only written to.
    """
    return DIGESTS_SUBFOLDER not in page.relative_to(unnamed).parts


__all__ = [
    "UNNAMED_RELDIR",
    "QuotedNote",
    "UnnamedDigest",
    "digest_reads_notes_in",
    "read_digest",
]
