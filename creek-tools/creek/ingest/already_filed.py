"""Ask whether a note is in the vault already, before any work goes into it.

The writer has always kept a second copy of one id out. That is too late for
``creek process``, which had asked the model about the note by then (#2417), and
it misses a newer export of the same chats (#2416): an id hashes the path a note
came from, and claude.ai and ChatGPT put the date in the name of every export.

So a chat turn, a Discord exchange or a post is also recognised by what it says:
the same platform, conversation, moment and words are the same note, whichever
download they arrived in.

What this Creek reads better than the last one says something else, though it is
the same exchange. An ingestor hands over the older wording with the new
(:class:`~creek.ingest.base.EarlierForm`), and :meth:`FiledNotes.put_right`
corrects the filed note in place instead of filing it twice (#2494).

Short chat messages are joined before they are sorted (ADR-0023). A joined note
lists its messages by id and by words, so each of them is filed already.
"""

from __future__ import annotations

from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING, Final

from creek.ingest.intake import findings_of
from creek.models import SourcePlatform
from creek.vault.joined_notes import digest_of, members_of
from creek.vault.reader import iter_vault_fragments

if TYPE_CHECKING:
    from datetime import datetime

    from creek.ingest.base import IngestedFragment
    from creek.models import Fragment
    from creek.vault.writer import VaultWriter

_EXPORT_PLATFORMS: Final[frozenset[str]] = frozenset(
    {
        SourcePlatform.CLAUDE,
        SourcePlatform.CHATGPT,
        SourcePlatform.DISCORD,
        SourcePlatform.SUBSTACK,
    }
)
"""The platforms whose exports are downloaded again, whole, under a new name.

A file of the owner's own is not among them: two files that say the same thing
are two files.
"""

_Words = tuple[str, str | None, str | None, str, str]


class FiledNotes:
    """The notes one vault already holds, for one run of one writer."""

    def __init__(self, writer: VaultWriter, vault_path: Path) -> None:
        """Read nothing yet; the vault is walked when an export first needs it.

        Args:
            writer: The run's vault writer, whose id index answers first.
            vault_path: The vault's root.
        """
        self._writer = writer
        self._fragments_root = vault_path / "01-Fragments"
        self._by_words: dict[_Words, str] | None = None
        self._joined: dict[str, str] = {}
        """The joined note each of its messages is in, by the message's id."""
        self._joined_notes: set[str] = set()

    def find(self, fragment: Fragment, body: str) -> str | None:
        """Return the id *fragment* is filed under, or ``None`` when it is new.

        A new one is remembered, so two exports read in one run are compared
        with each other as well as with the vault.

        Args:
            fragment: The incoming fragment, with the id its source gives it.
            body: The body about to be written.

        Returns:
            Its own id when that is filed, the id of the note saying the same
            thing when an earlier export brought it, the id of the joined note
            it is a part of, or ``None``.
        """
        if self._writer.find_fragment(fragment.id) is not None:
            return fragment.id
        words = _words_of(fragment, body)
        if words is None:
            return None
        filed = self._words()
        if fragment.id in self._joined:
            return self._joined[fragment.id]
        held = filed.setdefault(words, fragment.id)
        return None if held == fragment.id else held

    def put_right(self, item: IngestedFragment) -> str | None:
        """Correct the note an older Creek filed for *item*, if there is one.

        Asked before :meth:`find`, because a note may have the id *item* has
        and still say what the older Creek said. The note keeps its id, its
        file name and everything learnt about it since. One the owner has
        edited says something else by now, and is left as it is. So is a joined
        note: *item* is only a part of it, and the rest would be lost. The part
        counts as filed all the same, so that :meth:`find` doesn't add it again.

        Args:
            item: The incoming note, as it would be written.

        Returns:
            The corrected note's id, or ``None`` when nothing was corrected.
        """
        if item.earlier is None:
            return None
        before = item.fragment.model_copy(
            update={
                "authored_at": item.earlier.authored_at,
                "source": item.fragment.source.model_copy(
                    update={"channel": item.earlier.channel}
                ),
            }
        )
        words = _words_of(before, item.earlier.body)
        held = None if words is None else self._words().pop(words, None)
        if words is None or held is None:
            return None
        if held in self._joined_notes:
            self._words()[words] = held
            self._joined[item.fragment.id] = held
            return None
        fragment = item.fragment.model_copy(update={"id": held})
        if (
            self._writer.update_fragment(
                fragment,
                item.body,
                findings=item.extra_frontmatter | findings_of(item.extra_frontmatter),
                instead_of=item.earlier.title,
            )
            is None
        ):
            return None
        if (now := _words_of(fragment, item.body)) is not None:
            self._words()[now] = held
        return held

    def _words(self) -> dict[_Words, str]:
        """Return what the vault's notes say, reading them the first time."""
        if self._by_words is None:
            self._by_words = self._read_vault()
        return self._by_words

    def _read_vault(self) -> dict[_Words, str]:
        """Return the id of every filed note that came from an export.

        Returns:
            ``{what the note says: its id}``. A joined note is there once for
            each of its messages, and as a whole.
        """
        found: dict[_Words, str] = {}
        for _path, fragment, body, raw in iter_vault_fragments(self._fragments_root):
            for member in members_of(raw):
                self._joined[member.note_id] = fragment.id
                self._joined_notes.add(fragment.id)
                words = _words_said(fragment, member.said_at, member.digest)
                if words is not None:
                    found[words] = fragment.id
            if (words := _words_of(fragment, body)) is not None:
                found[words] = fragment.id
        return found


def _words_of(fragment: Fragment, body: str) -> _Words | None:
    """Return :func:`_words_said` of one whole note."""
    return _words_said(fragment, fragment.authored_at, digest_of(body))


def _words_said(
    fragment: Fragment, said_at: datetime | None, digest: str
) -> _Words | None:
    """Return what makes an exported note the same note in any download.

    Args:
        fragment: A fragment, incoming or filed.
        said_at: When it was written, or one of the messages in it.
        digest: The digest of its text, or of that message's.

    Returns:
        The platform, conversation, channel, moment (or post) and a digest of the body.
        ``None`` for a note that is not from an export, or for an undated
        message: two of those saying "yes" are not known to be one. A post is
        known by its file's name in place of a date, because Creek once lost
        the date of every post it read (#2434) and the same post now arrives
        with one.
    """
    if fragment.source.platform not in _EXPORT_PLATFORMS:
        return None
    if fragment.source.platform == SourcePlatform.SUBSTACK:
        moment = Path(fragment.source.original_file or "").name
    elif said_at is not None:
        moment = said_at.astimezone(UTC).isoformat()
    else:
        return None
    return (
        str(fragment.source.platform),
        fragment.source.conversation_id,
        fragment.source.channel,
        moment,
        digest,
    )


__all__ = ["FiledNotes"]
