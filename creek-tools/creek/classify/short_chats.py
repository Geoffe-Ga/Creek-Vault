"""Which short chat messages are joined into one note, and that note (ADR-0023).

"ok, tomorrow then" says too little to sort. The messages around it say what it
was about, so the owner asked for them to be sorted as one note.

This module reads and writes nothing. The pass over a vault
(:mod:`creek.classify.join_pass`) and ``creek process``, which sorts before it
writes, both ask it, so a conversation is joined the same way by either. It goes
by who wrote, when, where and how much. What a message says is never looked at.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import chain
from typing import TYPE_CHECKING, Final, NamedTuple

from creek.classify.privacy_filter import max_source_tier
from creek.classify.tags_pass import extract
from creek.models import Authorship, Fragment, PrivacyTier, SourcePlatform
from creek.vault.joined_notes import (
    ALIASES_KEY,
    JOINED_KEY,
    Member,
    as_header,
    digest_of,
)
from creek.vault.tier_reading import DEFAULT_TIER

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

CHAT_PLATFORMS: Final[tuple[str, ...]] = (
    SourcePlatform.CHATGPT.value,
    SourcePlatform.CLAUDE.value,
    SourcePlatform.DISCORD.value,
)
"""The platforms whose notes are messages of a conversation."""

SHORT_WORDS: Final[int] = 60
"""The most words a message has that is too short to be sorted by itself."""

JOINED_WORDS: Final[int] = 300
"""The most words a joined note has."""

LONGEST_GAP: Final[timedelta] = timedelta(minutes=60)
"""The longest silence inside a joined note. After a longer one it is a new talk."""

_LETTERS_A_WORD: Final[int] = 8
"""Counts a word for so many letters in text that puts no spaces between words."""

_HEADING: Final[re.Pattern[str]] = re.compile(r"\A# [^\n]*(?:\n+|\Z)")
"""The heading an import opens a message's note with, like ``# #garden``."""

_ITS_OWN: Final[frozenset[str]] = frozenset(
    {
        "id",
        "title",
        "source",
        "created",
        "ingested",
        "authored_at",
        "privacy_tier",
        "voice_weight",
        "representativeness",
        "tags",
    }
)
"""The fields an import fills in. In any other, somebody or something judged."""

_UNTOUCHED: Final[dict[str, object]] = {
    name: definition.get_default(call_default_factory=True)
    for name, definition in Fragment.model_fields.items()
    if name not in _ITS_OWN
}
"""What each remaining field holds in a note nothing has looked at yet."""

Conversation = tuple[str, str | None, str | None, str | None]
"""Platform, conversation, channel and who it was with."""

_Talk = tuple[Conversation, str | None]
"""A conversation in one file. Two servers can each have a ``general``."""


@dataclass(frozen=True)
class ChatNote:
    """A note, as far as joining looks at it.

    Attributes:
        fragment: Its fields.
        body: Its text.
        extra: What its header holds beside the fields.
        name: Its file's name without the ending, or ``""`` before it has one.
        held: Whether the caller knows a reason to leave it as it is.
    """

    fragment: Fragment
    body: str
    extra: Mapping[str, object] = field(default_factory=dict)
    name: str = ""
    held: bool = False


class JoinedNote(NamedTuple):
    """The note some messages become, ready to be written.

    Attributes:
        fragment: Its fields.
        body: Its text.
        extra: What its header holds beside the fields.
    """

    fragment: Fragment
    body: str
    extra: dict[str, object]


def conversation_of(fragment: Fragment) -> Conversation:
    """Return the conversation a message is part of.

    Args:
        fragment: The message's note.

    Returns:
        What every message of the same conversation shares.
    """
    source = fragment.source
    return (
        str(source.platform),
        source.conversation_id,
        source.channel,
        source.interlocutor,
    )


def soon_after(before: datetime, after: datetime) -> bool:
    """Report whether a message still belongs to the talk of the one before it.

    Args:
        before: When the one before was sent.
        after: When it was sent.
    """
    return timedelta() < after - before <= LONGEST_GAP


def is_untouched(note: ChatNote) -> bool:
    """Report whether a note says only what an import writes.

    Args:
        note: A note. One that is sorted, linked, split, joined already or
            flagged by the secret scan says more, and so does one with a header
            line Creek doesn't know. An import turns each ``#word`` of the text
            into a tag, a channel's name among them, so only another tag counts.
    """
    return (
        not note.extra
        and all(
            getattr(note.fragment, name) == value for name, value in _UNTOUCHED.items()
        )
        and set(note.fragment.tags) <= set(extract(note.body))
    )


def runs_to_join(notes: Iterable[ChatNote]) -> list[list[ChatNote]]:
    """Return the messages to join, one list for each note they become.

    Args:
        notes: Notes in any order. Those that can't be joined belong here too:
            one that stands between two messages keeps them apart.

    Returns:
        Lists of at least two messages, each in the order they were sent.
    """
    talks: defaultdict[_Talk, list[tuple[datetime, ChatNote]]]
    talks = defaultdict(list)
    for note in notes:
        said_at = note.fragment.authored_at
        if note.fragment.source.platform in CHAT_PLATFORMS and said_at is not None:
            talk = conversation_of(note.fragment), note.fragment.source.original_file
            talks[talk].append((said_at, note))
    return [run for talk in talks.values() for run in _runs_in(talk)]


def _runs_in(talk: list[tuple[datetime, ChatNote]]) -> Iterator[list[ChatNote]]:
    """Yield the runs of one conversation that become one note each."""
    run: list[ChatNote] = []
    words = 0
    for note, length in _in_order(talk):
        if run and not (
            length and _follows(run[-1], note) and words + length <= JOINED_WORDS
        ):
            yield from _worth_joining(run)
            run, words = [], 0
        if length:
            run.append(note)
            words += length
    yield from _worth_joining(run)


def _worth_joining(run: list[ChatNote]) -> Iterator[list[ChatNote]]:
    """Yield *run* when it holds more than one message."""
    if len(run) > 1:
        yield run


def _in_order(
    talk: list[tuple[datetime, ChatNote]],
) -> Iterator[tuple[ChatNote, int]]:
    """Yield a conversation's messages as they were sent, each with its length.

    The length is ``0`` for one that can't be joined.
    """
    # A question and its answer carry one time. They stand in one order
    # throughout, or two questions would seem to follow each other.
    talk.sort(key=lambda sent: (sent[0], _written_by_owner(sent[1].fragment)))
    at_once = Counter((said_at, _author(note.fragment)) for said_at, note in talk)
    for said_at, note in talk:
        alone = at_once[said_at, _author(note.fragment)] == 1
        length = _length(note.body)
        yield note, length if alone and _may_join(note, length) else 0


def _author(fragment: Fragment) -> tuple[str, str | None]:
    """Return who wrote a message."""
    return str(fragment.source.author), fragment.source.author_slug


def _written_by_owner(fragment: Fragment) -> bool:
    """Report whether a message is the owner's own."""
    return _author(fragment) == (Authorship.SELF.value, None)


def _may_join(note: ChatNote, length: int) -> bool:
    """Report whether one message can be part of a joined note at all."""
    source = note.fragment.source
    return (
        not note.held
        and 0 < length <= SHORT_WORDS
        and not source.origin_key
        and not source.author_slug
        and is_untouched(note)
    )


def _follows(before: ChatNote, after: ChatNote) -> bool:
    """Report whether *after* goes on where *before* stopped, in the same note."""
    first, second = before.fragment, after.fragment
    if first.authored_at is None or second.authored_at is None:
        return False
    return (
        soon_after(first.authored_at, second.authored_at)
        and first.authored_at.date() == second.authored_at.date()
        and first.created.date() == second.created.date()
        and first.source == second.source
        and level_of(first) == level_of(second)
        and first.voice_weight == second.voice_weight
        and first.representativeness == second.representativeness
    )


def level_of(fragment: Fragment) -> PrivacyTier:
    """Return how private a message is, ``personal`` when it doesn't say (ADR-0021).

    Args:
        fragment: The message's note.
    """
    tier = PrivacyTier(fragment.privacy_tier)
    return DEFAULT_TIER if tier is PrivacyTier.UNCLASSIFIED else tier


def _length(body: str) -> int:
    """Return how many words a note's text has, its heading left out."""
    text = _HEADING.sub("", body.strip())
    return max(len(text.split()), len(text) // _LETTERS_A_WORD)


def join(run: Sequence[ChatNote]) -> JoinedNote:
    """Return the note that some messages become.

    Their words stand in it as they were. It is as private as the most private
    of them, whatever the run was made of.

    Args:
        run: The messages, in the order they were sent.

    Returns:
        The note. Its id is the same whenever the same messages are joined.
    """
    parts = [note.fragment for note in run]
    made_of = ":".join(part.id for part in parts)
    digest = hashlib.sha256(f"joined:{made_of}".encode()).hexdigest()
    fragment = parts[0].model_copy(
        update={
            "id": f"frag-{digest[:12]}",
            "ingested": max(part.ingested for part in parts),
            "privacy_tier": max_source_tier(map(level_of, parts)),
            "tags": list(dict.fromkeys(chain.from_iterable(p.tags for p in parts))),
        },
        deep=True,
    )
    return JoinedNote(fragment, _one_text([note.body for note in run]), _header(run))


def _header(run: Sequence[ChatNote]) -> dict[str, object]:
    """Return what a joined note's header says of the messages in it."""
    members = [
        Member(note.fragment.id, note.fragment.authored_at, digest_of(note.body))
        for note in run
    ]
    extra: dict[str, object] = {JOINED_KEY: as_header(members)}
    if names := [note.name for note in run if note.name]:
        extra[ALIASES_KEY] = names
    return extra


def _one_text(bodies: Sequence[str]) -> str:
    """Return some notes' text as one, with a heading they share said once."""
    first = bodies[0].strip()
    said = _HEADING.match(first)
    parts = [first]
    for body in bodies[1:]:
        text = body.strip()
        heading = _HEADING.match(text)
        if said and heading and heading[0].strip() == said[0].strip():
            text = text[heading.end() :]
        parts.append(text)
    return "\n\n".join(parts)


def joined_line(messages: int, notes: int) -> str:
    """Return what was joined, as a line for the owner.

    Args:
        messages: How many messages.
        notes: How many notes they became.
    """
    return (
        f"Joined {messages} short messages into {notes} "
        f"{'note' if notes == 1 else 'notes'}."
    )


__all__ = [
    "CHAT_PLATFORMS",
    "JOINED_WORDS",
    "LONGEST_GAP",
    "SHORT_WORDS",
    "ChatNote",
    "Conversation",
    "JoinedNote",
    "conversation_of",
    "is_untouched",
    "join",
    "joined_line",
    "level_of",
    "runs_to_join",
    "soon_after",
]
