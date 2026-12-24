"""Notes written from two fragments, and what an erasure leaves of them (#2366).

``creek report --type paradox`` and ``--type synchronicity`` each write a note
that records a relation between exactly two fragments: their titles, and a
sentence a model wrote after reading both. An ``intimate`` paradox keeps those
words in a stub of the same name instead (#1506). The reference scrub removes
the erased fragment's id and links from such a note and leaves its title and
the model's sentence, so the whole note has to go.

One part is not the generator's. The note ends in a reflection prompt, and what
the owner writes under it is their own. A note that holds such writing is kept,
stripped of everything above the prompt. Writing *above* the prompt goes with
the rest: nothing there tells it apart from the model's sentence, and an
erasure that guessed would leave the erased words behind.

This module only decides. :class:`~creek.purge.engine.PurgeEngine` owns the
walk, the containment check, the dry run and the counts.
"""

from __future__ import annotations

import re
from typing import Final, NamedTuple

import frontmatter

from creek.vault.reader import FRONTMATTER_LOAD_ERRORS

PAIR_NOTE_RELDIR: Final[str] = "10-Liminal"
"""The folder holding every pair note, and the stubs beside them."""

STUB_TYPE: Final[str] = "intimate-stub"
"""``type:`` of the stub an ``intimate`` paradox's words are diverted to."""

_PAIR_NOTE_TYPES: Final[frozenset[str]] = frozenset(
    {"paradox", "synchronicity", STUB_TYPE},
)
"""``type:`` values a generated pair note declares."""

ERASED_LINE: Final[str] = (
    "[Erased: this note was written from a fragment that has since been purged]"
)
"""What stands where the derived text was, in a note kept for the owner's words."""

GENERATED_CLOSINGS: Final[tuple[str, ...]] = (
    "These fragments hold tension with each other. "
    "What truth lives in the space between them?",
    "These fragments emerged independently but echo each other. "
    "What pattern is trying to surface?",
    "#synchronicity",
)
"""What the generators themselves write under the prompt heading.

Spelled out rather than imported, because ``creek.generate`` pulls the model
provider stack into a path that must run without it. A test holds the two
together.
"""

_PROMPT_HEADING: Final[re.Pattern[str]] = re.compile(
    r"^## Reflection prompt[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)
"""The heading that divides the derived text from the owner's."""

_DERIVED_KEYS: Final[tuple[str, ...]] = (
    "meaning",
    "sources",
    "similarity",
    "time_gap_days",
    "frequencies",
)
"""Front matter that says something about the two fragments."""

_PURGED_ID: Final[str] = "purged"
"""An erased id as the reference scrub leaves it, brackets stripped."""

_ID_WRAPPING: Final[str] = "[]'\" "
"""What can surround an id in a ``fragments:`` entry.

A scrubbed bare id, ``[purged]``, parses as a nested one-item list, so entries
are compared through ``str``.
"""


_UNREADABLE: Final[tuple[type[BaseException], ...]] = (
    *FRONTMATTER_LOAD_ERRORS,
    RecursionError,
    MemoryError,
)
"""What a malformed or hostile header can raise."""


class PairNoteErasure(NamedTuple):
    """What to do with one pair note.

    Attributes:
        is_stub: Whether the file is an intimate stub, which has its own count.
        kept: The bytes to leave behind, or ``None`` to delete the file.
    """

    is_stub: bool
    kept: bytes | None


def erase_from_pair_note(data: bytes, fragment_id: str) -> PairNoteErasure | None:
    """Decide what erasing *fragment_id* does to one note.

    A note that already names an erased fragment is taken too. Until #2366 a
    purge left these notes standing, so the next one clears what it finds.

    Args:
        data: The note's bytes.
        fragment_id: Id of the fragment being purged.

    Returns:
        The decision, or ``None`` when the note is to be left as it is: it is
        not a pair note, names neither, or was already stripped.
    """
    if fragment_id.encode() not in data and _PURGED_ID.encode() not in data:
        return None
    pair_note = _read_pair_note(data)
    if pair_note is None:
        return None
    meta, body, listed = pair_note
    erased = {fragment_id, _PURGED_ID}
    surviving = [entry for entry in listed if _bare_id(entry) not in erased]
    if len(surviving) == len(listed) or ERASED_LINE in body:
        return None
    is_stub = meta["type"] == STUB_TYPE
    own_words = _reflection_section(body)
    if own_words is None:
        return PairNoteErasure(is_stub=is_stub, kept=None)
    post = frontmatter.Post(f"{ERASED_LINE}\n\n{own_words}")
    post.metadata = _without_derived_keys(meta) | {"fragments": surviving}
    kept = frontmatter.dumps(post).encode("utf-8", errors="surrogateescape")
    return PairNoteErasure(is_stub=is_stub, kept=kept)


def _read_pair_note(
    data: bytes,
) -> tuple[dict[str, object], str, list[object]] | None:
    """Split a pair note into front matter, body and the fragments it names.

    Args:
        data: The note's bytes.

    Returns:
        The three parts, or ``None`` when *data* cannot be read as front matter
        or is some other kind of page.
    """
    text = data.decode("utf-8", errors="surrogateescape")
    try:
        meta, body = frontmatter.parse(text)
    except _UNREADABLE:
        return None
    listed = meta.get("fragments")
    if meta.get("type") not in _PAIR_NOTE_TYPES or not isinstance(listed, list):
        return None
    return meta, body, listed


def _bare_id(entry: object) -> str:
    """Return a ``fragments:`` entry without its brackets, quotes or alias."""
    return str(entry).partition("|")[0].strip(_ID_WRAPPING)


def _reflection_section(body: str) -> str | None:
    """Return the prompt section when the owner has written in it.

    The *last* prompt heading divides the note, so a sentence that quotes the
    heading cannot carry the text around it across.

    Args:
        body: The note's body.

    Returns:
        The section, heading included, or ``None`` when there is no such
        heading or nothing under it but the generator's own lines.
    """
    headings = list(_PROMPT_HEADING.finditer(body))
    if not headings:
        return None
    written = body[headings[-1].end() :]
    for closing in GENERATED_CLOSINGS:
        written = written.replace(closing, "")
    return body[headings[-1].start() :] if written.strip() else None


def _without_derived_keys(meta: dict[str, object]) -> dict[str, object]:
    """Return *meta* without what it says about the two fragments.

    The shared frequencies are repeated among the tags, so they go from there
    as well.

    Args:
        meta: The note's front matter.

    Returns:
        A new mapping, the owner's own keys and tags included.
    """
    kept = {key: value for key, value in meta.items() if key not in _DERIVED_KEYS}
    frequencies, tags = meta.get("frequencies"), meta.get("tags")
    if isinstance(frequencies, list) and isinstance(tags, list):
        shared = {str(code).lower() for code in frequencies}
        kept["tags"] = [tag for tag in tags if str(tag).lower() not in shared]
    return kept
