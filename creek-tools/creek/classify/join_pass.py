"""Join a vault's short chat messages before they are sorted (ADR-0023).

What belongs together is decided by :mod:`creek.classify.short_chats`. This is
what happens in the vault: the index picks the notes worth opening, each joined
note is written and read back, and only then do its messages' files go.

A pass can be killed at any point. The ids of the notes it is making stand in a
file until everything about them is done, and the next pass begins with that
file (:meth:`_Joining.finish_the_last`), so no message is lost and none is left
in the vault twice.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, NamedTuple
from urllib.parse import unquote

import frontmatter

from creek._containment import contained_markdown
from creek.classify.short_chats import (
    CHAT_PLATFORMS,
    ChatNote,
    Conversation,
    is_untouched,
    join,
    joined_line,
    runs_to_join,
    soon_after,
)
from creek.ingest.upload_receipts import record_joined_receipts
from creek.models import Fragment, FragmentSource
from creek.vault.index import OWN_WRITING_SUBDIR, open_index
from creek.vault.joined_notes import JOINED_KEY, digest_of, members_of
from creek.vault.links import extract_wikilinks
from creek.vault.mutations import Fingerprint, file_fingerprint
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, try_validate_fragment
from creek.vault.writer import VaultWriter, platform_folder

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from creek.classify.short_chats import JoinedNote
    from creek.vault.index import IndexedFragment

logger = logging.getLogger(__name__)

JOURNAL_RELPATH: Final[tuple[str, ...]] = (
    "00-Creek-Meta",
    "Processing-Log",
    "joining-chats.jsonl",
)
"""The ids of the joined notes a pass has not finished with."""

NOTES_A_BATCH: Final[int] = 100
"""About how many messages are joined before the content lock is let go."""

_LARGEST_FILE: Final[int] = 8192
"""The size in bytes above which a note can't hold one short message."""

_EDITED_AFTER_SECONDS: Final[float] = 120.0
"""How much newer than its import a file is when somebody has edited it since."""

_NOT_READ: Final[frozenset[str]] = frozenset({"00-Creek-Meta", OWN_WRITING_SUBDIR})
"""The folders not searched for links: Creek's own records, and the notes."""

_FIELDS: Final[frozenset[str]] = frozenset(
    {*Fragment.model_fields, *Fragment.model_computed_fields}
)

_ID: Final[re.Pattern[str]] = re.compile(r"frag-[\w-]+")
_LINKED_FILE: Final[re.Pattern[str]] = re.compile(r"\]\(<?([^)>]+)\.md\b")


@dataclass
class JoinOutcome:
    """What one pass joined.

    Attributes:
        messages: How many messages were joined.
        notes: How many notes they became.
        added: The files of those notes.
        gone: The files of the messages. One that could not be removed is
            listed as well, since its words stand in a joined note by now.
        errors: What went wrong, one line each.
    """

    messages: int = 0
    notes: int = 0
    added: set[Path] = field(default_factory=set)
    gone: set[Path] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)


class _Row(NamedTuple):
    """One chat note, as far as the index tells.

    Attributes:
        said_at: When it was sent.
        answered: Whether it is not the owner's own, which orders a question
            and its answer.
        path: Its file, relative to the vault.
        note_id: Its id.
        worth_opening: Whether it may be joined, by what the index says.
    """

    said_at: datetime
    answered: bool
    path: str
    note_id: str
    worth_opening: bool


class _Opened(NamedTuple):
    """One message's note, with what tells whether its file changed since."""

    path: Path
    note: ChatNote
    seen: Fingerprint


def join_short_chats(
    vault_path: Path, *, between_batches: Callable[[int], None]
) -> JoinOutcome:
    """Join the short chat messages of a vault. Call it with the content lock held.

    Args:
        vault_path: The vault's root.
        between_batches: Called after every batch with how many files it opened,
            to let the content lock go for a moment. What was not opened yet is
            read afresh afterwards.

    Returns:
        What was joined. Running it again right away joins nothing, and neither
        does a folder without the rest of a vault around it.
    """
    try:
        joining = _Joining(vault_path)
    except FileNotFoundError:
        logger.info("Short messages not joined: the vault isn't set up")
        return JoinOutcome()
    joining.finish_the_last()
    stretches = _stretches(vault_path, leave=joining.left_behind)
    if stretches:
        named = _named_elsewhere(vault_path)
        for batch in _batches(stretches):
            for stretch in batch:
                joining.join_stretch(stretch, named)
            between_batches(sum(len(stretch) for stretch in batch))
    joining.settle()
    outcome = joining.outcome
    if outcome.notes:
        logger.info("%s", joined_line(outcome.messages, outcome.notes))
    return outcome


class _Joining:
    """One pass's work on the vault's files."""

    def __init__(self, vault_path: Path) -> None:
        """Touch nothing yet.

        Args:
            vault_path: The vault's root.
        """
        self.outcome = JoinOutcome()
        self.left_behind: set[str] = set()
        """Ids of messages whose files could not be removed."""
        self._vault = vault_path
        self._writer = VaultWriter(vault_path=vault_path)
        self._journal = vault_path.joinpath(*JOURNAL_RELPATH)
        self._became: dict[str, str] = {}
        self._unfinished: set[str] = set()

    def finish_the_last(self) -> None:
        """Finish or undo what a pass that was killed left half done."""
        for joined_id in _read_journal(self._journal):
            path = self._writer.find_fragment(joined_id)
            if path is None:
                # Never written, or erased since. Its messages stand by themselves.
                continue
            opened = self._open(path)
            if opened is None:
                self._unfinished.add(joined_id)
                continue
            leftover = [
                found
                for member in members_of(opened.note.extra)
                if (found := self._message(member.note_id, member.digest)) is not None
            ]
            whole = len(leftover) == len(members_of(opened.note.extra))
            if whole and self._was_cut_off(opened, leftover):
                self._remove(opened.path)
                continue
            self._let_go(joined_id, leftover)
            self._became |= {
                member.note_id: joined_id for member in members_of(opened.note.extra)
            }

    def join_stretch(self, stretch: Sequence[_Row], named: frozenset[str]) -> None:
        """Join what belongs together among some messages that follow each other.

        Args:
            stretch: The messages, of one conversation.
            named: Ids and names that pages elsewhere in the vault use.
        """
        opened: dict[str, _Opened] = {}
        for row in stretch:
            found = self._open(self._vault / row.path, named=named)
            if found is not None:
                opened[found.note.fragment.id] = found
        for run in runs_to_join(found.note for found in opened.values()):
            messages = [opened[note.fragment.id] for note in run]
            self._replace(messages, join(run))

    def settle(self) -> None:
        """Bring Creek's other records in line, and forget what is finished."""
        if self._became:
            try:
                self._forget_vectors()
                record_joined_receipts(self._vault, self._became)
            except (OSError, ValueError, ImportError) as exc:
                # The next pass finds the journal and does this again.
                self._fail("joined messages' vectors could not be removed", exc)
                return
        if self._unfinished:
            lines = "".join(_journal_line(note_id) for note_id in self._unfinished)
            self._journal.write_text(lines, encoding="utf-8")
        else:
            self._journal.unlink(missing_ok=True)

    def _open(
        self, path: Path, *, named: frozenset[str] = frozenset()
    ) -> _Opened | None:
        """Read one note, or return ``None`` for a file that isn't one now."""
        seen = file_fingerprint(path)
        if seen is None or path.is_symlink():
            return None
        try:
            post = frontmatter.load(str(path))
        except FRONTMATTER_LOAD_ERRORS as exc:
            self._fail("a chat note could not be read", exc)
            return None
        header = post.metadata.copy()
        fragment = try_validate_fragment(header, path)
        if fragment is None:
            return None
        extra = {key: value for key, value in header.items() if key not in _FIELDS}
        extra |= _unknown_in_source(header.get("source"))
        held = fragment.id in named or path.stem.casefold() in named
        return _Opened(
            path, ChatNote(fragment, post.content, extra, path.stem, held), seen
        )

    def _message(self, note_id: str, digest: str) -> _Opened | None:
        """Return a message's own note, if it still says what a joined note says."""
        path = self._writer.find_fragment(note_id)
        found = None if path is None else self._open(path)
        if found is None or digest_of(found.note.body) != digest:
            return None
        return found if is_untouched(found.note) else None

    @staticmethod
    def _was_cut_off(joined: _Opened, messages: list[_Opened]) -> bool:
        """Report whether the disk or the power went while a note was written."""
        whole, held = (
            join([found.note for found in messages]).body,
            joined.note.body.strip(),
        )
        return len(held) < len(whole) and whole.startswith(held)

    def _replace(self, messages: list[_Opened], joined: JoinedNote) -> None:
        """Write one joined note, and remove its messages once it stands."""
        joined_id = joined.fragment.id
        if self._writer.find_fragment(joined_id) is not None:
            # It was made before and has been changed since. Leave both.
            return
        self._note_in_journal(joined_id)
        try:
            path = self._writer.write_fragment(
                joined.fragment, joined.body, extra_frontmatter=joined.extra
            )
        except (OSError, RuntimeError) as exc:
            self._fail("short messages could not be joined", exc)
            return
        _to_disk(path)
        if not self._stands(path, joined):
            self._fail("a joined note could not be read back", None)
            self._remove(path)
            return
        self.outcome.messages += len(messages)
        self.outcome.notes += 1
        self.outcome.added.add(path)
        self._became |= {found.note.fragment.id: joined_id for found in messages}
        self._let_go(joined_id, messages)

    def _stands(self, path: Path, joined: JoinedNote) -> bool:
        """Report whether the file at *path* holds all of a joined note."""
        found = self._open(path)
        return (
            found is not None
            and found.note.fragment.id == joined.fragment.id
            and found.note.body.strip() == joined.body.strip()
            and found.note.fragment.privacy_tier == joined.fragment.privacy_tier
            and found.note.extra.get(JOINED_KEY) == joined.extra[JOINED_KEY]
        )

    def _let_go(self, joined_id: str, messages: Iterable[_Opened]) -> None:
        """Remove the files of messages that a joined note holds now."""
        for found in messages:
            if file_fingerprint(found.path) != found.seen:
                # Edited this very moment. What it says now is nowhere else.
                continue
            self.outcome.gone.add(found.path)
            if not self._remove(found.path):
                self.left_behind.add(found.note.fragment.id)
                self._unfinished.add(joined_id)

    def _remove(self, path: Path) -> bool:
        """Delete one note's file, and report whether it is gone."""
        try:
            self._writer.remove_fragment(path)
        except OSError as exc:
            self._fail("a joined message's own file could not be removed", exc)
            return False
        return True

    def _note_in_journal(self, joined_id: str) -> None:
        """Record that a joined note is about to be written."""
        self._journal.parent.mkdir(parents=True, exist_ok=True)
        with self._journal.open("a", encoding="utf-8") as journal:
            journal.write(_journal_line(joined_id))
            journal.flush()
            os.fsync(journal.fileno())

    def _forget_vectors(self) -> None:
        """Remove the vectors of messages that are no longer notes."""
        from creek.link.embeddings import (
            embeddings_cache_path,
            purge_fragment_ids_from_cache,
        )

        purge_fragment_ids_from_cache(embeddings_cache_path(self._vault), self._became)

    def _fail(self, what: str, exc: BaseException | None) -> None:
        """Record a problem, naming no note and quoting nothing."""
        reason = "" if exc is None else f" ({type(exc).__name__})"
        self.outcome.errors.append(f"[join] {what}{reason}")


def _unknown_in_source(source: object) -> dict[str, object]:
    """Return what a header says of a note's source that Creek doesn't know."""
    if not isinstance(source, dict):
        return {}
    known = FragmentSource.model_fields
    return {f"source.{key}": value for key, value in source.items() if key not in known}


def _to_disk(path: Path) -> None:
    """Wait until a file is on the disk, so a power cut can't take it back."""
    with path.open("rb") as written:
        os.fsync(written.fileno())


def _journal_line(joined_id: str) -> str:
    """Return one line of the journal."""
    return json.dumps({"id": joined_id}) + "\n"


def _read_journal(path: Path) -> list[str]:
    """Return the ids in the journal. A line cut short came before its note."""
    if not path.is_file():
        return []
    return _ID.findall(path.read_text(encoding="utf-8", errors="replace"))


def _stretches(vault_path: Path, *, leave: set[str]) -> list[list[_Row]]:
    """Return the messages worth opening, by the index alone.

    Args:
        vault_path: The vault's root.
        leave: Ids that a joined note holds already.

    Returns:
        Lists of at least two messages that follow each other in a conversation
        with nothing in between that must keep them apart.
    """
    talks: dict[Conversation, list[_Row]] = {}
    seen: set[str] = set()
    twice: set[str] = set()
    with open_index(vault_path) as index:
        for platform in CHAT_PLATFORMS:
            for row in index.iter(platform=platform, subtree=OWN_WRITING_SUBDIR):
                (twice if row.id in seen else seen).add(row.id)
                if row.authored_at is not None:
                    talks.setdefault(_talk_of(row), []).append(_seen_in_index(row))
    twice |= leave
    found: list[list[_Row]] = []
    for talk in talks.values():
        found.extend(_worth_opening(sorted(talk), twice))
    return found


def _talk_of(row: IndexedFragment) -> Conversation:
    """Return the conversation a row's note is part of."""
    source = json.loads(row.skeleton)["source"]
    return (
        row.platform,
        source.get("conversation_id"),
        source.get("channel"),
        source.get("interlocutor"),
    )


def _seen_in_index(row: IndexedFragment) -> _Row:
    """Return what the index says of one message."""
    edited = row.mtime_ns / 1e9 - datetime.fromisoformat(row.ingested).timestamp()
    folder = f"{OWN_WRITING_SUBDIR}/{platform_folder(row.platform)}"
    return _Row(
        said_at=datetime.fromisoformat(str(row.authored_at)),
        answered=not row.own_voice,
        path=row.path,
        note_id=row.id,
        worth_opening=(
            not (row.classification_method or row.source_id or row.parent_id)
            and not (row.threads or row.eddies)
            and row.size <= _LARGEST_FILE
            and edited <= _EDITED_AFTER_SECONDS
            and PurePosixPath(row.path).parent.as_posix() == folder
        ),
    )


def _worth_opening(talk: list[_Row], leave: set[str]) -> Iterator[list[_Row]]:
    """Yield the stretches of one conversation, in the order it was held."""
    stretch: list[_Row] = []
    for row in talk:
        fits = row.worth_opening and row.note_id not in leave
        if not (fits and stretch and _may_follow(stretch[-1], row)):
            if len(stretch) > 1:
                yield stretch
            stretch = []
        if fits:
            stretch.append(row)
    if len(stretch) > 1:
        yield stretch


def _may_follow(before: _Row, after: _Row) -> bool:
    """Report whether two messages can stand in one stretch.

    Two of one moment stay together here: which of them came first is not known,
    and :func:`~creek.classify.short_chats.runs_to_join` has to see both to say so.
    """
    return before.said_at == after.said_at or soon_after(before.said_at, after.said_at)


def _batches(stretches: list[list[_Row]]) -> Iterator[list[list[_Row]]]:
    """Yield *stretches* some at a time, about :data:`NOTES_A_BATCH` messages each."""
    batch: list[list[_Row]] = []
    held = 0
    for stretch in stretches:
        batch.append(stretch)
        held += len(stretch)
        if held >= NOTES_A_BATCH:
            yield batch
            batch, held = [], 0
    if batch:
        yield batch


def _named_elsewhere(vault_path: Path) -> frozenset[str]:
    """Return every note id and link name on the pages that aren't notes.

    Args:
        vault_path: The vault's root.

    Returns:
        Ids as they stand, and names in one case.
    """
    named: set[str] = set()
    for folder in vault_path.iterdir():
        if folder.name in _NOT_READ or folder.name.startswith("."):
            continue
        for page in contained_markdown(folder):
            text = page.read_text(encoding="utf-8", errors="replace")
            named.update(_ID.findall(text))
            linked = extract_wikilinks(text)
            linked.extend(unquote(name) for name in _LINKED_FILE.findall(text))
            named.update(name.rpartition("/")[2].casefold() for name in linked)
    return frozenset(named)


__all__ = ["JOURNAL_RELPATH", "JoinOutcome", "join_short_chats"]
