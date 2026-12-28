"""Links from a report to the notes it is about, that open them (#2455).

The generators name a note by its id, ``[[frag-8e06628aeaf9]]``, which is what
they know. Obsidian opens a file by its name, and no file is named after an
id, so every such link made a new empty note when clicked. They still write
the id; this turns it into a link just before the page is saved.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from creek.classify.privacy_filter import raw_privacy_tier
from creek.models import PrivacyTier
from creek.vault.links import link_safe_name, read_header_meta

if TYPE_CHECKING:
    from pathlib import Path

    from creek.vault.writer import VaultWriter

_BY_ID: Final[re.Pattern[str]] = re.compile(
    r"\[\[(?P<id>frag-[\w-]+)(?:\|(?P<shown>[^\[\]]*))?\]\]"
)
"""A link to a note by its id, with or without the words to show for it."""


_OPENED: Final[re.Pattern[str]] = re.compile(
    r"\[\[[^\[\]]*\]\] %%(?P<id>frag-[\w-]+)%%"
)
"""A link :func:`open_note_links` made, with the id it kept."""


def open_note_links(
    text: str,
    vault_path: Path,
    *,
    in_table: bool = False,
    keep_ids: bool = False,
    admitted: bool = False,
) -> str:
    """Return *text* with each link to a note's id made a link to its file.

    An intimate note stays an id and is no link: its file's name holds its
    title, and a report can be read where the note can't. So does an id the
    vault has no note for, and every id in a vault that isn't set up.

    Args:
        text: A page's body.
        vault_path: The vault's root.
        in_table: Whether the links stand in a table, where ``|`` ends a cell,
            so that a link can only show the file's name.
        keep_ids: Whether to leave the id beside the link, as a comment that
            Obsidian doesn't show. A purge finds the lexicon by it, and
            :func:`bare_note_ids` undoes it.
        admitted: Whether the page was asked for at a level that holds every
            note it names, so an intimate one is linked too. An erasure finds a
            link and takes it out; a title in plain words would stay.

    Returns:
        The body to save.
    """
    if _BY_ID.search(text) is None:
        return text
    # Imported here: the writer needs the models, and loading them loads this.
    from creek.vault.writer import VaultWriter

    try:
        writer = VaultWriter(vault_path=vault_path)
    except FileNotFoundError:
        writer = None
    opened: dict[str, tuple[str, str] | None] = {}

    def _link(match: re.Match[str]) -> str:
        fragment_id, shown = match["id"], match["shown"]
        if fragment_id not in opened:
            opened[fragment_id] = _file_and_title(
                writer, fragment_id, admitted=admitted
            )
        note = opened[fragment_id]
        if note is None:
            return shown or fragment_id
        stem, title = note
        link = f"[[{stem}]]" if in_table else f"[[{stem}|{shown or title}]]"
        return f"{link} %%{fragment_id}%%" if keep_ids else link

    return _BY_ID.sub(_link, text)


def bare_note_ids(text: str) -> str:
    """Return *text* with each link to a note replaced by the note's id.

    A note can be renamed or made intimate, which changes how a page links it
    and not what the page says. This is what two versions are compared by.

    Args:
        text: A page written with ``keep_ids``, or before there was one.

    Returns:
        The text, with ids where the links were.
    """
    return _BY_ID.sub(r"\g<id>", _OPENED.sub(r"\g<id>", text))


def _file_and_title(
    writer: VaultWriter | None, fragment_id: str, *, admitted: bool
) -> tuple[str, str] | None:
    """Return the name of a note's file and its title, if it may be named."""
    path = None if writer is None else writer.find_fragment(fragment_id)
    if path is None:
        return None
    meta = read_header_meta(path)
    if not admitted and raw_privacy_tier(meta) is PrivacyTier.INTIMATE:
        return None
    return path.stem, link_safe_name(str(meta.get("title") or "")) or path.stem


__all__ = ["bare_note_ids", "open_note_links"]
