"""A rebuildable sidecar index of fragment metadata beside the markdown (#2199).

Owner decision 6 of 2026-11-30 (epic #2188): a vault is *files plus a real
index*. The markdown under the corpus subtrees stays the only source of truth;
this module keeps one derived SQLite file, ``00-Creek-Meta/index.sqlite3``,
holding one row of metadata per fragment so a caller can ask "which fragments
are unclassified?" or "what is this id's tier?" without opening every file.

**The file always wins.** Every row records the ``mtime_ns`` and ``size`` of
the file it was read from. :meth:`VaultIndex.get` and :meth:`VaultIndex.iter`
stat each row's file before returning it, and a row whose stamp disagrees is
re-read from the file (or dropped, when the file is gone or no longer a
fragment). So a fragment edited in Obsidian or a text editor is picked up on
next use, and no reader can be handed a row the file contradicts.
:meth:`VaultIndex.refresh` is the same check over the whole folder: a
``stat``-only walk that re-reads what changed, adds files written outside
Creek, and drops rows whose file is gone.

**Deleting the index loses nothing.** :func:`open_index` is open-or-rebuild: a
missing file, a schema-version mismatch, an unreadable (corrupt) file, a
rebuild a crash interrupted, or a failed upkeep write each lead to a rebuild
from the markdown, never to an error for the caller.

**Upkeep is by the writers, under their own lock.** :func:`index_fragment_written`
and :func:`index_fragment_removed` are what :class:`~creek.vault.writer.VaultWriter`,
the classify, link and manual-review rewrites, the stand-in reset and the purge
engine call in the same locked section as their file change. Upkeep never
creates an index (a vault without one is indexed by its next
:func:`open_index`) and never raises: the file change already happened and is
the truth, so an upkeep failure is logged without content and recorded in a
marker file that makes the next :func:`open_index` refresh.

**Concurrency.** SQLite in WAL mode serialises writers itself, so readers never
block. Every write commits a batch of reads in one short ``BEGIN IMMEDIATE``
transaction and, inside it, re-stats each file: a read whose file changed
since it was stamped is dropped rather than committed, because the writer that
changed the file commits its own row after this transaction. That ordering is
what keeps a rebuild running beside an ingest from overwriting a newer row
with an older read, or deleting the row of a file created mid-walk. The one
operation SQLite cannot serialise, discarding a corrupt file, takes
:func:`creek._fslock.vault_lock` on ``00-Creek-Meta/locks/index.lock``.

**As sensitive as the vault.** Rows hold titles, tiers and, in each row's
skeleton, the bodiless fields the link stages read (source series names and
interlocutors among them, #2201), so the file lives
inside the vault, is never logged (messages here name no path, id or title),
is swept by ``creek purge vault`` and is never part of ``/v1/export``, which
exports ``*.md`` only. ``secure_delete`` is on, and a removal checkpoints and
truncates the WAL, so a purged fragment's title does not linger in freed pages.
Bodies are not stored, only the hash of each fragment's title-plus-body embedding
text (``body_text_hash``, #2206); vectors stay in ``embeddings.parquet``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import stat
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, Self
from urllib.request import pathname2url

import frontmatter
from pydantic import ConfigDict

from creek._containment import escaping_child
from creek._fslock import vault_lock
from creek.embedding_text import EmbeddingRecipe, embedding_hash, fragment_text
from creek.models import (
    Authorship,
    Fragment,
    VoiceClassification,
    WavelengthClassification,
)
from creek.time import LA_TZ, effective_authored_at
from creek.vault.reader import (
    CORPUS_SUBDIRS,
    FRONTMATTER_LOAD_ERRORS,
    try_validate_fragment,
)
from creek.vault.tier_reading import as_private_as, declares_tier, undeclared_tier

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path
    from types import TracebackType

    from pydantic.main import IncEx

logger = logging.getLogger(__name__)

META_DIRNAME: Final[str] = "00-Creek-Meta"
"""The vault directory the index lives in, beside ``embeddings.parquet``."""

INDEX_FILENAME: Final[str] = "index.sqlite3"
"""The index's file name under :data:`META_DIRNAME`."""

STALE_MARKER_SUFFIX: Final[str] = "-stale"
"""Appended to the index path to name the "refresh on next open" marker."""

INDEX_LOCK_RELPATH: Final[str] = "locks/index.lock"
"""Lock (under :data:`META_DIRNAME`) held only while discarding a corrupt index."""

SCHEMA_VERSION: Final[int] = 6
"""Stored as ``PRAGMA user_version``; any other value triggers a rebuild.

Version 4 added ``body_text_hash`` (#2206). Version 5 added the labels a
reflection finds past notes by (``phase`` to ``parent_id``) and
``fragment_links``. Version 6 added ``fragments_by_parent`` (#2620).
"""

INDEXED_SUBDIRS: Final[tuple[str, ...]] = CORPUS_SUBDIRS
"""The vault subtrees whose fragments are indexed: the whole corpus."""

OWN_WRITING_SUBDIR: Final[str] = "01-Fragments"
"""The one subtree that can hold the owner's own writing."""

BUSY_TIMEOUT_MS: Final[int] = 10_000
"""How long one connection waits on another's write before giving up."""

READY_BUSY_TIMEOUT_MS: Final[int] = 1_000
"""The same wait for :func:`open_ready_index`, whose caller cannot wait long."""

COMMIT_BATCH_SIZE: Final[int] = 256
"""Reads committed per write transaction during a refresh."""

ITER_PAGE_SIZE: Final[int] = 512
"""Rows fetched per page by :meth:`VaultIndex.iter`, bounding its memory."""

_SQLITE_WAL_SUFFIXES: Final[tuple[str, ...]] = ("-wal", "-shm", "-journal")
"""Sibling files SQLite keeps beside a database."""

SKELETON_FIELDS: Final[dict[str, IncEx | bool]] = {
    "id": True,
    "title": True,
    "privacy_tier": True,
    "authored_at": True,
    "ingested": True,
    "frequency": {"primary"},
    "source": {"platform", "channel", "conversation_id", "interlocutor"},
    "parent_id": True,
    "child_ids": True,
    "level": True,
    "eddies": True,
    "threads": True,
}
"""The fragment fields a row's skeleton keeps: what the link stages read.

The embeddings pass reads the title, tier and hierarchy; the eddy and thread
detectors add the dates, primary frequency, source series and link lists
(#2201). The body is never kept.
"""


class _SkeletonWavelength(WavelengthClassification):
    """The default wavelength, frozen so one instance can serve every skeleton."""

    model_config = ConfigDict(use_enum_values=True, frozen=True)


class _SkeletonVoice(VoiceClassification):
    """The default voice, frozen so one instance can serve every skeleton."""

    model_config = ConfigDict(use_enum_values=True, frozen=True)


_SKELETON_DEFAULTS: Final[dict[str, object]] = {
    "wavelength": _SkeletonWavelength(),
    "voice": _SkeletonVoice(),
}
"""Values of fields outside :data:`SKELETON_FIELDS` that every skeleton shares.

No link stage reads a skeleton's wavelength or voice, yet each skeleton used
to build its own default pair: about 1 KB per fragment, 50 MB of a
50,000-fragment link pass (#2300). Frozen, so a write that would reach every
skeleton at once raises instead.
"""

_COMPLETE_KEY: Final[str] = "complete"
"""``index_state`` key set to ``"1"`` once a full refresh has committed."""

_SCHEMA: Final[str] = """
CREATE TABLE fragments (
    path TEXT PRIMARY KEY,
    id TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL,
    privacy_tier TEXT NOT NULL,
    platform TEXT NOT NULL,
    authored_at TEXT,
    ingested TEXT NOT NULL,
    title TEXT NOT NULL,
    source_id TEXT,
    classification_method TEXT,
    classified_at TEXT,
    content_hash TEXT NOT NULL,
    body_text_hash TEXT NOT NULL,
    frequencies TEXT NOT NULL,
    eddies TEXT NOT NULL,
    threads TEXT NOT NULL,
    primary_frequency TEXT NOT NULL,
    declared_tier TEXT NOT NULL,
    skeleton TEXT NOT NULL,
    phase TEXT NOT NULL,
    mode TEXT NOT NULL,
    orientation TEXT NOT NULL,
    dosage TEXT NOT NULL,
    voice_register TEXT,
    own_voice INTEGER NOT NULL,
    written_at INTEGER NOT NULL,
    parent_id TEXT
);
CREATE INDEX fragments_by_id ON fragments (id);
CREATE INDEX fragments_by_parent ON fragments (parent_id) WHERE parent_id IS NOT NULL;
CREATE INDEX fragments_by_tier ON fragments (privacy_tier);
CREATE INDEX fragments_by_platform ON fragments (platform);
CREATE INDEX fragments_by_method ON fragments (classification_method);
CREATE INDEX fragments_by_mtime ON fragments (mtime_ns);
CREATE INDEX fragments_by_source ON fragments (source_id);
CREATE INDEX own_by_cell ON fragments (
    primary_frequency, phase, dosage, declared_tier, written_at
) WHERE own_voice = 1;
CREATE TABLE fragment_links (
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    own_voice INTEGER NOT NULL,
    declared_tier TEXT NOT NULL,
    written_at INTEGER NOT NULL
);
CREATE INDEX links_by_target ON fragment_links (
    kind, target, own_voice, declared_tier, written_at
);
CREATE INDEX links_by_path ON fragment_links (path);
CREATE TABLE index_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE non_fragments (
    path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL
);
"""

# Each statement is one literal, column list included, so no query text is
# ever assembled at runtime; ``tests/test_vault_index.py`` pins that all three
# name the same columns in the same order.
_UPSERT: Final[str] = (
    "INSERT OR REPLACE INTO fragments ("
    "path, id, mtime_ns, size, privacy_tier, platform, authored_at, ingested, "
    "title, source_id, classification_method, classified_at, content_hash, "
    "body_text_hash, frequencies, eddies, threads, primary_frequency, "
    "declared_tier, skeleton, phase, mode, orientation, dosage, voice_register, "
    "own_voice, written_at, parent_id"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
    "?, ?, ?, ?, ?, ?, ?, ?)"
)

_SELECT_PAGE: Final[str] = """SELECT
path, id, mtime_ns, size, privacy_tier, platform, authored_at, ingested,
title, source_id, classification_method, classified_at, content_hash,
body_text_hash, frequencies, eddies, threads, primary_frequency, declared_tier,
skeleton, phase, mode, orientation, dosage, voice_register, own_voice,
written_at, parent_id
FROM fragments
WHERE (:tier IS NULL OR privacy_tier = :tier)
  AND (:platform IS NULL OR platform = :platform)
  AND (:any_method OR classification_method IS :method)
  AND (:after IS NULL OR mtime_ns > :after)
  AND (:low IS NULL OR (path >= :low AND path < :high))
  AND path > :cursor
ORDER BY path
LIMIT :page"""

_COVER_STEPS: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "intimate",
        "'open', 'personal', 'unclassified'",
        "NOT IN ('open', 'personal', 'unclassified')",
    ),
    ("personal", "'open'", "IN ('personal', 'unclassified')"),
)
"""Each tier a note can hand down: to which weaker parts, from which notes."""

# Filled in from the two constant rows above, never from a vault or a request.
_COVER: Final[str] = """UPDATE fragments
SET privacy_tier = :tier, declared_tier = :tier,
    skeleton = json_set(skeleton, '$.privacy_tier', :tier)
WHERE parent_id IS NOT NULL AND declared_tier IN ({weaker})
  AND EXISTS (
    SELECT 1 FROM fragments AS note
    WHERE note.id = fragments.parent_id AND note.declared_tier {above})"""

_COVER_LINKS: Final[str] = """UPDATE fragment_links
SET declared_tier = (
    SELECT declared_tier FROM fragments WHERE fragments.path = fragment_links.path)
WHERE path IN (SELECT path FROM fragments WHERE parent_id IS NOT NULL)"""

_SELECT_BY_ID: Final[str] = """SELECT
path, id, mtime_ns, size, privacy_tier, platform, authored_at, ingested,
title, source_id, classification_method, classified_at, content_hash,
body_text_hash, frequencies, eddies, threads, primary_frequency, declared_tier,
skeleton, phase, mode, orientation, dosage, voice_register, own_voice,
written_at, parent_id
FROM fragments WHERE id = ? ORDER BY path"""

_SELECT_BY_SOURCE: Final[str] = """SELECT
path, id, mtime_ns, size, privacy_tier, platform, authored_at, ingested,
title, source_id, classification_method, classified_at, content_hash,
body_text_hash, frequencies, eddies, threads, primary_frequency, declared_tier,
skeleton, phase, mode, orientation, dosage, voice_register, own_voice,
written_at, parent_id
FROM fragments WHERE source_id = ? ORDER BY path"""

_SELECT_BY_PATH: Final[str] = """SELECT
path, id, mtime_ns, size, privacy_tier, platform, authored_at, ingested,
title, source_id, classification_method, classified_at, content_hash,
body_text_hash, frequencies, eddies, threads, primary_frequency, declared_tier,
skeleton, phase, mode, orientation, dosage, voice_register, own_voice,
written_at, parent_id
FROM fragments WHERE path = ?"""


_INSERT_LINK: Final[str] = (
    "INSERT INTO fragment_links "
    "(path, kind, target, own_voice, declared_tier, written_at) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)

_DELETE_LINKS_OF_ID: Final[str] = (
    "DELETE FROM fragment_links WHERE path IN (SELECT path FROM fragments WHERE id = ?)"
)

_SELECT_ANY_PLACED: Final[str] = """SELECT 1 FROM fragments INDEXED BY own_by_cell
WHERE own_voice = 1 AND primary_frequency < 'unclassified' LIMIT 1"""

_SELECT_OWN_CELL: Final[str] = """SELECT
path, id, mtime_ns, size, privacy_tier, platform, authored_at, ingested,
title, source_id, classification_method, classified_at, content_hash,
body_text_hash, frequencies, eddies, threads, primary_frequency, declared_tier,
skeleton, phase, mode, orientation, dosage, voice_register, own_voice,
written_at, parent_id
FROM fragments INDEXED BY own_by_cell
WHERE own_voice = 1 AND primary_frequency = ? AND phase = ? AND dosage = ?
  AND declared_tier = ?
ORDER BY written_at DESC LIMIT ?"""

_SELECT_OWN_LINKED: Final[str] = """SELECT path FROM fragment_links
WHERE kind = ? AND target = ? AND own_voice = 1 AND declared_tier = ?
ORDER BY written_at DESC LIMIT ?"""

_SELECT_LINKED: Final[str] = """SELECT DISTINCT path FROM fragment_links
WHERE kind = ? AND target = ? ORDER BY path"""


class LinkKind(StrEnum):
    """What a ``fragment_links`` record joins a fragment to."""

    THREAD = "thread"
    EDDY = "eddy"


class _Unset(Enum):
    """The type of :data:`ANY`, the "do not filter" sentinel."""

    ANY = "any"


ANY: Final = _Unset.ANY
"""Default of :meth:`VaultIndex.iter`'s ``classification_method``.

``None`` already means "unclassified", so "no filter" needs its own value.
"""

Stamp = tuple[int, int]
"""A file's ``(mtime_ns, size)``: what a row is checked against."""


@dataclass(frozen=True, slots=True)
class IndexedFragment:
    """One fragment's metadata as the index holds it.

    Attributes:
        id: The fragment id.
        path: Vault-relative POSIX path of the file the row was read from.
        mtime_ns: The file's modification time when it was read.
        size: The file's size in bytes when it was read.
        privacy_tier: The fragment's ``privacy_tier``.
        platform: ``source.platform``.
        authored_at: ``authored_at`` as ISO 8601, or ``None``.
        ingested: ``ingested`` as ISO 8601.
        title: The fragment title.
        source_id: ``source.origin_key``, the stable identity of a mutable
            source unit (a journal entry, say), or ``None``.
        classification_method: The ``classification_method`` stamp, or
            ``None`` for an unclassified fragment.
        classified_at: The ``classified_at`` stamp as text, or ``None``.
        content_hash: The freshness hash of the fragment's
            :attr:`~creek.embedding_text.EmbeddingRecipe.TITLE` text, the key
            :mod:`creek.link.embeddings` compares today.
        body_text_hash: The freshness hash of the fragment's
            :attr:`~creek.embedding_text.EmbeddingRecipe.TITLE_AND_BODY`
            text, taken from the body read when the file was parsed (#2206),
            so a pass can tell a stale body-aware vector from a fresh one
            without opening the file. The body itself is never stored.
        frequencies: The primary frequency, then the secondaries, with the
            ``unclassified`` placeholder left out.
        eddies: Eddy ids the fragment belongs to.
        threads: Thread ids the fragment belongs to.
        primary_frequency: ``frequency.primary`` exactly as the model holds
            it, ``unclassified`` included (#2200: the wheel buckets on it).
        declared_tier: The tier a privacy gate reads, failing closed: the
            fragment's ``privacy_tier`` when the file declares one, else
            ``intimate``. The model's own ``privacy_tier`` defaults to
            ``unclassified`` for a file with the key missing, so the two
            columns differ exactly there (#1033, #2200).
        skeleton: JSON of the fragment's bodiless fields a whole-corpus pass
            reads (#2201): what :meth:`as_fragment` validates back into a
            :class:`~creek.models.Fragment`, so the link stages build their
            working set without opening a file.
        phase: ``wavelength.phase``, ``unclassified`` included.
        mode: ``wavelength.mode``, ``unclassified`` included.
        orientation: ``wavelength.orientation``, ``unclassified`` included.
        dosage: ``wavelength.dosage``, ``unclassified`` included.
        voice_register: ``voice.voice_register``, or ``None``.
        own_voice: Whether the file holds the owner's own writing: filed under
            ``01-Fragments``, authored by the owner, no borrowed author, and
            a positive ``voice_weight``. Only such a note may be quoted back.
        written_at: The authored date, else the ingest date, in epoch seconds.
        parent_id: The fragment this one was split from, or ``None``.
    """

    id: str
    path: str
    mtime_ns: int
    size: int
    privacy_tier: str
    platform: str
    authored_at: str | None
    ingested: str
    title: str
    source_id: str | None
    classification_method: str | None
    classified_at: str | None
    content_hash: str
    body_text_hash: str
    frequencies: tuple[str, ...]
    eddies: tuple[str, ...]
    threads: tuple[str, ...]
    primary_frequency: str
    declared_tier: str
    skeleton: str
    phase: str
    mode: str
    orientation: str
    dosage: str
    voice_register: str | None
    own_voice: bool
    written_at: int
    parent_id: str | None

    @property
    def stamp(self) -> Stamp:
        """Return the ``(mtime_ns, size)`` the row was read at."""
        return (self.mtime_ns, self.size)

    def as_params(self) -> tuple[object, ...]:
        """Return the row in the SQL statements' column order, lists as JSON."""
        return (
            self.path,
            self.id,
            self.mtime_ns,
            self.size,
            self.privacy_tier,
            self.platform,
            self.authored_at,
            self.ingested,
            self.title,
            self.source_id,
            self.classification_method,
            self.classified_at,
            self.content_hash,
            self.body_text_hash,
            json.dumps(list(self.frequencies)),
            json.dumps(list(self.eddies)),
            json.dumps(list(self.threads)),
            self.primary_frequency,
            self.declared_tier,
            self.skeleton,
            self.phase,
            self.mode,
            self.orientation,
            self.dosage,
            self.voice_register,
            int(self.own_voice),
            self.written_at,
            self.parent_id,
        )

    def as_fragment(self) -> Fragment:
        """Return the fragment this row was read from, without its body.

        Only :data:`SKELETON_FIELDS` carry the file's values; every other
        field holds the model's default, so the result is for reading those
        fields and never for writing back to the file. The default
        ``wavelength`` and ``voice`` are one frozen instance shared by every
        skeleton (:data:`_SKELETON_DEFAULTS`).

        Returns:
            The validated skeleton fragment.
        """
        return Fragment.model_validate(
            {**json.loads(self.skeleton), **_SKELETON_DEFAULTS}
        )

    @classmethod
    def from_db(cls, record: tuple[object, ...]) -> IndexedFragment:
        """Rebuild a row from one database record in the SQL statements' column order.

        Args:
            record: The selected columns.

        Returns:
            The row.
        """
        (path, fid, mtime_ns, size, tier, platform, authored, ingested) = record[:8]
        (title, source_id, method, classified_at, content_hash) = record[8:13]
        body_text_hash = record[13]
        frequencies, eddies, threads, primary, declared, skeleton = record[14:20]
        phase, mode, orientation, dosage, register = record[20:25]
        own_voice, written_at, parent_id = record[25:28]
        return cls(
            id=str(fid),
            path=str(path),
            mtime_ns=int(str(mtime_ns)),
            size=int(str(size)),
            privacy_tier=str(tier),
            platform=str(platform),
            authored_at=_optional_text(authored),
            ingested=str(ingested),
            title=str(title),
            source_id=_optional_text(source_id),
            classification_method=_optional_text(method),
            classified_at=_optional_text(classified_at),
            content_hash=str(content_hash),
            body_text_hash=str(body_text_hash),
            frequencies=_json_tuple(frequencies),
            eddies=_json_tuple(eddies),
            threads=_json_tuple(threads),
            primary_frequency=str(primary),
            declared_tier=str(declared),
            skeleton=str(skeleton),
            phase=str(phase),
            mode=str(mode),
            orientation=str(orientation),
            dosage=str(dosage),
            voice_register=_optional_text(register),
            own_voice=bool(own_voice),
            written_at=int(str(written_at)),
            parent_id=_optional_text(parent_id),
        )


@dataclass(frozen=True, slots=True)
class _Filter:
    """One :meth:`VaultIndex.iter` query, answerable in SQL and in Python.

    Both spellings exist because a row re-read by the staleness check has to
    be re-tested against the same filter the query applied to its old values.
    """

    privacy_tier: str | None
    platform: str | None
    classification_method: str | Literal[_Unset.ANY] | None
    modified_after_ns: int | None
    subtree: str | None

    def params(self, cursor: str) -> dict[str, object]:
        """Return the named parameters of :data:`_SELECT_PAGE`."""
        any_method = self.classification_method is ANY
        return {
            "tier": self.privacy_tier,
            "platform": self.platform,
            "any_method": any_method,
            "method": None if any_method else self.classification_method,
            "after": self.modified_after_ns,
            "low": None if self.subtree is None else f"{self.subtree}/",
            # ``0`` sorts right after ``/``, so this is "every path under it".
            "high": None if self.subtree is None else f"{self.subtree}0",
            "cursor": cursor,
            "page": ITER_PAGE_SIZE,
        }

    def matches(self, row: IndexedFragment) -> bool:
        """Return whether *row* satisfies the filter, as the SQL would."""
        checks = (
            self.privacy_tier is None or row.privacy_tier == self.privacy_tier,
            self.platform is None or row.platform == self.platform,
            self.classification_method is ANY
            or row.classification_method == self.classification_method,
            self.modified_after_ns is None or row.mtime_ns > self.modified_after_ns,
            self.subtree is None or row.path.startswith(f"{self.subtree}/"),
        )
        return all(checks)


class _Read(NamedTuple):
    """What one file looked like when it was read.

    Attributes:
        relpath: Vault-relative POSIX path.
        stamp: ``(mtime_ns, size)`` taken *before* the read, or ``None`` when
            there was no regular file to read.
        row: The fragment row, or ``None`` when the path holds no indexable
            fragment (gone, unreadable, not a fragment, or escaping).
    """

    relpath: str
    stamp: Stamp | None
    row: IndexedFragment | None


class _Loaded(NamedTuple):
    """One parsed fragment file, held only while its row is built.

    Attributes:
        fragment: The validated fragment.
        metadata: The raw frontmatter.
        body: The body text: hashed into ``body_text_hash``, never stored.
    """

    fragment: Fragment
    metadata: dict[str, object]
    body: str


def _optional_text(value: object) -> str | None:
    """Return *value* as text, keeping ``None``."""
    return None if value is None else str(value)


def _json_tuple(value: object) -> tuple[str, ...]:
    """Decode a JSON list column into a tuple of strings."""
    decoded = json.loads(str(value))
    return tuple(str(item) for item in decoded) if isinstance(decoded, list) else ()


def _stamp_text(value: object) -> str | None:
    """Normalise a frontmatter timestamp stamp to text.

    YAML reads an unquoted ISO timestamp as a ``datetime``, a quoted one as a
    string; both are the same stamp and must index the same way.
    """
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return None


def index_path(vault_path: Path) -> Path:
    """Return the index file of the vault at *vault_path*.

    Args:
        vault_path: Vault root.

    Returns:
        ``<vault>/00-Creek-Meta/index.sqlite3``.
    """
    return vault_path / META_DIRNAME / INDEX_FILENAME


def _stale_marker(db_path: Path) -> Path:
    """Return the marker that makes the next :func:`open_index` refresh."""
    return db_path.with_name(db_path.name + STALE_MARKER_SUFFIX)


def _embedding_hash(fragment: Fragment, body: str, recipe: EmbeddingRecipe) -> str:
    """Return the freshness hash of *fragment*'s embedding text under *recipe*.

    Built from :mod:`creek.embedding_text`, the one definition the link stage
    also calls, so the index and the embeddings pass cannot disagree.
    """
    return embedding_hash(fragment_text(fragment, body, recipe))


def _declared_tier(fragment: Fragment, metadata: dict[str, object]) -> str:
    """Return the tier a privacy gate reads off this file.

    The rule :mod:`creek.vault.tier_reading` holds for this column,
    :func:`creek.classify.privacy_filter.fragment_tier` and
    :func:`creek_mcp.tier_ceiling.frontmatter_tier` alike (#2291).
    ``tests/test_index_backed_routes.py`` pins all three equal.
    """
    if not declares_tier(metadata):
        return undeclared_tier(metadata).value
    return str(fragment.privacy_tier)


def _frequencies(fragment: Fragment) -> tuple[str, ...]:
    """Return primary then secondary frequencies, placeholders dropped."""
    values = (fragment.frequency.primary, *fragment.frequency.secondary)
    return tuple(str(value) for value in values if str(value) != "unclassified")


def _exact_stamp(value: datetime | None) -> str | None:
    """Return text that validates back to *value* with the same ``tzinfo``.

    A naive frontmatter timestamp is anchored to :data:`~creek.time.LA_TZ` by
    the model; written without an offset it is anchored to that same zone
    again, so wall-clock arithmetic across a DST change matches the file's.
    Any other value keeps its offset.
    """
    if value is None:
        return None
    if value.tzinfo is LA_TZ:
        return value.replace(tzinfo=None).isoformat()
    return value.isoformat()


def _skeleton(fragment: Fragment) -> str:
    """Return the JSON of *fragment*'s :data:`SKELETON_FIELDS`."""
    fields = fragment.model_dump(mode="json", include=SKELETON_FIELDS)
    fields["authored_at"] = _exact_stamp(fragment.authored_at)
    fields["ingested"] = _exact_stamp(fragment.ingested)
    return json.dumps(fields, sort_keys=True, ensure_ascii=False)


def _is_own_voice(fragment: Fragment, relpath: str) -> bool:
    """Return whether the file at *relpath* holds the owner's own writing.

    The rule the voice samples and fingerprint use: self-authored, no borrowed
    author, and a positive ``voice_weight``, which an AI draft never has.
    """
    return (
        relpath.startswith(f"{OWN_WRITING_SUBDIR}/")
        and str(fragment.source.author) == Authorship.SELF.value
        and fragment.source.author_slug is None
        and fragment.voice_weight > 0
    )


def _build_row(relpath: str, stamp: Stamp, loaded: _Loaded) -> IndexedFragment:
    """Project one parsed fragment into its index row.

    The body is read only to hash it; the row keeps the hash, never the text.
    """
    fragment, metadata, body = loaded
    authored = fragment.authored_at
    return IndexedFragment(
        id=fragment.id,
        path=relpath,
        mtime_ns=stamp[0],
        size=stamp[1],
        privacy_tier=str(fragment.privacy_tier),
        platform=str(fragment.source.platform),
        authored_at=None if authored is None else authored.isoformat(),
        ingested=fragment.ingested.isoformat(),
        title=fragment.title,
        source_id=fragment.source.origin_key,
        classification_method=_stamp_text(metadata.get("classification_method")),
        classified_at=_stamp_text(metadata.get("classified_at")),
        content_hash=_embedding_hash(fragment, body, EmbeddingRecipe.TITLE),
        body_text_hash=_embedding_hash(fragment, body, EmbeddingRecipe.TITLE_AND_BODY),
        frequencies=_frequencies(fragment),
        eddies=tuple(fragment.eddies),
        threads=tuple(fragment.threads),
        primary_frequency=str(fragment.frequency.primary),
        declared_tier=_declared_tier(fragment, metadata),
        skeleton=_skeleton(fragment),
        phase=str(fragment.wavelength.phase),
        mode=str(fragment.wavelength.mode),
        orientation=str(fragment.wavelength.orientation),
        dosage=str(fragment.wavelength.dosage),
        voice_register=_optional_text(fragment.voice.voice_register),
        own_voice=_is_own_voice(fragment, relpath),
        written_at=int(effective_authored_at(fragment).timestamp()),
        parent_id=fragment.parent_id,
    )


def _file_stamp(path: Path) -> Stamp | None:
    """Return *path*'s ``(mtime_ns, size)``, or ``None`` if it is not a file."""
    try:
        status = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(status.st_mode):
        return None
    return (status.st_mtime_ns, status.st_size)


def _is_indexed_relpath(relpath: str) -> bool:
    """Return whether *relpath* is a ``.md`` file under an indexed subtree."""
    parts = relpath.split("/")
    return len(parts) > 1 and parts[0] in INDEXED_SUBDIRS and relpath.endswith(".md")


def _load_fragment(path: Path) -> _Loaded | None:
    """Parse *path* the way :func:`creek.vault.reader.iter_vault_fragments` does.

    Args:
        path: The file to parse.

    Returns:
        The validated fragment, its raw frontmatter and its body, or ``None``
        for an unreadable file or one that is not a fragment.
    """
    try:
        post = frontmatter.load(str(path))
    except FRONTMATTER_LOAD_ERRORS:
        return None
    metadata = post.metadata.copy()
    fragment = try_validate_fragment(metadata, path)
    if fragment is None:
        return None
    return _Loaded(fragment, metadata, post.content)


def _read_file(vault_path: Path, relpath: str) -> _Read:
    """Stamp, then read, one indexed path.

    The stamp is taken *before* the read, so a file that changes during the
    read is stamped older than what was read and is re-read on next use:
    the safe direction.

    Args:
        vault_path: Vault root.
        relpath: Vault-relative POSIX path under an indexed subtree.

    Returns:
        What the file held.
    """
    path = vault_path / relpath
    stamp = _file_stamp(path)
    if stamp is None:
        return _Read(relpath, None, None)
    loaded = _load_contained(vault_path, relpath)
    if loaded is None:
        return _Read(relpath, stamp, None)
    return _Read(relpath, stamp, _build_row(relpath, stamp, loaded))


def _load_contained(vault_path: Path, relpath: str) -> _Loaded | None:
    """Parse one indexed path, refusing a file that escapes its subtree.

    Args:
        vault_path: Vault root.
        relpath: Vault-relative POSIX path under an indexed subtree.

    Returns:
        The parsed fragment, or ``None`` for an escaping, unreadable or
        non-fragment file.
    """
    path = vault_path / relpath
    root = (vault_path / relpath.split("/", 1)[0]).resolve(strict=False)
    if escaping_child(path, root):
        return None
    return _load_fragment(path)


class IndexedNote(NamedTuple):
    """One opened note: its current row, and the body the index never stores."""

    row: IndexedFragment
    body: str


class FragmentText(NamedTuple):
    """What a fragment's file holds of its embedding text, read on demand.

    Attributes:
        id: The fragment id the file declares.
        title: The title it declares.
        body: The body: the caller hashes or excerpts it and drops it.
    """

    id: str
    title: str
    body: str


def read_fragment_text(vault_path: Path, relpath: str) -> FragmentText | None:
    """Read one fragment's title and body as the index reads them (#2311).

    The same parser, validation and containment rule as a refresh, so a hash
    taken from the result agrees with the row's ``body_text_hash`` for an
    unchanged file. Nothing is stored.

    Args:
        vault_path: Vault root.
        relpath: The row's vault-relative POSIX path.

    Returns:
        The file's id, title and body, or ``None`` when the path is not an
        indexed fragment file any more (gone, escaping, unreadable or not a
        fragment).
    """
    if not _is_indexed_relpath(relpath) or _file_stamp(vault_path / relpath) is None:
        return None
    loaded = _load_contained(vault_path, relpath)
    if loaded is None:
        return None
    return FragmentText(loaded.fragment.id, loaded.fragment.title, loaded.body)


def _connect(db_path: Path, *, create: bool) -> sqlite3.Connection:
    """Open *db_path* with the index's connection settings.

    Args:
        db_path: The index file.
        create: Whether a missing file may be created. Upkeep passes
            ``False``: a vault with no index is indexed by its next open, not
            by whichever writer happens to run first.

    Returns:
        An autocommit connection; callers open their own transactions.

    Raises:
        sqlite3.Error: When the file cannot be opened.
    """
    mode = "rwc" if create else "rw"
    uri = f"file:{pathname2url(str(db_path))}?mode={mode}"
    connection = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS:d}")
        connection.execute("PRAGMA secure_delete = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def _schema_current(connection: sqlite3.Connection) -> bool:
    """Return whether *connection*'s file carries this module's schema."""
    (version,) = connection.execute("PRAGMA user_version").fetchone()
    return bool(version == SCHEMA_VERSION)


def _is_complete(connection: sqlite3.Connection) -> bool:
    """Return whether a full refresh has committed since the last reset."""
    found = connection.execute(
        "SELECT value FROM index_state WHERE key = ?", (_COMPLETE_KEY,)
    ).fetchone()
    return found is not None and found[0] == "1"


def _commit_reads(
    connection: sqlite3.Connection, vault_path: Path, reads: Iterable[_Read]
) -> int:
    """Commit *reads* in one transaction, skipping any the file has outrun.

    Each file is stamped again inside the write transaction. A stamp that
    moved means another writer changed the file after it was read; that
    writer commits its own row after this transaction, so committing this
    older read would overwrite a newer row. It is skipped instead.

    Args:
        connection: An open index connection.
        vault_path: Vault root.
        reads: What was read.

    Returns:
        How many reads were committed.
    """
    committed = 0
    connection.execute("BEGIN IMMEDIATE")
    try:
        for read in reads:
            if _file_stamp(vault_path / read.relpath) != read.stamp:
                continue
            _store(connection, read)
            committed += 1
        _cover_parts(connection)
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    return committed


def _cover_parts(connection: sqlite3.Connection) -> None:
    """Raise each part's row to the tier of the note above it (#2620).

    Runs in the transaction that stored the rows, until nothing changes, so a
    part of a part is covered too. Only ever raises: a row whose own file is
    stricter keeps that.
    """
    raised = 0
    for tier, weaker, above in _COVER_STEPS:
        while True:
            count = connection.execute(
                _COVER.format(weaker=weaker, above=above), {"tier": tier}
            ).rowcount
            if count < 1:
                break
            raised += count
    if raised:
        connection.execute(_COVER_LINKS)


def _store(connection: sqlite3.Connection, read: _Read) -> None:
    """Write one read: a fragment row, a known non-fragment, or nothing.

    A markdown file that is not a fragment (a plain note, an author manifest)
    is remembered by stamp in ``non_fragments`` so :meth:`VaultIndex.refresh`
    does not re-parse it on every walk. A vanished file leaves neither.
    """
    connection.execute("DELETE FROM fragments WHERE path = ?", (read.relpath,))
    connection.execute("DELETE FROM non_fragments WHERE path = ?", (read.relpath,))
    connection.execute("DELETE FROM fragment_links WHERE path = ?", (read.relpath,))
    if read.row is not None:
        connection.execute(_UPSERT, read.row.as_params())
        connection.executemany(_INSERT_LINK, _links_of(read.row))
    elif read.stamp is not None:
        connection.execute(
            "INSERT INTO non_fragments (path, mtime_ns, size) VALUES (?, ?, ?)",
            (read.relpath, *read.stamp),
        )


def link_target(raw: object) -> str | None:
    """Return the page name a ``[[Wiki|link]]`` entry points at.

    The one reading of a fragment's ``threads:`` and ``eddies:`` entries, so a
    page is matched the same way whichever way the link was spelled.

    Args:
        raw: One list entry. A non-string is rejected rather than stringified,
            so ``eddies: [null]`` cannot invent a page named ``None``.

    Returns:
        The bare page name, or ``None`` when the entry names nothing.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2]
    return text.split("|", 1)[0].strip() or None


def link_targets(links: Iterable[object]) -> list[str]:
    """Return the page names *links* point at, once each, in order."""
    named = (link_target(raw) for raw in links)
    return list(dict.fromkeys(target for target in named if target is not None))


def _links_of(row: IndexedFragment) -> list[tuple[object, ...]]:
    """Return *row*'s ``fragment_links`` records, one per thread and eddy."""
    targets = [
        *((LinkKind.THREAD, target) for target in link_targets(row.threads)),
        *((LinkKind.EDDY, target) for target in link_targets(row.eddies)),
    ]
    own = int(row.own_voice)
    return [
        (row.path, kind.value, target, own, row.declared_tier, row.written_at)
        for kind, target in targets
    ]


def _truncate_wal(connection: sqlite3.Connection) -> None:
    """Checkpoint and truncate the WAL so removed rows leave no old frames."""
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _discard_files(db_path: Path) -> None:
    """Remove the index, its SQLite siblings and its stale marker."""
    for path in (
        db_path,
        *(db_path.with_name(db_path.name + suffix) for suffix in _SQLITE_WAL_SUFFIXES),
        _stale_marker(db_path),
    ):
        path.unlink(missing_ok=True)


def _mark_stale(db_path: Path) -> None:
    """Leave the marker that makes the next :func:`open_index` refresh."""
    with contextlib.suppress(OSError):
        _stale_marker(db_path).touch()


class VaultIndex:
    """An open connection to one vault's fragment index.

    Obtain one with :func:`open_index`. Not shareable between threads: each
    thread opens its own, which WAL mode makes cheap and concurrent.

    Args:
        vault_path: Vault root.
        connection: An open connection whose file carries the current schema.
    """

    def __init__(self, vault_path: Path, connection: sqlite3.Connection) -> None:
        """Wrap an already-validated connection."""
        self.vault_path = vault_path
        self._connection = connection

    def __enter__(self) -> Self:
        """Return the index for a ``with`` block."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the connection."""
        self.close()

    def close(self) -> None:
        """Close the connection."""
        self._connection.close()

    def upsert(self, md_file: Path) -> IndexedFragment | None:
        """Re-read *md_file* and store what it now holds.

        Args:
            md_file: A file under the vault, as walked (not resolved).

        Returns:
            The stored row, or ``None`` when the path holds no indexable
            fragment (any row it had is removed).
        """
        relpath = _relpath_in(self.vault_path, md_file)
        if relpath is None:
            return None
        read = _read_file(self.vault_path, relpath)
        _commit_reads(self._connection, self.vault_path, (read,))
        return self._stored(read.row)

    def _stored(self, row: IndexedFragment | None) -> IndexedFragment | None:
        """Return *row* as kept: a note above can make it stricter than its file."""
        if row is None:
            return None
        record = self._connection.execute(_SELECT_BY_PATH, (row.path,)).fetchone()
        return row if record is None else IndexedFragment.from_db(record)

    def delete(self, fragment_id: str) -> int:
        """Remove every row carrying *fragment_id*, whatever its file says.

        Args:
            fragment_id: The id to forget.

        Returns:
            How many rows were removed.
        """
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            self._connection.execute(_DELETE_LINKS_OF_ID, (fragment_id,))
            cursor = self._connection.execute(
                "DELETE FROM fragments WHERE id = ?", (fragment_id,)
            )
            self._connection.execute("COMMIT")
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        if cursor.rowcount:
            _truncate_wal(self._connection)
        return int(cursor.rowcount)

    def get(self, fragment_id: str) -> IndexedFragment | None:
        """Return the row for *fragment_id*, checked against its file.

        Args:
            fragment_id: The id to look up.

        Returns:
            The first (by path) fresh row carrying the id, or ``None``.
        """
        records = self._connection.execute(_SELECT_BY_ID, (fragment_id,)).fetchall()
        for record in records:
            row = self._fresh(IndexedFragment.from_db(record))
            if row is not None and row.id == fragment_id:
                return row
        return None

    def find(self, fragment_id: str) -> list[IndexedFragment]:
        """Return every fresh row carrying *fragment_id*, in path order.

        Unlike :meth:`get`, every copy is returned: a privacy gate ranks the
        strictest of them, so a duplicate cannot launder a stricter tier.

        Args:
            fragment_id: The id to look up.

        Returns:
            The rows, each checked against its file.
        """
        records = self._connection.execute(_SELECT_BY_ID, (fragment_id,)).fetchall()
        return self._fresh_rows(records, lambda row: row.id == fragment_id)

    def with_source(self, origin_key: str) -> list[IndexedFragment]:
        """Return every fresh row whose ``source.origin_key`` is *origin_key*.

        Args:
            origin_key: The stable identity of a mutable source unit.

        Returns:
            The rows, in path order, each checked against its file.
        """
        records = self._connection.execute(_SELECT_BY_SOURCE, (origin_key,)).fetchall()
        return self._fresh_rows(records, lambda row: row.source_id == origin_key)

    def at(self, relpath: str) -> IndexedFragment | None:
        """Return the fresh row of the file at *relpath*, reading it if unknown.

        A path the index holds no row for (a file written outside Creek and
        not yet refreshed, say) is read and stored here, so the answer is
        always what the file holds now.

        Args:
            relpath: Vault-relative POSIX path under an indexed subtree.

        Returns:
            The row, or ``None`` when the path holds no indexable fragment.
        """
        if not _is_indexed_relpath(relpath):
            return None
        record = self._connection.execute(_SELECT_BY_PATH, (relpath,)).fetchone()
        if record is not None:
            return self._fresh(IndexedFragment.from_db(record))
        return self.upsert(self.vault_path / relpath)

    def has_placed_writing(self) -> bool:
        """Return whether any of the owner's own notes has a frequency.

        One probe of an index: every frequency code sorts below the
        ``unclassified`` placeholder.
        """
        found = self._connection.execute(_SELECT_ANY_PLACED).fetchone()
        return found is not None

    def own_in_cell(
        self, frequency: str, phase: str, dosage: str, tier: str, *, limit: int
    ) -> list[IndexedFragment]:
        """Return the newest own notes at one frequency, phase and dosage.

        Read straight off the ``own_by_cell`` index, so the cost depends on
        *limit* and not on the vault's size. **Not** checked against the
        files: open the ones you mean to use with :meth:`read_note`.

        Args:
            frequency: The primary frequency.
            phase: The wavelength phase.
            dosage: The wavelength dosage.
            tier: The one ``declared_tier`` to look in.
            limit: Most rows to return.

        Returns:
            Matching rows, newest first.
        """
        records = self._connection.execute(
            _SELECT_OWN_CELL, (frequency, phase, dosage, tier, limit)
        )
        return [IndexedFragment.from_db(record) for record in records]

    def own_linked(
        self, kind: LinkKind, target: str, tier: str, *, limit: int
    ) -> list[IndexedFragment]:
        """Return the newest own notes in one thread or eddy.

        The same bounded, unchecked read as :meth:`own_in_cell`.

        Args:
            kind: Whether *target* is a thread or an eddy.
            target: The page name, as :func:`link_target` reads it.
            tier: The one ``declared_tier`` to look in.
            limit: Most rows to return.

        Returns:
            Matching rows, newest first.
        """
        paths = self._connection.execute(
            _SELECT_OWN_LINKED, (kind.value, target, tier, limit)
        ).fetchall()
        records = (
            self._connection.execute(_SELECT_BY_PATH, path).fetchone() for path in paths
        )
        return [IndexedFragment.from_db(record) for record in records if record]

    def members(self, kind: LinkKind, target: str) -> list[IndexedFragment]:
        """Return every fresh row linking to one thread or eddy, in path order.

        Every author and every tier: a compiled page is admitted only when all
        of its members are, so the caller has to see the ones it may not use.

        Args:
            kind: Whether *target* is a thread or an eddy.
            target: The page name, as :func:`link_target` reads it.

        Returns:
            The rows, each checked against its file and still linking there.
        """
        paths = self._connection.execute(
            _SELECT_LINKED, (kind.value, target)
        ).fetchall()
        records = [
            record
            for path in paths
            if (record := self._connection.execute(_SELECT_BY_PATH, path).fetchone())
        ]

        def still_links(row: IndexedFragment) -> bool:
            links = row.threads if kind is LinkKind.THREAD else row.eddies
            return target in link_targets(links)

        return self._fresh_rows(records, still_links)

    def read_note(self, relpath: str) -> IndexedNote | None:
        """Open one note and return what its file says now, storing any change.

        Exactly one file is opened, whether or not the row was stale.

        Args:
            relpath: A row's vault-relative POSIX path.

        Returns:
            The current row and body, or ``None`` when the path no longer
            holds an indexable fragment.
        """
        stamp = _file_stamp(self.vault_path / relpath)
        loaded = None if stamp is None else _load_contained(self.vault_path, relpath)
        note = (
            None
            if stamp is None or loaded is None
            else IndexedNote(_build_row(relpath, stamp, loaded), loaded.body)
        )
        record = self._connection.execute(_SELECT_BY_PATH, (relpath,)).fetchone()
        stored = None if record is None else IndexedFragment.from_db(record).stamp
        if stored != stamp:
            read = _Read(relpath, stamp, None if note is None else note.row)
            _commit_reads(self._connection, self.vault_path, (read,))
        return note

    def non_fragment_paths(self, subtree: str) -> list[str]:
        """Return the known markdown files under *subtree* that are not fragments.

        Plain notes, unreadable files and schema-invalid ones: everything a
        raw front-matter scan reads that the fragment rows leave out. Current
        as of the last :meth:`refresh`.

        Args:
            subtree: A corpus subtree such as ``01-Fragments``.

        Returns:
            Vault-relative POSIX paths, in path order.
        """
        records = self._connection.execute(
            "SELECT path FROM non_fragments WHERE path >= ? AND path < ? ORDER BY path",
            (f"{subtree}/", f"{subtree}0"),
        ).fetchall()
        return [str(record[0]) for record in records]

    def _fresh_rows(
        self,
        records: list[tuple[object, ...]],
        keep: Callable[[IndexedFragment], bool],
    ) -> list[IndexedFragment]:
        """Return the fresh rows of *records* that still satisfy *keep*."""
        fresh = (self._fresh(IndexedFragment.from_db(record)) for record in records)
        return [row for row in fresh if row is not None and keep(row)]

    def iter(
        self,
        *,
        privacy_tier: str | None = None,
        platform: str | None = None,
        classification_method: str | Literal[_Unset.ANY] | None = ANY,
        modified_after_ns: int | None = None,
        subtree: str | None = None,
    ) -> Iterator[IndexedFragment]:
        """Yield fresh rows matching every given filter, in path order.

        Each row is checked against its file before it is yielded, and a row
        re-read from a changed file is re-tested against the filter. A file
        whose *new* values would newly match, or a file created outside
        Creek, is found by :meth:`refresh`, not here.

        Args:
            privacy_tier: Only rows at this tier.
            platform: Only rows from this source platform.
            classification_method: Only rows with this stamp; ``None`` means
                unclassified. The default, :data:`ANY`, does not filter.
            modified_after_ns: Only rows whose file ``mtime_ns`` is newer
                than this watermark.
            subtree: Only rows under this corpus subtree (``01-Fragments``).

        Yields:
            Matching rows.
        """
        query = _Filter(
            privacy_tier, platform, classification_method, modified_after_ns, subtree
        )
        cursor = ""
        while True:
            records = self._connection.execute(
                _SELECT_PAGE, query.params(cursor)
            ).fetchall()
            for record in records:
                row = self._fresh(IndexedFragment.from_db(record))
                if row is not None and query.matches(row):
                    yield row
            if len(records) < ITER_PAGE_SIZE:
                return
            cursor = str(records[-1][0])

    def refresh(self) -> int:
        """Bring every row in line with the folder by a ``stat``-only walk.

        Re-reads every file whose stamp differs from its row (or that has no
        row), and drops rows whose file is gone. A file whose stamp matches
        is not opened. Marks the index complete once the walk commits.

        Returns:
            How many rows were written or removed.
        """
        stamps = {
            str(path): (int(mtime), int(size))
            for path, mtime, size in self._connection.execute(
                "SELECT path, mtime_ns, size FROM fragments "
                "UNION ALL SELECT path, mtime_ns, size FROM non_fragments"
            )
        }
        changed = 0
        batch: list[_Read] = []
        for relpath in _walk_corpus(self.vault_path):
            known = stamps.pop(relpath, None)
            if known is not None and _file_stamp(self.vault_path / relpath) == known:
                continue
            batch.append(_read_file(self.vault_path, relpath))
            if len(batch) >= COMMIT_BATCH_SIZE:
                changed += _commit_reads(self._connection, self.vault_path, batch)
                batch = []
        gone = [_Read(relpath, None, None) for relpath in stamps]
        changed += _commit_reads(self._connection, self.vault_path, [*batch, *gone])
        self._connection.execute(
            "INSERT OR REPLACE INTO index_state (key, value) VALUES (?, '1')",
            (_COMPLETE_KEY,),
        )
        if gone:
            _truncate_wal(self._connection)
        return changed

    def _fresh(self, row: IndexedFragment) -> IndexedFragment | None:
        """Return *row* if its file still agrees, else what the file holds now."""
        if _file_stamp(self.vault_path / row.path) == row.stamp:
            return row
        read = _read_file(self.vault_path, row.path)
        _commit_reads(self._connection, self.vault_path, (read,))
        if read.row is None:
            _truncate_wal(self._connection)
        return self._stored(read.row)

    def tiers(self) -> dict[str, str]:
        """Return the declared tier of every fragment by id, the strictest of copies.

        Returns:
            What the rows say, so call :meth:`refresh` first.
        """
        found: dict[str, str] = {}
        for fragment_id, tier in self._connection.execute(
            "SELECT id, declared_tier FROM fragments"
        ):
            held = found.setdefault(str(fragment_id), str(tier))
            found[str(fragment_id)] = as_private_as(held, tier) or held
        return found

    def parents(self) -> dict[str, str]:
        """Return the note above each part, by the part's id.

        Returns:
            What the rows say, so call :meth:`refresh` first.
        """
        rows = self._connection.execute(
            "SELECT id, parent_id FROM fragments WHERE parent_id IS NOT NULL"
        )
        return {str(part): str(note) for part, note in rows}


def _walk_corpus(vault_path: Path) -> Iterator[str]:
    """Yield the vault-relative path of every walkable ``.md`` in the corpus.

    The walk :func:`creek.vault.reader.iter_vault_fragments` does, per
    subtree: sorted, and skipping a leaf symlinked out of its subtree.
    """
    for subdir in INDEXED_SUBDIRS:
        root = vault_path / subdir
        if not root.is_dir():
            continue
        resolved_root = root.resolve(strict=False)
        for md_file in sorted(root.rglob("*.md")):
            if not escaping_child(md_file, resolved_root):
                yield md_file.relative_to(vault_path).as_posix()


def _relpath_in(vault_path: Path, md_file: Path) -> str | None:
    """Return *md_file*'s indexed vault-relative path, or ``None``."""
    try:
        relpath = md_file.relative_to(vault_path).as_posix()
    except ValueError:
        return None
    return relpath if _is_indexed_relpath(relpath) else None


def _reset(connection: sqlite3.Connection) -> None:
    """Replace whatever *connection*'s file holds with the current schema.

    Re-checked inside the write transaction, so two openers that both saw an
    old version reset the file once between them.
    """
    connection.execute("BEGIN IMMEDIATE")
    try:
        if not _schema_current(connection):
            connection.execute("DROP TABLE IF EXISTS fragments")
            connection.execute("DROP TABLE IF EXISTS index_state")
            connection.execute("DROP TABLE IF EXISTS non_fragments")
            connection.execute("DROP TABLE IF EXISTS fragment_links")
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION:d}")
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


def _open_current(db_path: Path) -> sqlite3.Connection:
    """Open *db_path*, resetting it to the current schema if it is not.

    Raises:
        sqlite3.DatabaseError: When the file is not a usable database.
    """
    connection = _connect(db_path, create=True)
    try:
        if not _schema_current(connection):
            _reset(connection)
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def _open_or_discard(db_path: Path) -> sqlite3.Connection:
    """Open the index, discarding and recreating it if it is unreadable.

    The discard is the one step SQLite cannot serialise for us, so it runs
    under the index lock and re-tries the open first: another opener may
    already have replaced the corrupt file.
    """
    try:
        return _open_current(db_path)
    except sqlite3.DatabaseError:
        logger.warning("The fragment index was unreadable; rebuilding it")
    lock = db_path.parent / INDEX_LOCK_RELPATH
    with vault_lock(lock):
        try:
            return _open_current(db_path)
        except sqlite3.DatabaseError:
            _discard_files(db_path)
        return _open_current(db_path)


def open_index(vault_path: Path) -> VaultIndex:
    """Open the vault's fragment index, rebuilding it whenever it cannot be trusted.

    Open-or-rebuild: a missing file, another schema version, an unreadable
    file, a refresh a crash interrupted, or a failed upkeep write (the stale
    marker) all end in a refresh from the markdown. None is an error to the
    caller. The same code serves the CLI and a self-hosted or managed vault.

    Args:
        vault_path: Vault root; its ``00-Creek-Meta/`` is created if absent.

    Returns:
        An open index. Close it, or use it as a context manager.
    """
    db_path = index_path(vault_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = _open_or_discard(db_path)
    index = VaultIndex(vault_path, connection)
    marker = _stale_marker(db_path)
    try:
        if marker.exists() or not _is_complete(connection):
            marker.unlink(missing_ok=True)
            index.refresh()
    except BaseException:
        index.close()
        raise
    return index


def open_ready_index(vault_path: Path) -> VaultIndex | None:
    """Open the vault's index only if it can answer right now.

    For a caller with someone waiting. :func:`open_index` rebuilds an index it
    cannot trust, which takes as long as the vault is large; this one reports
    that instead, and changes nothing.

    Args:
        vault_path: Vault root.

    Returns:
        An open index, or ``None`` when it is missing, from another schema
        version, unfinished or marked stale.

    Raises:
        sqlite3.Error: When the file is there and cannot be read.
    """
    db_path = index_path(vault_path)
    if not db_path.is_file() or _stale_marker(db_path).exists():
        return None
    connection = _connect(db_path, create=False)
    try:
        connection.execute(f"PRAGMA busy_timeout = {READY_BUSY_TIMEOUT_MS:d}")
        ready = _schema_current(connection) and _is_complete(connection)
    except sqlite3.Error:
        connection.close()
        raise
    if not ready:
        connection.close()
        return None
    return VaultIndex(vault_path, connection)


def _locate(md_file: Path) -> tuple[Path, str] | None:
    """Find the vault whose index covers *md_file*, and its relative path.

    Walks up from the file to the nearest corpus subtree whose parent holds an
    index. ``None`` when the file is outside the corpus or its vault has no
    index yet, which upkeep then leaves to the next :func:`open_index`.
    """
    for ancestor in md_file.parents:
        if ancestor.name not in INDEXED_SUBDIRS:
            continue
        vault_path = ancestor.parent
        if index_path(vault_path).is_file():
            relpath = _relpath_in(vault_path, md_file)
            return None if relpath is None else (vault_path, relpath)
    return None


def _upkeep(md_file: Path, *, scrub: bool = False) -> None:
    """Re-read *md_file* into its vault's index, never raising.

    Args:
        md_file: A file that was just written, rewritten, moved or removed.
        scrub: Truncate the WAL after the write even when a row was kept, so
            the replaced values survive in no file (see
            :func:`index_fragment_scrubbed`).
    """
    located = _locate(md_file)
    if located is None:
        return
    vault_path, relpath = located
    try:
        _upkeep_at(vault_path, relpath, scrub=scrub)
    except sqlite3.Error as exc:
        _upkeep_failed(index_path(vault_path), exc)


def _upkeep_at(vault_path: Path, relpath: str, *, scrub: bool) -> None:
    """Commit one fresh read of *relpath* to an existing, current index.

    A removed row always truncates the WAL; *scrub* does so for a kept one.

    Raises:
        sqlite3.Error: When the index cannot be opened or written.
    """
    with contextlib.closing(
        _connect(index_path(vault_path), create=False)
    ) as connection:
        if not _schema_current(connection):
            return
        read = _read_file(vault_path, relpath)
        _commit_reads(connection, vault_path, (read,))
        if scrub or read.row is None:
            _truncate_wal(connection)


def _upkeep_failed(db_path: Path, exc: sqlite3.Error) -> None:
    """Log an upkeep failure without content and mark the index stale."""
    logger.warning(
        "Fragment index upkeep failed (%s); it will refresh on next open",
        type(exc).__name__,
    )
    _mark_stale(db_path)


def index_fragment_written(md_file: Path) -> None:
    """Bring the index in line with a fragment file that was just written.

    Call it in the same locked section as the write, after the file is on
    disk: a create, an in-place rewrite, or the destination of a move. A path
    outside the corpus, or a vault with no index yet, is a no-op. Never
    raises: the file is the truth and has already changed.

    Args:
        md_file: The file as written (vault path joined, not resolved).
    """
    _upkeep(md_file)


def index_fragment_removed(md_file: Path) -> None:
    """Drop the row of a fragment file that was just deleted or moved away.

    The row is removed only if the path really holds no fragment now, so a
    call racing a re-create cannot delete a live row. Never raises.

    Args:
        md_file: The path the file was removed from.
    """
    _upkeep(md_file)


def index_fragment_scrubbed(md_file: Path) -> None:
    """Bring the index in line with a rewrite that removed the writer's words.

    :func:`index_fragment_written` plus a WAL checkpoint and truncate. With
    ``secure_delete`` on, replacing a row zeroes the old cell in the database
    file, but the WAL still holds the page image from before the change until
    a checkpoint. A redaction, an erasure scrub or a migration that rewrites
    identifying text calls this one, so the replaced title or key survives in
    neither ``index.sqlite3`` nor ``index.sqlite3-wal``. Never raises.

    Args:
        md_file: The file as rewritten (vault path joined, not resolved).
    """
    _upkeep(md_file, scrub=True)
