"""What a note made of several chat messages says about them (ADR-0023).

The messages' own files are gone once the joined note stands, so its header is
the only record of which messages it holds. An import asks it whether a message
is filed already, and an erasure asks it which note holds the message somebody
wants gone. Both read it here, so that they can't come to differ.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import TYPE_CHECKING, Final, NamedTuple

from creek.time import ensure_aware

if TYPE_CHECKING:
    from collections.abc import Mapping

JOINED_KEY: Final[str] = "joined_from"
"""The header key that lists the messages, in the order they stand in the note."""

ALIASES_KEY: Final[str] = "aliases"
"""The header key with the messages' file names, which links go on finding."""


class Member(NamedTuple):
    """One message a joined note holds.

    Attributes:
        note_id: The id the message's own note had.
        said_at: When it was sent, or ``None`` when that can't be read.
        digest: :func:`digest_of` its text.
    """

    note_id: str
    said_at: datetime | None
    digest: str


def digest_of(body: str) -> str:
    """Return what tells one note's text from another's.

    Args:
        body: The text. Space around it doesn't count.

    Returns:
        A SHA-256, in hex.
    """
    return hashlib.sha256(body.strip().encode()).hexdigest()


def as_header(members: list[Member]) -> list[dict[str, str]]:
    """Return *members* as :data:`JOINED_KEY` holds them.

    Args:
        members: The messages, each with the time it was sent.

    Returns:
        One entry for each.
    """
    return [
        {
            "id": member.note_id,
            "authored_at": "" if member.said_at is None else member.said_at.isoformat(),
            "sha256": member.digest,
        }
        for member in members
    ]


def members_of(header: Mapping[str, object]) -> list[Member]:
    """Return the messages a note holds.

    Args:
        header: The note's front matter.

    Returns:
        The messages. None for a note that was never joined. An entry without
        an id is passed over.
    """
    listed = header.get(JOINED_KEY)
    if not isinstance(listed, list):
        return []
    return [
        Member(note_id, _moment(entry.get("authored_at")), str(entry.get("sha256")))
        for entry in listed
        if isinstance(entry, dict)
        and isinstance(note_id := entry.get("id"), str)
        and note_id.strip()
    ]


def member_ids(header: Mapping[str, object]) -> list[str]:
    """Return the ids of the messages a note holds.

    Args:
        header: The note's front matter.

    Returns:
        The ids, none for a note that was never joined.
    """
    return [member.note_id for member in members_of(header)]


def _moment(value: object) -> datetime | None:
    """Return a header's time, which an editor may have taken out of its quotes."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return ensure_aware(value) if isinstance(value, datetime) else None


__all__ = [
    "ALIASES_KEY",
    "JOINED_KEY",
    "Member",
    "as_header",
    "digest_of",
    "member_ids",
    "members_of",
]
