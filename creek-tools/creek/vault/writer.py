"""Vault writer — write markdown files with YAML frontmatter to vault folders.

This module provides the ``VaultWriter`` class, which serialises Creek
ontological primitives (Fragment, Thread, Eddy, Praxis, Decision) as
Obsidian-compatible markdown files with YAML frontmatter. It handles:

- Mapping each primitive to the correct vault subfolder
- Sanitising titles into safe filenames
- Detecting duplicates (by ID) via a per-directory ``.id-index.jsonl``
  index — O(1) per write rather than rescanning the directory each time
- Atomic file creation via ``O_CREAT | O_EXCL`` with counter-suffix
  retry, so concurrent writers cannot clobber each other's files
- Appending provenance entries to the processing log under a process
  lock so concurrent writers do not lose entries
"""

from __future__ import annotations

import contextlib
import difflib
import json
import logging
import os
import re
import threading
from datetime import UTC, date, datetime, time
from typing import TYPE_CHECKING, Final, NamedTuple

import frontmatter

from creek._fsio import atomic_write_text, create_exclusive, write_all
from creek._fslock import vault_lock
from creek.audit import AuditLog
from creek.models import (
    Authorship,
    DecisionStatus,
    Eddy,
    PraxisType,
    PrivacyTier,
    SourcePlatform,
    Thread,
)
from creek.time import LA_TZ, ensure_aware
from creek.vault.authors import (
    OTHER_AUTHORS_DIR,
    load_author_manifest_or_default,
)
from creek.vault.dataview import notes_naming_this_page
from creek.vault.index import index_fragment_removed, index_fragment_written
from creek.vault.links import ARCHIVE_RELPARTS, link_safe_name, read_header_meta
from creek.vault.page_digest import is_untouched, stamp
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, load_post_or_raise
from creek.vault.tier_reading import DEFAULT_TIER, as_private_as

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from pydantic import BaseModel

    from creek.models import (
        AuthorManifest,
        Decision,
        Fragment,
        Praxis,
    )

# Vault-relative roots this writer routes models into. Every destination is
# assembled from one of these names rather than an inline string literal so
# the scaffold drift guard (tests/test_vault_structure.py) can *derive* the
# directories ``creek init`` has to ship. Retyping a destination anywhere is
# how the scaffold and the writer drifted apart in the first place (#1025).
_META_RELPART: str = "00-Creek-Meta"
_PROCESSING_LOG_RELPARTS: tuple[str, str] = (_META_RELPART, "Processing-Log")
_FRAGMENTS_RELPART: str = "01-Fragments"
_THREADS_RELPART: str = "02-Threads"
_EDDIES_RELPART: str = "03-Eddies"
_PRAXIS_RELPART: str = "04-Praxis"
_DECISIONS_RELPART: str = "08-Decisions"

# Map source platform -> 01-Fragments subfolder.
# This mapping must remain *total* across SourcePlatform — every enum
# value has an entry. The totality is enforced by a unit test in
# tests/test_vault_writer.py so missing entries fail loudly rather than
# silently routing fragments to ``Unsorted/``.
_PLATFORM_SUBFOLDER: dict[str, str] = {
    SourcePlatform.CLAUDE: "Conversations",
    SourcePlatform.CHATGPT: "Conversations",
    SourcePlatform.DISCORD: "Messages",
    SourcePlatform.EMAIL: "Messages",
    SourcePlatform.ESSAY: "Writing",
    SourcePlatform.SUBSTACK: "Writing/Substack",
    SourcePlatform.JOURNAL: "Journal",
    SourcePlatform.CODE: "Technical",
    SourcePlatform.MARKDOWN: "Notes",
    SourcePlatform.DOCUMENT: "Documents",
    SourcePlatform.SPREADSHEET: "Data",
    SourcePlatform.PRESENTATION: "Decks",
    SourcePlatform.IMAGE_OCR: "Images",
    SourcePlatform.OTHER: "Unsorted",
}

# Destination for soft-tombed fragments whose source unit has vanished (#674).
_ORPHANED_RELPARTS: tuple[str, ...] = ("10-Liminal", "Orphaned")

# Frontmatter key holding the serialised ``Fragment.voice_proxy_eligible``
# computed field (BUG-009). It is derived from ``privacy_tier`` +
# ``source.author``, so any code path that rewrites the tier on disk owes this
# key a refresh or the snapshot goes stale (#922).
_VOICE_PROXY_ELIGIBLE_KEY: str = "voice_proxy_eligible"

# Map an AuthorManifest.author_kind -> the fragment's Authorship axis (#470).
# Any unrecognised kind (the manifest already fails closed to ``human_source``)
# resolves to OTHER via ``.get(..., Authorship.OTHER)`` at the call site.
_AUTHOR_KIND_TO_AUTHORSHIP: dict[str, Authorship] = {
    "ai_as_user": Authorship.AI,
    "collaborator": Authorship.COLLABORATIVE,
    "human_source": Authorship.OTHER,
}

# Map praxis type -> 04-Praxis subfolder
_PRAXIS_SUBFOLDER: dict[str, str] = {
    PraxisType.HABIT: "Daily",
    PraxisType.PRACTICE: "Daily",
    PraxisType.FRAMEWORK: "Seasonal",
    PraxisType.COMMITMENT: "Seasonal",
    PraxisType.INSIGHT: "Situational",
}

PRAXIS_DERIVED_BY_KEY: str = "derived_by"
"""Praxis-page frontmatter key naming what derived the page (#2183).

:func:`creek.classify.praxis_writer.write_praxis_pages` stamps it on every
page it writes; :mod:`creek_mcp.praxis_pages` reads a page without the exact
model stamp as keyword-derived.
"""


def platform_folder(platform: str) -> str:
    """Return the folder under ``01-Fragments`` a platform's notes are filed in.

    Args:
        platform: A :class:`~creek.models.SourcePlatform` value.

    Returns:
        The folder's name, with its parent for a nested one.
    """
    return _PLATFORM_SUBFOLDER[platform]


def praxis_subfolder(praxis_type: str) -> str:
    """Return the ``04-Praxis`` subfolder a praxis type files under.

    Args:
        praxis_type: A :class:`~creek.models.PraxisType` value.

    Returns:
        ``Daily``, ``Seasonal`` or ``Situational``; an unknown type files
        under ``Situational``.
    """
    return _PRAXIS_SUBFOLDER.get(praxis_type, "Situational")


# Decision statuses that are considered "active" (go to Active/)
_ACTIVE_DECISION_SUBFOLDER: str = "Active"
_ARCHIVED_DECISION_SUBFOLDER: str = "Archive"

_MAX_FILENAME_LENGTH = 80
"""Maximum character length for sanitised filename components."""

_MAX_PAGE_NAME: Final[int] = 120
"""Longest name of a thread or eddy page. Every title Creek gives one is shorter."""

_ACTIVE_DECISION_STATUSES: set[str] = {
    DecisionStatus.SENSING,
    DecisionStatus.DELIBERATING,
    DecisionStatus.COMMITTING,
}

logger = logging.getLogger(__name__)


_MAX_FILENAME_COLLISION_RETRIES = 10_000
"""Cap on counter-suffix retries inside :meth:`VaultWriter._atomic_create`.

10 000 leaves headroom for any realistic title-collision burst while
still giving up before an infinite loop hides a bug (e.g. a directory
that became read-only mid-write).
"""

INDEX_FILENAME = ".id-index.jsonl"
"""Per-directory append-only index file mapping ``id`` -> filename.

JSONL format (one JSON object per line, ``{"id": ..., "filename": ...}``)
keeps each write O(1) — appends never touch existing entries — so a
directory of 10 000 fragments does not produce O(N²) total work.
"""

_NO_INDEX_FILE = -1
"""Cursor value meaning "*this directory has no index file*" (#1603).

Negative so it can never be confused with a real byte size, which lets
one equality test decide "nothing changed" for a present index and an
absent one alike — and so an empty directory keeps the "no ids here"
memo #1332 introduced instead of re-globbing on every lookup.
"""

INDEX_LOCK_FILENAME = ".id-index.lock"
"""Per-directory advisory lock guarding the check-then-act around the index.

Scoped to *one fragment directory* on purpose (#1603). The thing that
needed serialising is the "is this id already here? no — create it"
window in :meth:`VaultWriter._write_model`, and that window is only ever
contended by two writers aiming at the same directory. A vault-wide lock
would additionally make a bulk ``creek ingest`` block a ``/v1`` journal
save that shares nothing with it; measured, journal-vs-Drive writes into
one shared directory produced zero anomalies in 25 overlapping runs, so
serialising unrelated routes would buy nothing and cost throughput.

It is deliberately a key no connector holds.
:func:`creek._fslock.vault_lock` fronts ``flock`` with a plain
:class:`threading.Lock` and is therefore **not reentrant**;
``creek.ingest.drive_intake`` already holds ``gdrive.lock`` across its whole
download-and-ingest window, so a fragment-write lock named after the
ledger would self-deadlock every sync for the full timeout and then
refuse it.

**What it costs, measured.** One uncontended acquire-and-release is
~0.09 ms (20 000 cycles in 1.88 s on the reference machine), against
~1.0-1.3 ms of existing work per ingested unit (2 000 units in
1.98-2.33 s; 4 000 in 5.31 s) — inside the run-to-run variance of a
loaded box. The wait is
:data:`creek._fslock.DEFAULT_LOCK_TIMEOUT_SECONDS` (10 s), comfortably
under the ``/v1`` request budget of 30 s
(:data:`creek_mcp.httpapi.middleware.limits.DEFAULT_TIMEOUT_SECONDS`),
and it is scoped to a *single write* rather than to a whole run, so a
bulk ingest can never hold it long enough to refuse a journal save.

**What it does not serialise**, deliberately: writes into different
fragment directories; a Drive sync against a journal save (measured
0/25 anomalous with no lock at all, because the two load different
ledger files and never share a ``source_key``); and unledgered archive
ingests of different content.
"""

PROVENANCE_FILENAME = "provenance.jsonl"
"""Append-only provenance log filename under ``00-Creek-Meta/Processing-Log/``.

Backed by :class:`creek.audit.AuditLog` (sha256 hash chain + flock +
fsync) per Batch C; the JSONL shape keeps each append O(1) and the
chain detects post-hoc tampering via :meth:`AuditLog.verify`.
"""

LEGACY_PROVENANCE_FILENAME = "provenance.json"
"""Pre-Batch-C/E provenance filename. Migrated on VaultWriter construction."""

_PIPE_BUF_BYTES = 4096
"""Conservative upper bound on a single ``O_APPEND`` ``write(2)``.

POSIX's ``PIPE_BUF`` atomicity guarantee technically applies only to
pipes and FIFOs. For **regular files** on Linux local filesystems
(ext4, xfs, btrfs, …), the kernel's VFS write lock causes a single
``write(2)`` to land as one contiguous chunk regardless of size — but
that is a Linux implementation detail, not a portable POSIX contract.
Network filesystems (NFS) and non-Linux platforms may split larger
writes between concurrent appenders.

This module bounds its append-mode writers at ``PIPE_BUF`` (4 096
bytes on Linux; 512 bytes on some BSDs) so the same code is safe
across the platforms this project supports without relying on the
Linux-specific VFS behaviour. A JSON line of
``{id, type, path, written_at}`` is well under that limit in
practice, but an unusually long fragment ID or path would push past
it; the producers in this module assert their encoded line size
against ``_PIPE_BUF_BYTES`` so a regression surfaces loudly rather
than silently risking interleaved writes.
"""


def _read_legacy_provenance_entries(
    legacy_path: Path,
) -> tuple[list[dict[str, object]], str]:
    """Return (entries, status) for the legacy provenance log.

    ``status`` is one of:

    * ``"ok"`` — file parsed cleanly (entries may still be empty if the
      file held an empty array).
    * ``"read_failed"`` — :class:`OSError` while reading the file.
    * ``"parse_failed"`` — file existed but did not parse as JSON or
      did not contain a list.

    The status is stamped on the migration marker so an operator
    inspecting the audit log can distinguish a clean migration of an
    empty legacy file from a transient I/O error that lost data.
    """
    try:
        raw = legacy_path.read_text(encoding="utf-8")
    except OSError:
        logger.warning("Could not read legacy provenance log %s", legacy_path)
        return [], "read_failed"
    if not raw.strip():
        return [], "ok"
    try:  # noqa: TRY101  # Separate failure modes: file IO vs JSON parsing each return distinct status strings.
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning(
            "Legacy provenance log %s is not valid JSON; skipping migration",
            legacy_path,
        )
        return [], "parse_failed"
    if not isinstance(data, list):
        return [], "parse_failed"
    return [item for item in data if isinstance(item, dict)], "ok"


def _provenance_migration_marker(
    legacy_path: Path,
    migrated_count: int,
    status: str,
) -> dict[str, object]:
    """Build the migration marker entry recorded in the new chain.

    Timestamp is UTC-stamped to match every other audit log entry in
    the system; a naive ``datetime.now()`` would produce a local-time
    string that would not be comparable to the ``timestamp`` fields in
    the surrounding compliance entries.
    """
    return {
        "id": "_migration_",
        "type": "provenance.migration",
        "path": str(legacy_path),
        "written_at": datetime.now(tz=UTC).isoformat(),
        "migrated_entries": migrated_count,
        "migration_status": status,
    }


def _migrate_legacy_provenance(
    legacy_path: Path,
    new_log: AuditLog,
) -> None:
    """One-shot migration of pre-Batch-C ``provenance.json`` array.

    Older vaults shipped a JSON-array log at ``provenance.json``;
    Batch C switched to JSONL via :class:`AuditLog` so the log is
    chained, append-only, and crash-safe. We replay every legacy
    entry into the new chain in original order, append a marker
    line so the migration is auditable, and unlink the legacy
    file. If the new log is already populated we leave the legacy
    file alone so a partially-migrated state can be resolved by
    inspection.

    Defensively strips any caller-supplied ``prev_hash`` field from
    legacy entries before append — :meth:`AuditLog.append` rejects
    payloads that try to forge the chain key, and we want migration
    of older logs to be tolerant rather than blow up at startup.
    """
    if not legacy_path.exists():
        return
    if new_log.path.exists() and new_log.path.stat().st_size > 0:
        # JSONL already populated AND legacy still on disk: a previous
        # attempt wrote some entries then crashed before unlinking, or
        # an operator copied the legacy file back in. Either way the
        # state is half-migrated and silently doing nothing would let
        # the inconsistency drift indefinitely. Surface it explicitly
        # so an operator inspecting logs notices.
        logger.warning(
            "Provenance migration: %s exists and %s also exists with content; "
            "skipping migration. Inspect both files and remove %s by hand once "
            "you have confirmed every legacy entry is in the new log.",
            legacy_path,
            new_log.path,
            legacy_path,
        )
        return
    legacy_entries, status = _read_legacy_provenance_entries(legacy_path)
    try:
        for entry in legacy_entries:
            sanitised = {k: v for k, v in entry.items() if k != "prev_hash"}
            new_log.append(sanitised)
        new_log.append(
            _provenance_migration_marker(legacy_path, len(legacy_entries), status),
        )
    except OSError:
        # Mid-migration failure (disk full, permission flip). The new
        # log now has partial content so the size guard above will
        # short-circuit subsequent attempts; the legacy file is left
        # in place deliberately so no entries are lost. Warn loudly so
        # the operator can resolve it before the next run silently
        # treats the partial state as "already migrated".
        logger.exception(
            "Provenance migration of %s into %s failed mid-write; legacy file "
            "left intact for manual reconciliation.",
            legacy_path,
            new_log.path,
        )
        raise
    legacy_path.unlink(missing_ok=True)


def _sanitize_title(title: str) -> str:
    """Sanitise a title string into a safe filename component.

    Removes non-word, non-space, non-hyphen characters and truncates
    the result to 80 characters.

    Args:
        title: The raw title string.

    Returns:
        A sanitised string suitable for use in a filename.
    """
    # \w includes unicode word chars — intentional for international content
    cleaned = re.sub(r"[^\w\s-]", "", title)
    cleaned = cleaned.strip().replace(" ", "-")
    return cleaned[:_MAX_FILENAME_LENGTH]


def _render_thread_body(thread: Thread) -> str:
    """Render a Thread's body: a line about it, then a live list of its notes."""
    desc = thread.description.strip() or (
        f"Thread `{thread.title}` carries {thread.fragment_count} fragments "
        f"and is currently {thread.status}."
    )
    return f"{desc}\n\n{notes_naming_this_page('threads')}"


def _render_eddy_body(eddy: Eddy) -> str:
    """Render an Eddy's body: a line about it, then a live list of its notes."""
    desc = eddy.description.strip() or (
        f"Eddy `{eddy.title}` clusters {eddy.fragment_count} fragments "
        f"across {len(eddy.threads)} thread(s)."
    )
    return f"{desc}\n\n{notes_naming_this_page('eddies')}"


def _render_praxis_body(praxis: Praxis) -> str:
    """Render a one-paragraph summary body for a Praxis."""
    kind = str(praxis.praxis_type)
    article = "an" if kind[0] in "aeiou" else "a"
    return f"Praxis `{praxis.title}` is {article} {kind} ({praxis.status}).\n"


def _render_decision_body(decision: Decision) -> str:
    """Render a one-paragraph summary body for a Decision."""
    body_parts = [
        f"Decision `{decision.title}` is currently {decision.status}.",
    ]
    if decision.options:
        body_parts.append(
            "Options under consideration: " + ", ".join(decision.options) + ".",
        )
    if decision.outcome:
        body_parts.append(f"Outcome: {decision.outcome}.")
    return " ".join(body_parts) + "\n"


def _calendar_date(value: datetime) -> str:
    """Return the day a moment falls on for the vault's owner.

    Exact midnight is a bare date somebody wrote down, and is kept as written.

    Args:
        value: The moment; a naive one is taken to be in the vault's timezone.

    Returns:
        An ISO-format date string (YYYY-MM-DD).
    """
    if value.time() == time.min:
        return value.date().isoformat()
    return ensure_aware(value).astimezone(LA_TZ).date().isoformat()


def _bare_authored_date(model: BaseModel) -> str | None:
    """Return the date a source gave, when it gave a date and no time.

    ``date: 2026-11-02`` in a note is that day wherever it is read. It is kept
    as midnight UTC, which is the afternoon *before* in the vault's timezone, so
    a note dated by its writer was filed a day early (#2399). ``created`` holds
    the same shifted moment and cannot be corrected: ids are hashed from it.

    Args:
        model: A Pydantic model instance.

    Returns:
        The date, or ``None`` when the model has no ``authored_at`` or it says
        what time it was. A thing written at midnight UTC to the microsecond is
        taken for a bare date, which costs it one day in its file name.
    """
    authored_at = getattr(model, "authored_at", None)
    if isinstance(authored_at, datetime) and authored_at.time() == time.min:
        return authored_at.date().isoformat()
    return None


def _extract_date_str(model: BaseModel) -> str:
    """Extract a date string from a model for use in filename prefix.

    A date the source gave outright comes first (:func:`_bare_authored_date`).
    Then the model's fields in order: ``created``, ``first_seen``,
    ``formed``, ``opened``. Falls back to today's date.

    Args:
        model: A Pydantic model instance.

    Returns:
        An ISO-format date string (YYYY-MM-DD).
    """
    bare = _bare_authored_date(model)
    if bare is not None:
        return bare
    for attr in ("created", "first_seen", "formed", "opened"):
        value = getattr(model, attr, None)
        if isinstance(value, datetime):
            return _calendar_date(value)
        if isinstance(value, date):
            return value.isoformat()
    return date.today().isoformat()


@contextlib.contextmanager
def _index_locks(*lock_paths: Path) -> Iterator[None]:
    """Hold several per-directory index locks at once, in a stable order (#1611).

    A relocation touches *two* directories' indexes — it drops the origin's
    mapping and appends the destination's — so it needs both keys, and two
    callers taking them in opposite orders would deadlock. The order here is
    the resolved path, which is a total order over the whole vault and
    therefore the same order for every caller regardless of which direction
    the fragment is moving. That extends the rule ``_write_model`` already
    states: always ``vault_lock``-then-``self._lock``, and now always
    lowest-path-first among the vault locks.

    Duplicates collapse on the *resolved* path. No caller names one
    directory twice today, but the guard is not decorative:
    :func:`creek._fslock.vault_lock` fronts ``flock`` with a plain
    :class:`threading.Lock` and is **not** reentrant, so the failure mode for
    a future caller that did — or for two spellings of one directory, a
    relative path and an absolute one — is a self-deadlock rather than an
    error, and a self-deadlock is the kind of defect that ships.

    Args:
        *lock_paths: Lock files to hold for the block.

    Yields:
        Nothing. The block runs with every lock held.
    """
    ordered: dict[Path, Path] = {}
    for path in lock_paths:
        ordered.setdefault(path.resolve(strict=False), path)
    with contextlib.ExitStack() as stack:
        for _, path in sorted(ordered.items()):
            stack.enter_context(vault_lock(path))
        yield


def _unlink_moved_source(source: Path, copy: Path) -> None:
    """Remove *source* once *copy* holds its content, or take *copy* back.

    A failure here would otherwise strand *copy*: it is written but not yet
    indexed, so no lookup would ever find it again (#1325). It is only removed
    while *source* is seen to still exist. When *source* is already gone,
    *copy* is the only one left and the move has in effect happened, so this
    returns and the caller finishes it. When *source* cannot even be looked
    at, both are kept: a stray duplicate is recoverable, a lost note is not.

    Args:
        source: The file being moved away.
        copy: Its finished copy at the destination.

    Raises:
        OSError: From the unlink, when *source* was not removed.
    """
    try:
        source.unlink()
    except OSError:
        try:
            source.lstat()
        except FileNotFoundError:
            return
        except OSError:
            logger.warning("Kept both copies of a half-moved note: %s", copy)
        else:
            with contextlib.suppress(OSError):
                copy.unlink()
        raise


_ID_SCAN_HEAD_BYTES: Final[int] = 8192
"""How much of a file the id byte-scan reads before giving up (#1543).

A Creek frontmatter block is a few hundred bytes; 8 KiB is roughly an
order of magnitude of headroom and still one page-sized ``read(2)``.
A header that overflows it is not misread — the scan simply reports
"uncertain" and the file falls back to ``frontmatter.load``.
"""

_FENCE_RE: Final[re.Pattern[str]] = re.compile(r"^-{3,}[ \t]*$")
"""A frontmatter fence line.

Matches python-frontmatter's own ``^-{3,}\\s*$`` boundary for the shapes
that can appear on a single line, so ``----`` opens a block and a fence
with trailing spaces still closes one.
"""

_PLAIN_STRING_SCALAR_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_.\-]*$",
)
"""An unquoted scalar this scanner is willing to call a ``str``.

Deliberately far narrower than "everything YAML types as a string". It
must start with a letter or underscore, which alone excludes every
YAML 1.1 int, float, and timestamp (all of those start with a digit, a
sign, or a dot), and it admits no whitespace, so a trailing ``# comment``
or a flow collection cannot slip through either. Anything outside it is
reported *uncertain* rather than guessed at — see :func:`_typed_scalar`.
"""

_YAML_BOOL_AND_NULL_WORDS: Final[tuple[str, ...]] = (
    "yes",
    "no",
    "true",
    "false",
    "on",
    "off",
    "null",
)
"""The YAML 1.1 words ``SafeLoader`` resolves to a ``bool`` or to ``None``."""

_YAML_WORD_SCALARS: Final[frozenset[str]] = frozenset(
    spelling
    for word in _YAML_BOOL_AND_NULL_WORDS
    for spelling in (word, word.capitalize(), word.upper())
)
"""The non-``str`` word scalars :data:`_PLAIN_STRING_SCALAR_RE` would admit.

The regex screens out every numeric and timestamp form by anchoring on a
leading letter, but ``true``/``no``/``off``/``null`` are letters. PyYAML's
``SafeLoader`` resolves each of these to a ``bool`` or ``None``, never a
``str``, so an id spelled this way declares no id at all.

Derived from the three casings PyYAML accepts rather than typed out, because
a hand-written list gets this wrong in a specific direction: ``y`` and ``n``
*look* like YAML 1.1 booleans and are **not** — PyYAML types them ``str``.
Listing them would make the byte-scan answer ``None`` where
``frontmatter.load`` answers ``"y"``, which is exactly the file-for-file
disagreement #1543's third acceptance criterion forbids.
``~`` is likewise absent: it is a null spelling, but it never reaches this
set because it cannot match the leading-letter regex in the first place.
"""


class _ScannedId(NamedTuple):
    """What the bounded byte-scan concluded about one file's ``id`` (#1543).

    Attributes:
        value: The declared id, or ``None`` for "this file declares no
            ``str`` id" — which covers a missing key, an explicit YAML
            null, and a scalar YAML would type as something other than a
            string.
        certain: Whether *value* is the answer ``frontmatter.load`` would
            have given. ``False`` means the scanner met a shape it
            declines to adjudicate (a block scalar, a ``!!str`` tag, a
            flow collection, an unterminated header), and the caller must
            fall back to the real YAML parser rather than trust *value*.
    """

    value: str | None
    certain: bool


def _read_head(path: Path, limit: int) -> tuple[str, bool] | None:
    """Read at most *limit* bytes from the front of *path*.

    Args:
        path: The file to read.
        limit: Maximum number of bytes to pull off the front.

    Returns:
        ``(decoded head, whole_file)``, where *whole_file* says the read
        reached EOF and therefore saw the entire file. ``None`` when the
        file could not be opened or read at all.
    """
    try:
        with path.open("rb") as handle:
            raw = handle.read(limit)
    except OSError:
        return None
    # A truncated read can split a multi-byte character at the boundary;
    # the replacement character it produces can only ever appear past the
    # header, and a header carrying one fails the plain-scalar screen.
    return raw.decode("utf-8", errors="replace"), len(raw) < limit


def _frontmatter_block(head: str) -> tuple[list[str], bool]:
    """Split *head* into its frontmatter lines and whether the block closed.

    ``frontmatter.parse`` strips the text before looking for the opening
    fence, so a blank line above ``---`` is tolerated there and is
    tolerated here. A byte-order mark is *not* whitespace and is
    therefore not stripped by either — a BOM'd file has no frontmatter as
    far as python-frontmatter is concerned, and none as far as this
    scanner is concerned.

    Args:
        head: The decoded head of the file.

    Returns:
        ``(header lines, closed)``. An unfenced file yields
        ``([], True)`` — it certainly declares nothing. A file whose
        opening fence is never closed within *head* yields ``closed``
        ``False``, which the caller can only trust as "no frontmatter"
        when it knows it read the whole file.
    """
    lines = head.lstrip().splitlines()
    if not lines or not _FENCE_RE.match(lines[0]):
        return [], True
    for position, line in enumerate(lines[1:], start=1):
        if _FENCE_RE.match(line):
            return lines[1:position], True
    return lines[1:], False


def _is_ignorable_header_line(line: str) -> bool:
    """Return ``True`` for a header line that cannot introduce a top-level key.

    Args:
        line: One raw line of the frontmatter block.

    Returns:
        ``True`` for a blank line, a comment, or an indented line. An
        indented line belongs to the *previous* key — a nested mapping, a
        sequence item, or the content of a block scalar — so an ``id:``
        sitting inside a block value is correctly ignored rather than
        mistaken for the document's own id.
    """
    stripped = line.strip()
    return not stripped or line[0].isspace() or stripped.startswith("#")


def _unquote(text: str) -> str:
    """Strip one matching pair of surrounding quotes from *text*.

    Args:
        text: A YAML key as written.

    Returns:
        The key without its quotes, so ``"id"`` and ``id`` are one key.
    """
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _quoted_scalar(value: str) -> _ScannedId:
    """Resolve a scalar that opens with a quote character.

    Args:
        value: The raw value text, known to start with ``"`` or ``'``.

    Returns:
        The quoted contents when the quoting is trivial. Anything
        needing real YAML rules — an escape sequence, an embedded or
        doubled quote, a quote that never closes — is reported uncertain.
    """
    quote = value[0]
    body = value[1:]
    if not body.endswith(quote):
        return _ScannedId(None, certain=False)
    inner = body[:-1]
    if "\\" in inner or quote in inner:
        return _ScannedId(None, certain=False)
    return _ScannedId(inner, certain=True)


def _is_continued(block: list[str], position: int) -> bool:
    """Return ``True`` when the line after *position* continues that line's value.

    A YAML plain scalar may run over several lines: ``id: frag-a`` followed
    by an indented ``more`` is the single string ``"frag-a more"``, and a
    blank line in between only folds to a newline rather than ending it. The
    walk in :func:`_scan_declared_id` skips indented lines because they
    belong to the *previous* key — right for a nested mapping and for a
    block scalar's content, wrong for a folded plain scalar, where skipping
    them truncates the value and the scanner reports half an id.

    Over-deferring here is free and under-deferring is not: an indented
    comment is not a continuation, but treating it as one only sends the
    file to ``frontmatter.load``, which gives the same answer.

    Args:
        block: The frontmatter block's lines.
        position: Index within *block* of the line whose value is in question.

    Returns:
        ``True`` when the next non-blank line is indented.
    """
    for line in block[position + 1 :]:
        if line.strip():
            return line[:1].isspace()
    return False


def _typed_scalar(raw: str, *, continued: bool) -> _ScannedId:
    """Resolve the text after ``id:`` the way ``SafeLoader`` would, or decline.

    This is where #1291 is decided *deliberately* rather than by accident.
    A byte-scan that reported ``id: 12345`` as the string ``"12345"``
    would silently merge two identities the vault never said were the
    same — widening identity matching inside a performance change. So an
    unquoted scalar is only reported when it is one YAML itself types
    ``str``; ``12345`` falls through to the parser, which types it
    ``int``, and the file keeps declaring no string id.

    Args:
        raw: Everything after the first ``:`` on the ``id`` line.
        continued: Whether an indented line follows, in which case the
            value spans more than this line and only the parser can join
            it — see :func:`_is_continued`.

    Returns:
        The declared id, ``None`` for a scalar that is not a string, or
        an uncertain verdict for a shape needing the real parser —
        including an empty value, which may be a null or may be a
        multi-line plain scalar continued on the next line.
    """
    value = raw.strip()
    if continued or not value:
        # ``id:`` with nothing after it is *usually* a YAML null, but it is
        # also how a multi-line plain scalar opens: ``id:`` on one line and
        # an indented ``frag-...`` on the next, which YAML reads as the
        # value and the line-walk above discards as continuation. Guessing
        # "null" there would cost the file its identity — the very defect
        # tracked in #1543 — so the parser settles it.
        return _ScannedId(None, certain=False)
    if value[0] in "\"'":
        return _quoted_scalar(value)
    if _PLAIN_STRING_SCALAR_RE.match(value) and value not in _YAML_WORD_SCALARS:
        return _ScannedId(value, certain=True)
    return _ScannedId(None, certain=False)


def _top_level_key(line: str) -> str | None:
    """Return the key *line* declares, or ``None`` when it declares none.

    A YAML block-mapping entry is ``key:`` followed by whitespace or the
    end of the line. ``id:frag-abc000001`` is **not** one — with no space
    after the colon YAML reads the whole line as a plain scalar, so the
    document is not a mapping and declares no ``id`` at all. Splitting on
    the bare colon would have the scanner mint an identity the parser
    denies, which is #1543's third acceptance criterion broken in the
    direction that matters most: ``_file_declares_id`` is the #1083
    guard against rewriting a stranger's file, and a verifier that says
    "yes" where ``frontmatter.load`` says "no id here" widens exactly
    that guard.

    Args:
        line: One non-ignorable line of the frontmatter block.

    Returns:
        The unquoted key, or ``None`` when the line is not ``key: value``.
    """
    key, separator, rest = line.partition(":")
    if not separator or (rest and not rest[0].isspace()):
        return None
    return _unquote(key.strip())


def _scan_declared_id(head: str, *, whole_file: bool) -> _ScannedId:
    """Find the ``id`` a frontmatter block declares, without parsing YAML.

    Args:
        head: The decoded head of the file.
        whole_file: Whether *head* is the entire file.

    Returns:
        The scan's verdict. A *later* ``id:`` key overwrites an earlier
        one because that is what YAML does with a duplicate key, and a
        naive first-match regex is one of the ways a hand-rolled scanner
        silently disagrees with the parser it replaces.
    """
    block, closed = _frontmatter_block(head)
    if not closed:
        # The header ran past the bounded read, so a later ``id:`` may be
        # out of sight. Certain only when the whole file was in hand, in
        # which case there is genuinely no closing fence and therefore no
        # frontmatter at all.
        return _ScannedId(None, certain=whole_file)
    found = _ScannedId(None, certain=True)
    unparseable = False
    for position, line in enumerate(block):
        if _is_ignorable_header_line(line):
            continue
        key = _top_level_key(line)
        if key is None:
            unparseable = True
        elif key == "id":
            found = _typed_scalar(
                line.partition(":")[2],
                continued=_is_continued(block, position),
            )
    if unparseable and found.value is None:
        # Something in the header is not ``key: value`` and no id turned
        # up. It could be a flow collection opened on one line and holding
        # the ``id`` on an indented next one, so defer rather than assert
        # an absence.
        return _ScannedId(None, certain=False)
    return found


def _declared_id(path: Path) -> str | None:
    """Return the ``str`` id *path*'s own frontmatter declares, or ``None``.

    The single reader behind both halves of the index contract — the
    verifier :func:`_file_declares_id` and the scanner
    :meth:`VaultWriter._rebuild_index`. They used to hold two copies of
    the same guard-plus-``isinstance`` chain and a docstring warning that
    widening one alone would make them disagree; sharing one function
    makes disagreement structurally impossible instead.

    A bounded byte-scan answers first, and the real parser is consulted
    only when the scan declines. That ordering buys both halves of #1543:

    - **Correctness.** A file whose header carries a non-string key (a
      bare YAML date, ``true:``, ``1:``) or a syntax error elsewhere used
      to resolve as "declares no id", so ``find_fragment`` reported
      nothing, ``update_fragment`` / ``tomb_fragment`` /
      ``restore_fragment`` all silently declined, and the next
      ``write_fragment`` minted a duplicate carrying the same id — with
      the index left naming the *duplicate*, orphaning the original. The
      scan reads the ``id`` line beside the broken one and answers.
    - **Cost.** Measured against *this* implementation on a 2622-byte
      fragment with 20 header keys, best of five runs of 2000
      iterations: ``frontmatter.load`` 94.1 us,
      :func:`creek.vault.links.read_header_meta` 695.7 us, this scan
      29.9 us. The rejected "obvious" fix — routing the verifier through
      the splat-free header reader — is a 7.4x regression on a path that
      runs once per index *hit*; the scan is a 3.1x improvement, about
      2.2 s off a 35 000-fragment sweep. Absolute microseconds are a
      property of the box and will not reproduce exactly; the ratios
      held across a loaded box and an idle one.

    The fallback is what keeps the two readers honest about the exotic
    shapes. ``!!str 12345``, a block scalar, a quoted string carrying
    escapes, a header larger than :data:`_ID_SCAN_HEAD_BYTES`, an ``id``
    folded over two lines, and a line that is not ``key: value`` at all
    are reported *uncertain* by the scan and settled by
    ``frontmatter.load``, so the answer stays identical to the pre-#1543
    one on every file that parser can read. That equivalence is asserted
    shape by shape over the corpus in
    ``tests/test_vault_writer.py::TestDeclaredIdByteScan`` — deferring
    too often only costs a parse, while deferring too rarely is either a
    lost identity or an invented one.

    Args:
        path: The markdown file to read.

    Returns:
        The declared id, or ``None`` when the file declares no ``str``
        id — including when it cannot be read at all.
    """
    head = _read_head(path, _ID_SCAN_HEAD_BYTES)
    if head is None:
        return None
    scanned = _scan_declared_id(head[0], whole_file=head[1])
    if scanned.certain:
        return scanned.value
    try:
        post = frontmatter.load(str(path))
    except FRONTMATTER_LOAD_ERRORS:
        return None
    declared = post.get("id")
    return declared if isinstance(declared, str) else None


def _file_declares_id(path: Path, model_id: str) -> bool:
    """Return ``True`` only when *path*'s own frontmatter declares *model_id*.

    The verifier behind the id index (#1083): an index entry is a *claim*
    about a file, and this is the only thing that turns that claim into
    evidence. A missing ``id`` key, a non-``str`` id, and a file that
    declares some *other* id all answer ``False``.

    Both this and :meth:`VaultWriter._rebuild_index` read the file
    through :func:`_declared_id`, so "a file this function rejects is
    exactly a file the rebuild would decline to index" is now true by
    construction rather than by two implementations agreeing to keep the
    same guard tuple and the same ``isinstance`` gate.

    Args:
        path: The file the index claims holds *model_id*.
        model_id: The id being verified.

    Returns:
        ``True`` when the file's own frontmatter says so.
    """
    return _declared_id(path) == model_id


class _IndexLoad(NamedTuple):
    """The outcome of parsing one ``.id-index.jsonl`` file (#1120).

    Separates *what the file said* from *whether the file was intact*,
    so a caller can tell an index that legitimately names nothing from
    one that was damaged and therefore names less than it should.

    Attributes:
        entries: The ``{id: filename}`` mappings that parsed cleanly.
        torn_lines: How many lines failed ``json.loads``. A torn append
            leaves exactly one; a crash-heavy history can leave several.
        read_failed: ``True`` when the file could not be read at all.
        consumed: How many *bytes* of the file this parse accounted for.
            The cursor a later incremental refresh resumes from (#1603).
            :data:`_NO_INDEX_FILE` — never ``0`` — when the file could not
            be read at all: ``0`` is a real size, the size of an index
            that exists and is empty, and a cursor equal to the file's
            size is what tells the refresh nothing has changed. Carrying
            the sentinel instead keeps an unreadable file from reading as
            a fully-consumed empty one. Required rather than defaulted,
            so a new construction site has to decide which it means.
        identity: The ``(device, inode)`` generation of the file descriptor
            whose bytes were parsed, or ``None`` when no file was readable.
            Atomic whole-file replacement changes this even at equal size.
    """

    entries: dict[str, str]
    torn_lines: int
    read_failed: bool
    consumed: int
    identity: tuple[int, int] | None

    @property
    def damaged(self) -> bool:
        """Return ``True`` when *entries* may be missing a real mapping."""
        return self.torn_lines > 0 or self.read_failed


class _IndexCursor(NamedTuple):
    """How far into ``.id-index.jsonl`` a cached index has been read (#1603).

    The per-directory index cache used to be load-once-per-writer, which
    is correct only while this process is the sole writer. It is not:
    two overlapping ingests each build their own
    :class:`VaultWriter`, so the loser of a race went on consulting a
    snapshot taken before the winner's entries existed and minted a
    second file for every id the winner had already written. Serialising
    the write window alone does not fix that — a lock makes the
    check-then-act atomic, it does not make a stale *answer* fresh.

    Attributes:
        consumed: Byte offset already folded into the cached mapping.
            An index file still exactly this long has told us everything
            it knows.
        incremental: Whether the tail past *consumed* may simply be
            appended to the cached mapping. ``False`` after a damaged
            load, whose mapping came partly from a directory scan that
            deliberately overrides what the file said — replaying the
            file's tail onto it would reinstate the claims the scan just
            disproved.
        identity: The ``(device, inode)`` generation the cached mapping came
            from. Appends preserve it; atomic replacement changes it.
    """

    consumed: int
    incremental: bool
    identity: tuple[int, int] | None


class _IndexView(NamedTuple):
    """A per-directory index load, and whether it declined a write (#1621).

    Loading an index is not always read-only: a directory that has
    ``.md`` files but no ``.id-index.jsonl`` yet is rebuilt by scan and
    the result persisted, and that persist is a whole-file
    rename-into-place. It therefore needs
    ``vault_lock(<dir>/.id-index.lock)`` like every other index write —
    but the lock cannot be taken from inside ``self._lock``, which is
    where every load already runs.

    So a load that is not allowed to write reports the fact instead of
    doing it, and the caller — which holds neither lock by then — takes
    the key and asks again. Nothing is cached on that path, deliberately:
    a cached mapping plus a cursor would make the second, locked load
    answer from the snapshot and skip the persist entirely.

    Attributes:
        entries: The ``{id: filename}`` mappings, complete either way.
        owes_write: ``True`` when answering cost an index write this
            load was not permitted to make.
    """

    entries: dict[str, str]
    owes_write: bool


class _Located(NamedTuple):
    """The outcome of one directory lookup, plus any write it owes (#1621).

    Attributes:
        path: The file that genuinely declares the id, or ``None``.
        owes_write: ``True`` when resolving the id would have written to
            ``.id-index.jsonl`` — a mismatch repair, or the cold persist
            of a freshly rebuilt index. ``path`` is always ``None`` then:
            the answer is not yet trustworthy, because the write that
            produces it has to happen under the directory lock.
    """

    path: Path | None
    owes_write: bool


def _restate_header(post: frontmatter.Post, fragment: Fragment, former: str) -> None:
    """Give a note the title, dates and channel its export really has (#2494).

    Args:
        post: The note on disk; changed in place.
        fragment: What this Creek reads for it.
        former: The title an older Creek gave it. Any other title is the
            owner's, and stays.
    """
    now = fragment.model_dump(mode="json")
    post.metadata |= {key: now[key] for key in ("created", "authored_at")}
    if post.metadata.get("title") == former:
        post.metadata["title"] = now["title"]
    source = post.metadata.get("source")
    if isinstance(source, dict):
        source["channel"] = now["source"]["channel"]


def _is_material_change(old_body: str, new_body: str, threshold: float) -> bool:
    """Return ``True`` when an edit changed the body materially (#675).

    A positive *threshold* is compared with :func:`_likeness`; two bodies less
    alike than that are a material change. A non-positive
    threshold never flags (every edit is treated as trivial).
    """
    if threshold <= 0.0:
        return False
    return _likeness(old_body, new_body) < threshold


def _likeness(old_body: str, new_body: str) -> float:
    """Return how alike two texts are, from 0 to 1, by letter or by word (#2454).

    By letter alone, a long page with a few typos scored as low as 0.03. Above
    200 items ``difflib`` skips any that are over 1% of the text, which among
    letters is nearly all of them, so it lines up on the rare ones and loses
    everything around an edit to one. Among words it has plenty left. The
    higher score stands: words are too coarse for a line or two, and for a
    language written without spaces.
    """
    by_letter = difflib.SequenceMatcher(None, old_body, new_body).ratio()
    by_word = difflib.SequenceMatcher(None, old_body.split(), new_body.split()).ratio()
    return max(by_letter, by_word)


def _parts(post: frontmatter.Post) -> list[str]:
    """Return the ids of the notes *post* was split into (#2588)."""
    listed = post.get("child_ids")
    return [str(part) for part in listed] if isinstance(listed, list) else []


def _outdated_parts(post: frontmatter.Post, body: str) -> list[str]:
    """Return the parts of *post* that hold old words once it says *body*."""
    return [] if post.content.strip() == body.strip() else _parts(post)


def _let_go_of_parts(post: frontmatter.Post, body: str) -> list[str]:
    """Return the parts that an edit to *body* leaves behind, no longer *post*'s.

    They hold the old words, and the note's phase was theirs, so the note is to
    be sorted again (#2589). A rewrite that says the same leaves nothing behind.
    """
    parts = _outdated_parts(post, body)
    if not parts:
        return []
    post["child_ids"] = []
    _clear_classification(post)
    return parts


class _Before(NamedTuple):
    """What a note was before an edit, to tell its parts' own things by.

    Attributes:
        id: Its id.
        body: What it said.
        tags: Its tags. A part's hashtags are among them.
        keys: The names of its header lines.
    """

    id: str
    body: str
    tags: list[object]
    keys: frozenset[str]

    @classmethod
    def of(cls, post: frontmatter.Post) -> _Before:
        """Return it from the loaded note."""
        return cls(
            str(post.get("id")), post.content, _tags(post), frozenset(post.metadata)
        )

    def made(self, part: frontmatter.Post) -> bool:
        """Return whether *part* holds nothing but what came from the note."""
        return (
            part.content.strip() in self.body
            and all(tag in self.tags for tag in _tags(part))
            and self.keys.issuperset(part.metadata)
        )


def _tags(post: frontmatter.Post) -> list[object]:
    """Return the tags of *post*, however its owner wrote them."""
    tags = post.get("tags") or []
    return tags if isinstance(tags, list) else [tags]


def _take_over_marks(
    post: frontmatter.Post, marks: list[object], fragment: Fragment
) -> None:
    """Raise the tier of *post* to the strictest of *marks* (#2627).

    Its new text can hold the words of a part that its owner had marked, and
    that part is about to go.
    """
    for mark in marks:
        stricter = as_private_as(post.get("privacy_tier"), mark)
        if stricter is not None:
            post["privacy_tier"] = stricter.value
            _settle_tier_after_rewrite(post, fragment)


def _clear_classification(post: frontmatter.Post) -> None:
    """Drop classification frontmatter so OPS-001 re-classifies on next pass."""
    # Deferred import: `creek.classify.classify_engine` imports `VaultWriter`
    # from this module, so a module-level import of `creek.classify.constants`
    # here would close a load-time cycle. The constants are pure `Final[str]`;
    # extracting them to a dependency-free module would let this move to the top
    # (tracked as a follow-up).
    from creek.classify.constants import (
        CLASSIFICATION_METHOD_KEY,
        CLASSIFICATION_REASONING_KEY,
        CLASSIFIED_AT_KEY,
    )

    for key in (
        CLASSIFICATION_METHOD_KEY,
        CLASSIFIED_AT_KEY,
        CLASSIFICATION_REASONING_KEY,
    ):
        post.metadata.pop(key, None)


def _tier_on_disk(raw: object) -> PrivacyTier:
    """Parse a frontmatter ``privacy_tier`` value, failing closed to INTIMATE.

    Mirrors :func:`creek.classify.privacy_filter.tier_of` and
    ``creek_mcp.tools.reflect._fragment_tier``: a value this build does not
    recognise is a value nobody can vouch for, so it is treated as the
    most-restrictive tier rather than allowed to raise (which would abort an
    otherwise-valid in-place rewrite) or to fall through to ``open`` (which
    would expose the body). The legacy ``"public"`` spelling is still accepted
    — :meth:`creek.models.PrivacyTier._missing_` maps it to ``OPEN`` (INC-003).

    Args:
        raw: The frontmatter value, exactly as read from disk.

    Returns:
        The parsed tier, or ``INTIMATE`` when the value is unrecognised.
    """
    try:
        return PrivacyTier(str(raw))
    except ValueError:
        logger.warning(
            "Fragment file carries unrecognised privacy_tier %r; treating as "
            "INTIMATE while re-tiering an edited body. Re-run `creek classify` "
            "to assign a recognised tier.",
            raw,
        )
        return PrivacyTier.INTIMATE


def _settle_tier_after_rewrite(post: frontmatter.Post, fragment: Fragment) -> None:
    """Leave a materially rewritten fragment with a real, recognised tier.

    The tier is the owner's, so an edit never changes one that is on record,
    whatever the new body says. Two things are tidied: a missing or
    ``unclassified`` tier becomes ``personal``, and an unrecognised spelling is
    written back as the ``intimate`` it is already read as
    (:func:`_tier_on_disk`). ``voice_proxy_eligible`` is the serialised copy of
    a derived field (:attr:`creek.models.Fragment.voice_proxy_eligible`,
    BUG-009), so it is recomputed with the tier rather than left to go stale.

    Args:
        post: Loaded frontmatter of the file being rewritten, changed in place;
            the caller writes the post back.
        fragment: The fragment being re-ingested, for its authorship.
    """
    # Deferred import for the same load-time cycle documented on
    # `_clear_classification`: `creek.classify.classify_engine` imports
    # `VaultWriter` from this module.
    from creek.classify.privacy_pass import PRIVACY_TIER_KEY, needs_tier

    tier = (
        DEFAULT_TIER
        if needs_tier(post.metadata)
        else _tier_on_disk(post.metadata[PRIVACY_TIER_KEY])
    )
    post.metadata[PRIVACY_TIER_KEY] = tier.value
    post.metadata[_VOICE_PROXY_ELIGIBLE_KEY] = (
        tier is not PrivacyTier.INTIMATE
        and Authorship(fragment.source.author) is Authorship.SELF
    )


def _apply_other_author_attribution(
    fragment: Fragment,
    manifest: AuthorManifest,
) -> Fragment:
    """Return a copy of *fragment* stamped with *manifest* attribution (#470).

    Pure function — *fragment* is never mutated; a new ``Fragment`` (with a new
    ``FragmentSource``) is returned. Only the *attribution* axis changes — the
    fragment's frequency / wavelength / voice (its IDEAS classification, set
    upstream) is carried over untouched:

    * ``source.author_slug`` ← the manifest slug (the folder name).
    * ``source.author`` ← per :data:`_AUTHOR_KIND_TO_AUTHORSHIP`
      (``ai_as_user`` → AI, ``collaborator`` → COLLABORATIVE, otherwise OTHER).
    * ``representativeness`` ← ``"endorsed"`` forced for ``ai_as_user``,
      otherwise the manifest's ``representativeness`` (default ``"reference"``).
    * ``voice_weight`` ← the manifest's ``voice_weight`` (default ``0.0``, and
      ``0.0`` when the manifest was loaded fail-closed from a missing file).

    Returning a copy (rather than mutating in place) means a future caller can't
    reintroduce the caller-mutation bug the writer's deep copy used to guard
    against (#500).

    Args:
        fragment: The fragment to stamp (read-only).
        manifest: The governing ``11-Other-Authors/<slug>/`` manifest.

    Returns:
        A new ``Fragment`` carrying the borrowed-author attribution.
    """
    representativeness = (
        "endorsed"
        if manifest.author_kind == "ai_as_user"
        else manifest.representativeness
    )
    source = fragment.source.model_copy(
        update={
            "author_slug": manifest.author_slug,
            "author": _AUTHOR_KIND_TO_AUTHORSHIP.get(
                manifest.author_kind,
                Authorship.OTHER,
            ),
        },
    )
    return fragment.model_copy(
        update={
            "source": source,
            "representativeness": representativeness,
            "voice_weight": manifest.voice_weight,
        },
    )


def require_vault_layout(vault_path: Path) -> None:
    """Raise unless *vault_path* is a vault :class:`VaultWriter` can open.

    The one spelling of "is this a vault", shared by :class:`VaultWriter` and
    by any surface that must refuse a mistyped path *before* it does anything
    that creates directories there — taking the content-mutation lock, whose
    parent directory :func:`creek._fslock.vault_lock` creates (#2079). Reads
    only; never writes.

    Args:
        vault_path: Candidate vault root.

    Raises:
        FileNotFoundError: If ``vault_path`` does not exist or is missing a
            required vault directory.
    """
    if not vault_path.exists():
        msg = f"Vault path does not exist: {vault_path}"
        raise FileNotFoundError(msg)

    for required in (_META_RELPART, _FRAGMENTS_RELPART):
        if not (vault_path / required).is_dir():
            msg = f"Required vault directory missing: {required}"
            raise FileNotFoundError(msg)


class VaultWriter:
    """Write Creek ontological primitives to an Obsidian vault.

    Each ``write_*`` method serialises a Pydantic model as a markdown
    file with YAML frontmatter, placing it in the correct vault subfolder.
    Duplicate detection is based on the model's ``id`` field: if a file
    containing that ID already exists in the target directory, the write
    is skipped and the existing path is returned.

    Per-directory ``.id-index.jsonl`` files persist the ``id -> filename``
    mapping so duplicate detection is O(1) per write rather than scanning
    every markdown file in the directory. File creation uses
    ``O_CREAT | O_EXCL`` so two concurrent threads picking the same
    filename always retry with a counter suffix instead of clobbering
    each other.

    Args:
        vault_path: Path to the root of the Obsidian vault.

    Raises:
        FileNotFoundError: If ``vault_path`` does not exist or is missing
            required vault directories.
    """

    def __init__(self, vault_path: Path) -> None:
        """Initialise the VaultWriter and validate vault structure.

        Args:
            vault_path: Path to the root of the Obsidian vault.

        Raises:
            FileNotFoundError: If the vault path does not exist or
                required directories are missing.
        """
        require_vault_layout(vault_path)

        self.vault_path = vault_path
        # Per-directory in-memory caches of the ``id -> filename`` index.
        # Loaded lazily on first access; persisted to disk on every
        # write so a second process picks up entries written by the first.
        self._dir_indexes: dict[Path, dict[str, str]] = {}
        # How much of each directory's index file the cache above has
        # already absorbed (#1603). A cache with no cursor is a cache
        # that must be rebuilt from scratch before it is trusted.
        self._index_cursors: dict[Path, _IndexCursor] = {}
        # Guards the in-memory index cache against the *threads of this
        # process*. It is not the vault's serialisation boundary and
        # never was: this object is per-VaultWriter, and every ingest run
        # builds its own writer, so two overlapping runs hold two of
        # these and neither can see the other. Writes that must be
        # atomic against another writer — in this process or another —
        # take creek._fslock.vault_lock on the target directory's
        # INDEX_LOCK_FILENAME as well, always *outside* this one, so the
        # two are acquired in one order everywhere and cannot invert
        # (#1603, superseding BUG-006's cross-process carve-out).
        self._lock = threading.Lock()
        # Reuse a single AuditLog instance across every provenance
        # append so the per-instance hash cache stays warm across the
        # vault-writer ingest loop (Batch C, PR #193). A fresh AuditLog
        # per call would collapse the cache and re-introduce the O(N²)
        # read pattern that PERF-002 was supposed to eliminate.
        processing_log_dir = vault_path.joinpath(*_PROCESSING_LOG_RELPARTS)
        self._provenance_log = AuditLog(processing_log_dir / PROVENANCE_FILENAME)
        # Legacy provenance.json migration: replays into the chained
        # JSONL on first VaultWriter construction, then unlinks. The
        # _migrate_legacy_provenance helper short-circuits if the new
        # log already has content, so subsequent VaultWriter instances
        # in the same process pay only a single stat.
        _migrate_legacy_provenance(
            processing_log_dir / LEGACY_PROVENANCE_FILENAME,
            self._provenance_log,
        )

    def write_fragment(
        self,
        fragment: Fragment,
        body: str = "",
        *,
        extra_frontmatter: dict[str, object] | None = None,
    ) -> Path:
        """Write a Fragment to the correct vault folder, stamping attribution.

        A *native* fragment (``source.author_slug`` is ``None``/empty) routes by
        source platform via the total ``_PLATFORM_SUBFOLDER`` mapping into
        ``01-Fragments/<subfolder>/``. One the vault already holds in another
        of those folders stays there and is not filed twice (#2606).

        A *borrowed* fragment (``source.author_slug`` set) is other-author
        content (#470): it routes into ``11-Other-Authors/<slug>/`` instead, and
        its ATTRIBUTION (author / author_slug / representativeness / voice_weight)
        is stamped from that slug's ``_author.md`` manifest via a fail-closed
        loader — a missing/corrupt manifest yields ``voice_weight=0.0``. The
        fragment's IDEAS classification (frequency / wavelength / voice, set
        upstream) is never touched.

        The ``body`` parameter holds the converted markdown content, which is
        written below the YAML frontmatter — without it the fragment file would
        contain only metadata (the historical bug).

        Args:
            fragment: The Fragment model to write.
            body: The markdown body to render below the frontmatter.
                Empty strings are accepted (e.g. for placeholder writes
                in tests) but should be considered a code smell in
                production callers.
            extra_frontmatter: Unmodelled frontmatter keys to merge into the
                YAML block, from an ingestor that emitted structured
                provenance ``Fragment`` does not model (#1392). Gated
                upstream by
                :data:`~creek.ingest.base.PASSTHROUGH_FRONTMATTER_KEYS`;
                ``None`` (the default) writes model fields only.

        Returns:
            Path to the written (or existing duplicate) markdown file.
        """
        target_dir = self._folder_holding(fragment)
        slug = fragment.source.author_slug
        if slug:
            # The helper returns a stamped copy, so the caller's Fragment is
            # never mutated — only the written file carries the manifest
            # attribution (#470).
            manifest = load_author_manifest_or_default(self.vault_path, slug)
            stamped = _apply_other_author_attribution(fragment, manifest)
            return self._write_model(
                stamped, target_dir, body=body, extra_frontmatter=extra_frontmatter
            )
        return self._write_model(
            fragment, target_dir, body=body, extra_frontmatter=extra_frontmatter
        )

    def _fragment_target_dir(self, fragment: Fragment) -> Path:
        """Return the vault directory a *new* fragment routes to (#673).

        The single source of truth for fragment routing. A note the vault
        already holds may be elsewhere: see :meth:`_folder_holding`. A borrowed
        fragment (``source.author_slug`` set) lives under
        ``11-Other-Authors/<slug>/``; a native fragment routes by source
        platform into ``01-Fragments/<subfolder>/``.
        """
        slug = fragment.source.author_slug
        if slug:
            return self.vault_path / OTHER_AUTHORS_DIR / slug
        subfolder = _PLATFORM_SUBFOLDER[str(fragment.source.platform)]
        return self.vault_path / _FRAGMENTS_RELPART / subfolder

    def _folder_holding(self, fragment: Fragment) -> Path:
        """Return the folder *fragment*'s note is in, or the one it routes to.

        A source file's platform can read differently from one import to the
        next: until #2606 a Markdown note's was guessed from its words, and the
        owner can rename a folder. The note already filed is the owner's to
        move, so it is found where it is by its id. Looking only where the
        fragment routes to today would miss it and file the note twice.

        Args:
            fragment: The fragment about to be written or updated.

        Returns:
            The folder of its live note, else :meth:`_fragment_target_dir`.
        """
        routed = self._fragment_target_dir(fragment)
        if fragment.source.author_slug:
            return routed
        if self._find_existing_unlocked(fragment.id, routed) is not None:
            return routed
        held = self.find_fragment(fragment.id)
        return routed if held is None else held.parent

    def _folder_before_tomb(self, fragment: Fragment) -> Path:
        """Return the folder *fragment*'s tombed note goes back to (#2606).

        That is where the note's own header says it belongs, which can differ
        from what its source file reads as today (see :meth:`_folder_holding`).

        Args:
            fragment: The fragment about to be restored.

        Returns:
            The folder its tombstone's ``source.platform`` names, else
            :meth:`_fragment_target_dir`.
        """
        routed = self._fragment_target_dir(fragment)
        if fragment.source.author_slug:
            return routed
        tombed = self.find_tombed_fragment(fragment.id)
        source = {} if tombed is None else read_header_meta(tombed).get("source")
        platform = source.get("platform") if isinstance(source, dict) else None
        subfolder = _PLATFORM_SUBFOLDER.get(str(platform))
        if subfolder is None:
            return routed
        return self.vault_path / _FRAGMENTS_RELPART / subfolder

    def update_fragment(
        self,
        fragment: Fragment,
        body: str,
        *,
        reclassify_threshold: float = 0.0,
        findings: dict[str, object] | None = None,
        instead_of: str | None = None,
    ) -> Path | None:
        """Rewrite an existing fragment's body in place, or return ``None``.

        Locates the file already mapped to ``fragment.id`` (via the per-dir
        id index) and rewrites **only its body**, preserving the on-disk
        frontmatter — id, classifications (OPS-001), resonance links, and
        ``source.origin_key``. This is the changed-branch of idempotent
        mutable-source ingest (#673): an edited journal entry updates the same
        fragment instead of minting a new id and orphaning the old one.

        When *reclassify_threshold* is positive (#675) the new body is compared
        to the prior one; a **material** change (``difflib`` ratio below the
        threshold) clears the fragment's ``classification_method`` /
        ``classified_at`` / ``classification_reasoning`` so the next classify
        pass re-does only this fragment (OPS-001, no global ``--force``). A
        trivial edit (ratio at/above the threshold) preserves classifications.
        The default ``0.0`` never flags — every edit preserves.

        A note that was split is the exception: its phase stands in its parts,
        which hold the old words, so any edit lets go of them and has the note
        sorted again, whatever the threshold (#2589). It takes over the
        strictest tier of those parts, since its new text can hold the words
        that the owner marked there (#2627).

        A material change never moves ``privacy_tier``: the tier is the
        owner's (:func:`_settle_tier_after_rewrite`), so only a missing one is
        filled in.

        *findings* is what the scan said about the **new** body
        (:func:`creek.ingest.intake.findings_of`); a ``None`` value removes that
        key, so an edit that takes a secret out also takes its label off.

        Returns ``None`` when no file is mapped to ``fragment.id`` (e.g. the
        file was removed out of band), and also when the mapped file exists
        but declares a *different* id and no live file in the directory
        declares this one (#1083) — a rewrite there would clobber a foreign
        fragment. Either way the caller can fall back to a fresh
        :meth:`write_fragment`.

        Args:
            fragment: The fragment whose id locates the existing file, in
                whichever ``01-Fragments`` folder holds it. A borrowed one is
                looked for in its author's folder.
            body: The new markdown body to write below the preserved
                frontmatter.
            reclassify_threshold: Body-similarity floor below which the edit is
                material — classifications are cleared for re-classification and
                the privacy tier is re-derived from the new body.
            findings: What the scan said about the new body, and for a note
                being put right, the header lines its reader gives it.
            instead_of: The title an older Creek gave this note, when it is
                being put right rather than edited (#2494). The note then also
                takes *fragment*'s dates and channel, and its title unless the
                owner has given it one of their own.

        Returns:
            Path to the rewritten file, or ``None`` when no existing file
            maps to the id — including the case where the mapped file
            exists but declares a different id and re-resolution finds no
            live file declaring this one. A mapped file whose header will
            not parse is no longer one of those cases — since #1543 the
            id is read by byte-scan, so such a file is located and then
            reported by the ``ValueError`` below rather than silently
            declining the update.

        Raises:
            OSError: If the located file cannot be read — the vanished or
                half-rewritten file of the verify-then-load race. Kept in the
                ``OSError`` family so the ingest loop's per-unit handler still
                catches it (see :func:`load_post_or_raise`).
            ValueError: If the located file was read but its frontmatter will
                not parse; the message names the path (same function). The same
                goes for a part of it, which may be marked: nothing is written.
        """
        target_dir = self._folder_holding(fragment)
        if not target_dir.is_dir():
            # Nothing can map to the id, and the index load below would
            # answer the same. Returning here keeps this lookup-shaped
            # path from creating a directory and a lock file in the
            # operator's vault as a side effect of finding nothing —
            # the same trap #1332 closed for the empty-index memo.
            return None
        # Before the lock below, which a lookup in another folder can't take. The
        # owner's editor takes no lock, so reading them later is no safer.
        marks = self._marks_below(fragment.id, target_dir, body)
        with vault_lock(self._index_lock_path(target_dir)), self._lock:
            existing = self._find_existing_locked(fragment.id, target_dir)
            if existing is None:
                return None
            post = load_post_or_raise(existing)
            before = _Before.of(post)
            outdated = _let_go_of_parts(post, body)
            if _is_material_change(post.content, body, reclassify_threshold):
                _clear_classification(post)
                _settle_tier_after_rewrite(post, fragment)
            if outdated:
                _take_over_marks(post, marks, fragment)
            for key, value in (findings or {}).items():
                post.metadata.pop(key, None)
                if value is not None:
                    post.metadata[key] = value
            if instead_of is not None:
                _restate_header(post, fragment, instead_of)
            post.content = body
            atomic_write_text(existing, frontmatter.dumps(post))
            # The sidecar index (#2199) follows the file inside the same lock.
            index_fragment_written(existing)
            # Record the in-place edit in the provenance log too, so the audit
            # trail captures subsequent rewrites — not just the original write.
            self._log_provenance_locked(fragment.id, fragment.type, existing)
        self._drop_parts(outdated, target_dir, before)
        return existing

    def _marks_below(self, note_id: str, folder: Path, body: str) -> list[object]:
        """Return the tier of every part that an edit to *body* leaves behind.

        Args:
            note_id: The note's id.
            folder: The folder of the note, where parts are filed too. One that
                its owner has moved is looked for in all of ``01-Fragments/``.
            body: What the note is to say. The same words leave none behind.
        """
        note = self._find_existing_unlocked(note_id, folder)
        left = [] if note is None else _outdated_parts(load_post_or_raise(note), body)
        seen, marks = {note_id}, []
        while left:
            part_id = left.pop()
            if part_id in seen:
                continue
            seen.add(part_id)
            located = self._find_existing_unlocked(
                part_id, folder
            ) or self.find_fragment(part_id)
            if located is not None:
                part = load_post_or_raise(located)
                marks.append(part.get("privacy_tier"))
                left.extend(_parts(part))
        return marks

    def _drop_parts(self, part_ids: list[str], folder: Path, before: _Before) -> None:
        """Take the parts of an edited note out of the vault (#2589).

        A part is a copy of some of the note's words. One that holds nothing
        else is removed with them. One the owner has written in, tagged or
        moved is theirs, so it is set aside like a note whose source is gone.

        Args:
            part_ids: The parts' ids. One that is gone already is passed over.
            folder: The folder of its note, where parts are filed too.
            before: What the note was before the edit.
        """
        for part_id in part_ids:
            # A header someone edited can name the note as a part of its part.
            if part_id != before.id:
                self._drop_part(part_id, folder, before)

    def _drop_part(self, part_id: str, folder: Path, before: _Before) -> None:
        """Remove one part and the parts below it, or set it aside."""
        below: list[str] | None = None
        with vault_lock(self._index_lock_path(folder)), self._lock:
            located = self._find_existing_locked(part_id, folder)
            if located is not None:
                post = load_post_or_raise(located)
                if before.made(post):
                    located.unlink()
                    index_fragment_removed(located)
                    below = _parts(post)
        if below is None:
            self.tomb_fragment(part_id)
        else:
            self._drop_parts(below, folder, before)

    def remove_fragment(self, note: Path) -> None:
        """Delete a note whose words another note holds now (ADR-0023).

        The id index keeps its line, as it does for any file that goes: a
        lookup that finds the file gone answers that there is no such note.

        Args:
            note: The note's file.

        Raises:
            OSError: When the file can't be deleted.
        """
        with vault_lock(self._index_lock_path(note.parent)), self._lock:
            note.unlink(missing_ok=True)
            index_fragment_removed(note)

    @staticmethod
    def _fragment_search_dirs(fragments_root: Path) -> list[Path]:
        """Return every directory under *fragments_root* a fragment may sit in.

        The union of two sets, and both halves earn their place:

        - **Declared** — every distinct value of :data:`_PLATFORM_SUBFOLDER`,
          joined a segment at a time. This is what makes a *nested* value
          reachable. ``substack -> "Writing/Substack"`` is the only two-level
          entry today, and enumerating immediate children alone probed the
          empty ``Writing`` index and never descended (#1332). Deriving the
          set from the routing map means a future third level is covered the
          day it is added rather than the day someone remembers the scan.
        - **On disk** — the immediate child directories, which is what this
          method used to return outright. Kept, because narrowing to the
          declared set would newly *lose* fragments in any directory the map
          no longer names — a hand-made folder, or one an older release
          routed to. Shipping that inside a fix for "the lookup misses
          things" would be the same defect wearing a tidier map.

        Derived per call rather than memoised at import: the routing map is
        monkeypatched by tests and read at call time by
        :meth:`_fragment_target_dir`, so a frozen copy would answer for a map
        that is no longer in force. The cost is a dozen path joins against an
        ``iterdir`` syscall this method already pays.

        Args:
            fragments_root: The ``01-Fragments`` directory, which must exist.

        Returns:
            Deduplicated, sorted directories. Declared entries that do not
            exist on disk are included and create nothing: the index load
            returns an empty mapping for a non-directory. It does *cache*
            that emptiness against the path, which is new — before #1332
            only directories that already existed were ever visited — and
            within one :class:`VaultWriter` it is harmless, because
            :meth:`_write_model` mutates the same cached dict in place. It
            does widen, by the width of one lookup, the cross-process index
            staleness already declared out of scope for BUG-006 in the
            ``self._lock`` docstring: another process could create and
            populate a declared directory between this process caching it
            empty and a later write in the same run.
        """
        declared = (
            fragments_root.joinpath(*subfolder.split("/"))
            for subfolder in dict.fromkeys(_PLATFORM_SUBFOLDER.values())
        )
        on_disk = (p for p in fragments_root.iterdir() if p.is_dir())
        # Deduplicate on the resolved Path, not the string: ``Writing`` is
        # both a declared value (ESSAY) and an on-disk child, and visiting it
        # twice would let one lookup fire ``_repair_index_locked``'s append
        # twice.
        return sorted({*declared, *on_disk})

    def _find_in_fragments(self, fragment_id: str) -> Path | None:
        """Return the live fragment file for *fragment_id* under 01-Fragments.

        Caller must hold **no** lock. Scans each platform subfolder's id
        index so a tomb does not need to know which subfolder a fragment
        landed in — including the nested ones, which is what
        :meth:`_fragment_search_dirs` is for.

        Locking is per subfolder and lazy, via
        :meth:`_find_existing_unlocked`: the scan takes
        ``vault_lock(<subdir>/.id-index.lock)`` only for the one directory
        whose index actually owes a write, and only once that is proven.
        Holding ``self._lock`` across the whole sweep — which is what this
        method used to require — is what made the index writes underneath
        it unlockable, because the house order is
        ``vault_lock``-then-``self._lock`` and the lock a repair needs is
        not known until the sweep is already inside the inner one (#1621).

        This searches ``01-Fragments`` only. A *borrowed* fragment lives
        under ``11-Other-Authors/<slug>/`` (see :meth:`_fragment_target_dir`)
        and is deliberately out of reach here; that gap is tracked in #1424,
        and since #1332 a caller that cannot find a fragment is told so
        rather than assuming the fragment was dealt with.

        Args:
            fragment_id: The id to look for.

        Returns:
            The fragment's path, or ``None`` when no subfolder holds it.
        """
        fragments_root = self.vault_path / _FRAGMENTS_RELPART
        if not fragments_root.is_dir():
            return None
        for subdir in self._fragment_search_dirs(fragments_root):
            found = self._find_existing_unlocked(fragment_id, subdir)
            if found is not None:
                return found
        return None

    def find_fragment(self, fragment_id: str) -> Path | None:
        """Return the live fragment file for *fragment_id*, or ``None``.

        The public lookup view of the per-directory id index that
        :meth:`tomb_fragment` and :meth:`update_fragment` already navigate
        by — "read-only" would overstate it; see below. Exposed for
        #1305's un-migrated-vault advisory, which has to answer "does this
        vault still hold the id the old derivation would have minted?"
        without walking and parsing every fragment file.

        Index-backed, so asking is cheap, and it creates nothing: until
        #1332 a lookup over a directory with nothing to index persisted a
        zero-byte ``.id-index.jsonl`` into the operator's vault, in
        exactly the directories the nested-subfolder fix now visits. See
        :meth:`_load_index_locked`.

        "Creates nothing" is the honest promise; "never writes" is not,
        and #1621 stopped pretending otherwise. Two index writes were
        always reachable from here — the repair of a mapping that names a
        file belonging to a different id, and the first-time persist of an
        index rebuilt by scan — and both are *self-healing*, so declining
        to make them would leave the vault paying for the damage on every
        later lookup. What changed is that they now happen under
        ``vault_lock(<dir>/.id-index.lock)`` like every other index write,
        taken lazily by :meth:`_find_existing_unlocked` and only for the
        one directory that needs it, so a lookup that finds nothing to fix
        still touches nothing at all.

        Args:
            fragment_id: The id to look for.

        Returns:
            The fragment's path, or ``None`` when ``01-Fragments/`` does not
            hold it (including when that directory does not exist). Scoped by
            decision (#1424): another author's note lives under
            ``11-Other-Authors/<slug>/`` and is never reported here, so
            ``None`` means "not live under ``01-Fragments``", not "absent
            from the vault". No source that tombs or updates by id writes
            there, and a search of that tree would cost more with every
            author added.

        Raises:
            creek._fslock.VaultLockTimeoutError: If a directory whose index
                needs repairing is held by another writer for longer than
                the lock timeout. Only on that path — an uncontended lookup
                over an intact index takes no vault lock at all.
        """
        return self._find_in_fragments(fragment_id)

    def find_note_of(self, fragment: Fragment) -> Path | None:
        """Return the live file of *fragment*, wherever its author's notes go.

        :meth:`find_fragment` never looks under ``11-Other-Authors`` (#1424).
        For a fragment another author wrote, this looks in the one folder it
        would be written to, so it costs no search.

        Args:
            fragment: The fragment, under the id its note would have.

        Returns:
            The file, or ``None`` when the vault doesn't hold it.
        """
        if not fragment.source.author_slug:
            return self.find_fragment(fragment.id)
        folder = self._fragment_target_dir(fragment)
        return self._find_existing_unlocked(fragment.id, folder)

    def find_tombed_fragment(self, fragment_id: str) -> Path | None:
        """Return the *tombed* file for *fragment_id*, or ``None`` (#1332).

        The orphan-directory counterpart to :meth:`find_fragment`, wrapping
        the same lookup :meth:`restore_fragment` already trusts to locate a
        tombstone.

        It exists so a caller can tell a tomb that *failed* apart from one
        that had already happened. :meth:`tomb_fragment` returns ``None`` for
        both, and
        :func:`creek.ingest.pipeline.tomb_missing_units` must not treat them
        alike: the first is a miss that has to be reported and retried, while
        the second is the state a crash between the file move and the ledger
        append leaves behind, and it converges only if it can be recognised.

        Args:
            fragment_id: The id to look for in ``10-Liminal/Orphaned/``.

        Returns:
            The tombstone's path, or ``None`` when no tombed file declares
            this id.
        """
        orphan_dir = self.vault_path.joinpath(*_ORPHANED_RELPARTS)
        return self._find_existing_unlocked(fragment_id, orphan_dir)

    def compact_index(self, target_dir: Path) -> int:
        """Reclaim the dead records in *target_dir*'s id index (#1300).

        The authenticated journal-withdrawal path is the first production
        caller. It must erase a withdrawn fragment ID from the hidden index,
        rather than merely deleting the indexed Markdown and leaving a durable
        identity behind. The operator-facing maintenance surface remains
        tracked by #1631.

        ``.id-index.jsonl`` is append-only, so nothing in it is ever
        reclaimed in the ordinary course of writing: a superseded mapping
        keeps its old line, an entry whose file has gone keeps its line,
        and a record torn by a crash keeps its fragment of one. The first
        two only cost bytes. The third costs work forever —
        :meth:`_load_index_locked` routes a damaged parse into
        :meth:`_recover_damaged_index`, which merges by directory scan and
        deliberately never persists, and marks the cursor
        non-incremental — so every fresh :class:`VaultWriter` opening that
        directory pays a full scan, permanently.

        **The lock is the whole answer, and it only became available with
        #1621.** This is a whole-file rename-into-place from one process's
        merged snapshot, which is exactly the write
        :meth:`_repair_index_locked` and :meth:`_load_index_locked` refuse
        to make: it destroys anything another writer appended in the
        meantime. It is correct here, and only here, because
        ``vault_lock(<dir>/.id-index.lock)`` is now held by *every* index
        writer — the two lookup-side writers that used to escape it were
        closed by #1621. The alternatives #1300 floated (an offline
        maintenance window, or a scheme that tolerates losing a concurrent
        append) are strictly worse answers to a question the module had
        already answered.

        **Precedence is scan-over-parsed**, the same direction
        :meth:`_recover_damaged_index` uses: an id a live file declares
        takes the directory's word for it, and a parsed entry survives only
        where the scan has nothing to say — an id whose frontmatter the
        scanner declines (a non-string ``id``, per #1291), for instance.
        A parsed entry whose file is *gone* is dropped rather than kept,
        which is the one deliberate divergence: that mapping can only ever
        answer ``None``, :meth:`_lookup_locked` already deletes it from the
        in-memory index on sight, and carrying it forward would defeat the
        point of the pass.

        **The rewrite is refused unless it shrinks the file.** A directory
        holding notes the index never learned about would otherwise grow a
        maintenance artifact while claiming reclamation. Reader safety does
        not depend on that size guard: every cursor records the device/inode
        identity of the descriptor it parsed, and every incremental refresh
        compares that generation before reading a tail. ``os.replace`` gives
        compaction a new inode, so even the formerly dangerous case — a stale
        cursor aligned exactly to a record boundary in a longer replacement —
        reloads the whole mapping instead of skipping records sorted ahead of
        its old byte offset.

        Args:
            target_dir: The fragment directory whose index to compact.

        Returns:
            Bytes reclaimed. ``0`` when the directory has no index, or
            when compacting it would not make it smaller — in both cases
            nothing is written.

        Raises:
            creek._fslock.VaultLockTimeoutError: If another holder keeps
                the directory key for longer than the lock timeout.
            OSError: If the replacement file cannot be written.
        """
        # Checked before the lock as well as inside it: ``vault_lock``
        # creates its lock file and ``mkdir``s the parent, and a directory
        # with no index has nothing to compact — so asking about one must
        # not leave a ``.id-index.lock`` behind (#1332).
        if not (target_dir / INDEX_FILENAME).exists():
            return 0
        with vault_lock(self._index_lock_path(target_dir)), self._lock:
            return self._compact_index_locked(target_dir)

    def _compact_index_locked(self, target_dir: Path) -> int:
        """Do the compaction of *target_dir*'s index, both locks held.

        Caller must hold ``vault_lock(self._index_lock_path(target_dir))``
        **and** ``self._lock``, in that order. See :meth:`compact_index`
        for why the merge runs in this direction and why a rewrite that
        would not shrink the file is refused.

        Args:
            target_dir: The fragment directory whose index to compact.

        Returns:
            Bytes reclaimed, or ``0`` when nothing was written.
        """
        before = self._index_size(target_dir)
        if before < 0:
            return 0
        index_path = target_dir / INDEX_FILENAME
        load = self._read_index_records(index_path)
        compacted = self._rebuild_index(target_dir)
        for model_id, filename in load.entries.items():
            if model_id not in compacted and (target_dir / filename).exists():
                compacted[model_id] = filename
        rendered = self._render_index(compacted)
        after = len(rendered.encode("utf-8"))
        if after >= before:
            return 0
        atomic_write_text(index_path, rendered)
        # This writer knows immediately that its cached mapping described the
        # replaced inode, so discard it eagerly. Separate live writers detect
        # the same replacement through the device/inode generation stored in
        # their cursors; framing remains corruption defence, not concurrency
        # control.
        self._dir_indexes.pop(target_dir, None)
        self._index_cursors.pop(target_dir, None)
        return before - after

    def _relocate_fragment_locked(
        self,
        existing: Path,
        dest_dir: Path,
        content: str,
        model_id: str,
        model_type: str,
    ) -> Path:
        """Move *existing* into *dest_dir*, never overwriting what is there.

        Caller must hold ``self._lock``. Shared by :meth:`tomb_fragment`,
        :meth:`restore_fragment` and :meth:`archive_page`, which differ only
        in how they locate *existing* and in the text they give it; the
        relocation itself — create, unlink, re-index, log — is identical
        and lives here (#1302). Both directions previously composed
        ``<dir> / existing.name`` and wrote it with an unconditional
        ``os.replace``, so a same-named file at the destination was
        silently destroyed. Allocation now goes through
        :meth:`_atomic_create`, the same ``O_CREAT | O_EXCL`` path every
        other create in this module uses.

        The stem handed to :meth:`_atomic_create` is ``existing.stem``,
        never :meth:`_compute_base_name`: a title that drifted since the
        original write would rename the file out from under every
        ``[[wikilink]]`` pointing at it. Suffix stacking (``-1-1``)
        therefore only occurs under a genuine live collision, which is
        exactly when a distinguishing suffix is required; an uncontended
        tomb → restore round trip is name-stable, because the tomb frees
        the origin name before the restore asks for it back.

        Three orderings below are load-bearing:

        - The destination is created **before** the source is unlinked.
          :meth:`_atomic_create` can raise — retry exhaustion, or a short
          write that :func:`creek._fsio.create_exclusive` cleans up — and
          create-first means both escape with the source file fully
          intact. The worst case is a recoverable duplicate, never a
          fragment that exists nowhere. The mirror case — a create that
          succeeded followed by an ``unlink`` that failed — takes the
          new copy back, provided the source is still there to keep
          (:func:`_unlink_moved_source`, #1325).
        - The origin's in-memory entry is dropped **after** the unlink and
          **before** the destination entry is set. ``self._dir_indexes``
          is keyed by :class:`~pathlib.Path`, so were origin and
          destination ever the same directory, popping second would
          delete the mapping just written. The on-disk origin JSONL is
          deliberately left alone: a :meth:`_persist_full_index` rewrite
          from this process's snapshot would destroy entries another
          process appended (the rejection is argued in
          :meth:`_repair_index_locked` and :meth:`_load_index_locked`),
          and the stale line is harmless — a fresh process re-resolves it
          through the #1083 verification path.
        - The destination's in-memory mapping is set **before** the
          on-disk append, preserved from #1120. The relocated file is
          already on disk by then, so a torn append leaves this process
          still resolving the moved file while a fresh process re-derives
          it from the damage rescan in :meth:`_load_index_locked`.
          Reversing this would lose the relocation for the rest of the run.

        Args:
            existing: The live file to move; unlinked once its copy at the
                destination exists.
            dest_dir: Directory to move into, created if absent.
            content: The whole file to write at the destination.
            model_id: Id to re-point at the relocated file.
            model_type: Type string recorded in the provenance log.

        Returns:
            The path actually created, which carries a ``-N`` counter
            suffix when the stem was already taken in *dest_dir*.

        Raises:
            RuntimeError: If a unique filename cannot be allocated within
                :data:`_MAX_FILENAME_COLLISION_RETRIES` attempts.
            OSError: If the destination cannot be written, if the source
                cannot be removed, or if the destination's index entry
                cannot be appended.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = self._atomic_create(dest_dir, existing.stem, content)
        origin_dir = existing.parent
        _unlink_moved_source(existing, dest)
        # The sidecar index (#2199) follows both ends of the move under the
        # same locks; a tombstone lands outside the corpus and is not indexed.
        index_fragment_removed(existing)
        index_fragment_written(dest)
        # ``pop``, not ``del``: ``_find_existing_locked`` may already have
        # healed this entry away on its repair path (#1083).
        self._load_index_locked(origin_dir).pop(model_id, None)
        index = self._load_index_locked(dest_dir)
        index[model_id] = dest.name
        self._append_index_entry(dest_dir, model_id, dest.name)
        self._log_provenance_locked(model_id, model_type, dest)
        return dest

    def tomb_fragment(self, fragment_id: str) -> Path | None:
        """Soft-tomb a fragment: move it to ``10-Liminal/Orphaned/`` (#674).

        Relocates the live fragment file for *fragment_id* into the orphaned
        directory and stamps ``lifecycle: orphaned`` + ``orphaned_at`` into its
        frontmatter, so a deleted source unit is reflected without hard-deleting
        the fragment. The parts it was split into go with it (#2589). Returns
        the tombed path, or ``None`` when no live fragment
        maps to the id (already moved/removed).

        ``10-Liminal/Orphaned/`` is a single flat sink fed by every
        ``01-Fragments/<platform>/`` subfolder, while a filename stem is unique
        only *within* one of those subfolders — so tombstones genuinely
        collide. The move therefore runs through
        :meth:`_relocate_fragment_locked`, which gives the arriving tombstone a
        counter suffix instead of replacing the one already there (#1302). The
        returned path is authoritative: it, and not ``<orphan dir>/<old
        name>``, is what the id index now points at.

        Args:
            fragment_id: Id of the fragment to soft-tomb.

        Returns:
            Path to the tombed file, or ``None`` if no live fragment was
            found. May carry a ``-N`` counter suffix when the name was taken.

        Raises:
            RuntimeError: If a unique filename cannot be allocated in the
                orphan directory within
                :data:`_MAX_FILENAME_COLLISION_RETRIES` attempts.
            OSError: If the located file cannot be read (the verify-then-load
                race), if the tombstone cannot be created, or if its index
                entry cannot be appended.
            ValueError: If the located file was read but its frontmatter will
                not parse; the message names the path (see
                :func:`load_post_or_raise`). A file that cannot be *read* at
                all raises ``OSError`` above instead, so the ingest loop's
                per-unit handler still catches it.

        The ``RuntimeError`` and ``OSError`` propagate from
        :meth:`_relocate_fragment_locked`.
        :func:`creek.ingest.pipeline._tomb_one_unit` catches only
        ``(OSError, KeyError)`` around this call, so the exhaustion
        ``RuntimeError`` aborts the whole ingest run. That is deliberate: ten
        thousand collisions on one stem is a broken directory, not a bad unit
        (#1325).
        """
        orphan_dir = self.vault_path.joinpath(*_ORPHANED_RELPARTS)
        # Locate first, *outside* any vault lock, and take the locks only once
        # there is something to move (#1611). ``vault_lock`` creates its lock
        # file and the parent directory, and the search visits every *declared*
        # platform subfolder whether or not it exists on disk
        # (``_fragment_search_dirs``) — so locking around the search would
        # litter the operator's vault with directories and lock files on a
        # lookup that found nothing, undoing #1332.
        located = self._find_in_fragments(fragment_id)
        if located is None:
            return None
        origin_dir = located.parent
        with (
            _index_locks(
                self._index_lock_path(origin_dir),
                self._index_lock_path(orphan_dir),
            ),
            self._lock,
        ):
            # Re-resolved under the lock: the unlocked search above is a
            # *hint*, and between it and here another process may have tombed
            # this very fragment. Acting on the stale hint is what produced two
            # tombstones for one id and then failed to unlink a file the winner
            # had already moved.
            existing = self._find_existing_locked(fragment_id, origin_dir)
            if existing is None:
                return None
            post = load_post_or_raise(existing)
            post["lifecycle"] = "orphaned"
            post["orphaned_at"] = datetime.now(UTC).isoformat()
            # Create-before-unlink and the #1120 in-memory-before-append
            # ordering both live in the helper; see its docstring.
            tombed = self._relocate_fragment_locked(
                existing,
                orphan_dir,
                frontmatter.dumps(post),
                fragment_id,
                "fragment",
            )
        # Outside the locks, which each part takes for itself (#2589).
        for part in _parts(post):
            self.tomb_fragment(part)
        return tombed

    def restore_fragment(self, fragment: Fragment) -> Path | None:
        """Un-tomb a fragment: move it back from ``10-Liminal/Orphaned/`` (#674).

        Relocates the tombed file for ``fragment.id`` back to the folder its
        own header routes to (:meth:`_folder_before_tomb`) and clears the
        ``lifecycle``/``orphaned_at`` marker, so a re-appeared source unit
        becomes a live fragment again under its preserved id, and so do the
        parts it was split into (#2589). Returns the restored path, or ``None``
        when no tombed file maps to the id.

        The tomb freed the origin filename, so an uncontended restore lands
        back on the original name. When a *newer* fragment has since claimed
        that stem, :meth:`_relocate_fragment_locked` gives the returning file a
        counter suffix rather than overwriting the newcomer (#1302), and the
        returned path — not ``<target dir>/<tombstone name>`` — is the
        authoritative one the id index points at.

        Args:
            fragment: The fragment whose id locates the tombed file. Its
                platform/slug routes the restore destination only when the
                file's own header names none.

        Returns:
            Path to the restored file, or ``None`` if no tombed file was
            found. May carry a ``-N`` counter suffix when the name was taken.

        Raises:
            RuntimeError: If a unique filename cannot be allocated in the
                target directory within
                :data:`_MAX_FILENAME_COLLISION_RETRIES` attempts.
            OSError: If the located file cannot be read (the verify-then-load
                race), if the restored file cannot be created, or if its index
                entry cannot be appended.
            ValueError: If the located file was read but its frontmatter will
                not parse; the message names the path (see
                :func:`load_post_or_raise`). A file that cannot be *read* at
                all raises ``OSError`` above instead, so the ingest loop's
                per-unit handler still catches it.

        The ``RuntimeError`` and ``OSError`` propagate from
        :meth:`_relocate_fragment_locked`.
        :func:`creek.ingest.pipeline.restore_tombed` wraps this call in no
        handler at all — and the sibling tomb path catches only ``(OSError,
        KeyError)`` — so the exhaustion ``RuntimeError`` aborts the ingest
        run, deliberately, for the reason given there (#1325).
        """
        return self._restore_to(fragment.id, self._folder_before_tomb(fragment))

    def _restore_to(self, fragment_id: str, target_dir: Path) -> Path | None:
        """Un-tomb *fragment_id* into *target_dir*, and its parts with it (#2589)."""
        orphan_dir = self.vault_path.joinpath(*_ORPHANED_RELPARTS)
        # Same shape as ``tomb_fragment``: probe unlocked so a miss creates no
        # lock file and no directory, then take both keys and re-resolve (#1611).
        if self._find_existing_unlocked(fragment_id, orphan_dir) is None:
            return None
        with (
            _index_locks(
                self._index_lock_path(orphan_dir),
                self._index_lock_path(target_dir),
            ),
            self._lock,
        ):
            existing = self._find_existing_locked(fragment_id, orphan_dir)
            if existing is None:
                return None
            post = load_post_or_raise(existing)
            post.metadata.pop("lifecycle", None)
            post.metadata.pop("orphaned_at", None)
            # Same helper, same ordering guarantees as ``tomb_fragment``
            # (create-before-unlink; #1120 in-memory-before-append).
            restored = self._relocate_fragment_locked(
                existing,
                target_dir,
                frontmatter.dumps(post),
                fragment_id,
                "fragment",
            )
        for part in _parts(post):
            self._restore_to(part, target_dir)
        return restored

    def archive_page(self, page: Path, page_id: str, page_type: str) -> Path | None:
        """Move an unedited thread or eddy page into the archive (#1381).

        The page keeps its vault path below
        :data:`~creek.vault.links.ARCHIVE_RELPARTS` and its bytes, so whatever
        its header says about it still holds. The move is logged like a write,
        and the page's rows leave the index of the folder it came from.

        Args:
            page: The page, inside this vault.
            page_id: The id it declares.
            page_type: ``"thread"`` or ``"eddy"``, for the provenance log.

        Returns:
            The archived path, with a counter suffix when the name was taken,
            or ``None`` when the page is not exactly as Creek wrote it.

        Raises:
            RuntimeError: If no free name can be found in the archive.
            OSError: If the page cannot be read or moved. It then still stands
                where it was.
        """
        origin_dir = page.parent
        dest_dir = self.vault_path.joinpath(
            *ARCHIVE_RELPARTS, origin_dir.relative_to(self.vault_path)
        )
        with (
            _index_locks(
                self._index_lock_path(origin_dir), self._index_lock_path(dest_dir)
            ),
            self._lock,
        ):
            data = page.read_bytes()
            if not is_untouched(data):
                return None
            dest = self._relocate_fragment_locked(
                page, dest_dir, data.decode("utf-8"), page_id, page_type
            )
        self.compact_index(origin_dir)
        return dest

    def write_thread(self, thread: Thread) -> Path:
        """Write a Thread to 02-Threads/{status}/.

        The subfolder is determined by the thread's status field,
        capitalised (e.g. Active, Dormant, Resolved). A short summary
        body is rendered automatically.

        Args:
            thread: The Thread model to write.

        Returns:
            Path to the written (or existing duplicate) markdown file.
        """
        status_folder = str(thread.status).capitalize()
        target_dir = self.vault_path / _THREADS_RELPART / status_folder
        return self._write_model(
            thread,
            target_dir,
            body=_render_thread_body(thread),
            # Suggested by Obsidian while its owner types, and read by Creek's
            # own link index. What a link opens is the file's name.
            extra_frontmatter={"aliases": [thread.title]},
            record_digest=True,
        )

    def write_eddy(self, eddy: Eddy) -> Path:
        """Write an Eddy to 03-Eddies/.

        A short summary body describing the eddy's fragment count and
        bridged threads is rendered automatically.

        Args:
            eddy: The Eddy model to write.

        Returns:
            Path to the written (or existing duplicate) markdown file.
        """
        target_dir = self.vault_path / _EDDIES_RELPART
        return self._write_model(
            eddy,
            target_dir,
            body=_render_eddy_body(eddy),
            # Suggested by Obsidian while its owner types, and read by Creek's
            # own link index. What a link opens is the file's name.
            extra_frontmatter={"aliases": [eddy.title]},
            record_digest=True,
        )

    def write_praxis(
        self,
        praxis: Praxis,
        *,
        privacy_tier: PrivacyTier | None = None,
        derived_by: str | None = None,
        body: str | None = None,
    ) -> Path:
        """Write a Praxis to 04-Praxis/{type}/.

        Maps praxis_type to subfolder: habit/practice -> Daily,
        framework/commitment -> Seasonal, insight -> Situational.
        Without a *body*, a one-line summary is rendered.

        Args:
            praxis: The Praxis model to write.
            privacy_tier: The tier the page inherits from its sources, stamped
                as ``privacy_tier`` frontmatter (#2122). :class:`Praxis` has no
                such field, so a page compiled from fragment text carries its
                source's tier only when the caller passes it here.
            derived_by: What derived the page, stamped as
                :data:`PRAXIS_DERIVED_BY_KEY` (#2183); ``None`` stamps nothing,
                which a reader takes as keyword-derived.
            body: What the page says.

        Returns:
            Path to the written (or existing duplicate) markdown file.
        """
        subfolder = praxis_subfolder(str(praxis.praxis_type))
        target_dir = self.vault_path / _PRAXIS_RELPART / subfolder
        stamps: dict[str, object] = {}
        if privacy_tier is not None:
            stamps["privacy_tier"] = privacy_tier.value
        if derived_by is not None:
            stamps[PRAXIS_DERIVED_BY_KEY] = derived_by
        extra: dict[str, object] | None = stamps or None
        return self._write_model(
            praxis,
            target_dir,
            body=_render_praxis_body(praxis) if body is None else body,
            extra_frontmatter=extra,
        )

    def write_decision(self, decision: Decision) -> Path:
        """Write a Decision to 08-Decisions/{status}/.

        Active statuses (sensing, deliberating, committing) go to
        Active/. Completed statuses (enacted, reflecting) go to Archive/.
        A short summary body is rendered automatically.

        Args:
            decision: The Decision model to write.

        Returns:
            Path to the written (or existing duplicate) markdown file.
        """
        subfolder = (
            _ACTIVE_DECISION_SUBFOLDER
            if str(decision.status) in _ACTIVE_DECISION_STATUSES
            else _ARCHIVED_DECISION_SUBFOLDER
        )
        target_dir = self.vault_path / _DECISIONS_RELPART / subfolder
        return self._write_model(
            decision,
            target_dir,
            body=_render_decision_body(decision),
        )

    def write_any(self, model: BaseModel) -> Path:
        """Dispatch to the appropriate write method based on the model's type field.

        Inspects the ``type`` attribute of the model and calls the
        corresponding ``write_*`` method.

        .. note::

            For ``Fragment`` models this dispatch path produces a
            **header-only** vault file because there is no body to
            forward through the generic ``BaseModel`` signature. The
            primary ingestion path bypasses ``write_any`` and calls
            :meth:`write_fragment` directly with the converted Markdown
            body. Reach for ``write_any`` only when you genuinely have
            no body — e.g. compaction tooling that re-writes existing
            metadata blobs.

        Args:
            model: A Pydantic model with a ``type`` field.

        Returns:
            Path to the written (or existing duplicate) markdown file.

        Raises:
            ValueError: If the model's type is not recognised.
        """
        type_field = getattr(model, "type", None)
        dispatch: dict[str, Callable[..., Path]] = {
            "fragment": self.write_fragment,
            "thread": self.write_thread,
            "eddy": self.write_eddy,
            "praxis": self.write_praxis,
            "decision": self.write_decision,
        }
        writer = dispatch.get(str(type_field))
        if writer is None:
            msg = f"Unsupported model type: {type_field}"
            raise ValueError(msg)
        return writer(model)

    def _write_model(
        self,
        model: BaseModel,
        target_dir: Path,
        *,
        body: str = "",
        extra_frontmatter: dict[str, object] | None = None,
        record_digest: bool = False,
    ) -> Path:
        """Serialise a model to markdown with YAML frontmatter and write to disk.

        Uses the per-directory ID index for O(1) duplicate detection,
        creates the file atomically via ``O_CREAT | O_EXCL`` to prevent
        concurrent writers from clobbering each other, and updates the
        index transactionally before logging provenance.

        Args:
            model: The Pydantic model to serialise.
            target_dir: The vault directory to write the file to.
            body: Markdown body to render below the frontmatter block.
            extra_frontmatter: Optional non-model keys merged into the YAML
                frontmatter, such as ``aliases``. Keys here override
                model-dumped keys of the same name.
            record_digest: Whether to stamp the page with a digest of itself,
                so a later edit by its owner can be told (#1381).

        Returns:
            Path to the written (or existing duplicate) file.
        """
        model_id: str = getattr(model, "id", "")

        # Both locks are held across the whole write — duplicate check,
        # file creation, index append, and provenance append. Narrowing
        # the critical section would re-introduce the TOCTOU between
        # ``_find_existing_locked`` and ``_atomic_create`` that BUG-006
        # was filed to close. The id verification and any index repair
        # ``_find_existing_locked`` performs (#1083) run inside this same
        # critical section, so a repaired mapping cannot be raced by a
        # concurrent write between the re-resolution and the file creation.
        #
        # The outer lock is the cross-*process* half BUG-006 declared out
        # of scope and #1603 closed: ``self._lock`` belongs to this
        # instance, and ``run_ingest`` builds a fresh VaultWriter per
        # call, so two overlapping runs never shared it — not across
        # processes, and not even across two threads of the ``/v1``
        # threadpool. Measured before the fix, two overlapping ingests of
        # one six-unit corpus produced twelve notes carrying six ids.
        # Order is always vault_lock-then-self._lock, here and in
        # ``_update_existing``, so the pair cannot invert. Since #1621 the
        # rule has a second clause, for the callers that cannot know which
        # key they need until they are already inside ``self._lock``: a
        # lookup probes write-forbidden, *releases* ``self._lock``, and only
        # then takes the pair in order and asks again
        # (``_find_existing_unlocked``). Reaching for ``vault_lock`` from
        # inside ``self._lock`` instead does not deadlock — the polled lock
        # resolves it by timing the loser out after
        # ``DEFAULT_LOCK_TIMEOUT_SECONDS`` and raising
        # ``VaultLockTimeoutError`` out of a read-only lookup — which is why
        # the rule is "never invert", not "never invert or you will hang".
        with vault_lock(self._index_lock_path(target_dir)), self._lock:
            existing = self._find_existing_locked(model_id, target_dir)
            if existing is not None:
                return existing

            target_dir.mkdir(parents=True, exist_ok=True)
            base_name = self._compute_base_name(model)

            data = model.model_dump(mode="json")
            if extra_frontmatter:
                data.update(extra_frontmatter)
            post = frontmatter.Post(content=body, **data)
            content = frontmatter.dumps(post)
            if record_digest:
                content = stamp(content.encode("utf-8")).decode("utf-8")

            file_path = self._atomic_create(
                target_dir,
                base_name,
                content,
                expected_id=model_id,
            )

            # Update the in-memory + on-disk index transactionally with
            # the file write so a follow-up call (or a fresh process)
            # finds the entry without a directory rescan. Re-using
            # ``_load_index_locked`` rather than indexing
            # ``self._dir_indexes`` directly keeps the cache-population
            # contract local — the dup-check above happened to load
            # it, but a future refactor that skips the dup-check
            # branch would otherwise hit a ``KeyError`` here.
            index = self._load_index_locked(target_dir)
            # In-memory first, on-disk second — deliberate, and preserved
            # by #1120. ``_atomic_create`` above already put the note on
            # disk, so a torn append leaves this process resolving the
            # id correctly and a fresh process recovering it from the
            # damage rescan rather than minting a duplicate.
            index[model_id] = file_path.name
            self._append_index_entry(target_dir, model_id, file_path.name)
            if getattr(model, "type", "") == "fragment":
                # The sidecar index (#2199), in the same locked section.
                index_fragment_written(file_path)

            self._log_provenance_locked(
                model_id,
                str(getattr(model, "type", "")),
                file_path,
            )
        return file_path

    def _find_existing_locked(
        self,
        model_id: str,
        target_dir: Path,
    ) -> Path | None:
        """Return the path of an existing file for *model_id*, or ``None``.

        Caller must hold ``vault_lock(self._index_lock_path(target_dir))``
        **and** ``self._lock``, in that order. This is the write-permitted
        locator: it may repair a mismatched entry and it may persist a
        freshly rebuilt index, and since #1621 neither happens outside the
        directory key. A caller that holds no lock — every lookup-shaped
        entry point — uses :meth:`_find_existing_unlocked` instead, which
        probes without writing and re-enters here only once a write is
        proven necessary.

        Loads (and caches) the per-directory index on first access;
        rebuilds it from a directory scan if the index file is missing or
        corrupt so existing vaults remain compatible.

        The index is a claim, not evidence: a stale or poisoned entry
        names a file belonging to a *different* id, and every caller of
        this locator then acts on that foreign file — rewriting it
        (:meth:`update_fragment`), dropping a new fragment as a false
        duplicate (:meth:`_write_model`), or moving and unlinking it
        (:meth:`tomb_fragment` / :meth:`restore_fragment`). So a located
        file is verified against its own frontmatter before it is
        returned, and a mismatch re-resolves through
        :meth:`_repair_index_locked` (#1083).

        Cost and the rejected memo:

        - Exactly one :func:`_declared_id` per index **hit**, none per
          miss, so no directory scan enters the steady-state path.
          Measured by call-counting a real unchanged re-ingest: 400
          units produced 400 reads before this verification existed and
          400 after — one per hit, not one per lookup.
        - That read is the bounded byte-scan #1543 called for, and it is
          now the cheapest of the three candidates rather than the
          middle one. Measured on a 2622-byte fragment with 20 header
          keys, best of five runs of 2000 iterations:
          ``frontmatter.load`` 94.1 us,
          :func:`creek.vault.links.read_header_meta` 695.7 us, the
          byte-scan 29.9 us. Verification therefore costs about 2.2 s
          *less* on a full 35 000-fragment sweep than it did when it
          parsed the whole header, and it no longer loses a file whose
          header carries one unparseable line.
        - Re-parsing the header with ``yaml.safe_load`` remains rejected:
          ``frontmatter.load`` resolves libyaml's C loader, while a
          hand-rolled ``safe_load`` of the same block runs on the
          pure-Python one and measured several times slower. The scan
          beats both by not invoking YAML at all on the common shapes,
          and defers to ``frontmatter.load`` on the exotic ones so the
          two readers keep agreeing file for file.
        - An mtime/size memo of the verification result was deliberately
          **rejected**: memoising the check reintroduces "trust a cache
          instead of the artifact" one level down — the exact defect
          being closed — and buys nothing on a cold-process sweep, where
          each path is visited exactly once.
        - The repair appends a single later-wins line and repairs only
          the requested id; other stale ids self-heal on first access.
          This is not a full index rebuild.

        Args:
            model_id: The ID to search for.
            target_dir: The directory to search in.

        Returns:
            The path to the existing file — returned only when that
            file's own frontmatter declares *model_id*. ``None`` if the
            id is not indexed, the indexed path no longer exists on
            disk, or the indexed path declares a different id and no
            live file in *target_dir* declares this one.

        Raises:
            ValueError: If a repaired index entry exceeds
                :data:`_PIPE_BUF_BYTES` when encoded — see
                :meth:`_append_index_entry`. A lookup-shaped method can
                therefore raise, because a mismatch persists its repair.
            OSError: If persisting a repaired entry fails to write — same
                origin, same reason it can escape a lookup. Since #1120
                the partial record such a failure leaves behind is
                self-terminating, so a torn repair no longer damages the
                index it was repairing.
        """
        return self._lookup_locked(model_id, target_dir, may_write=True).path

    def _find_existing_unlocked(self, model_id: str, target_dir: Path) -> Path | None:
        """Locate *model_id* in *target_dir* from a caller holding no lock (#1621).

        The lookup half of the house order. ``vault_lock`` is not
        reentrant and the order is always
        ``vault_lock``-then-``self._lock``, so a lookup cannot simply take
        the directory key from inside the index critical section — that
        inverts the pair, and the inversion does not hang, it burns
        :data:`creek._fslock.DEFAULT_LOCK_TIMEOUT_SECONDS` and then raises
        :class:`~creek._fslock.VaultLockTimeoutError` out of a read-only
        call. Instead the probe runs write-forbidden under ``self._lock``
        alone; only if it reports a write is owed does this method drop
        that lock, take both in the correct order, and ask again.

        The laziness is load-bearing, not an optimisation.
        :func:`creek._fslock.vault_lock` creates its lock file *and*
        ``mkdir``s the parent, and :meth:`_fragment_search_dirs`
        deliberately visits declared-but-absent platform subfolders — so
        taking the key before a write is proven necessary would litter the
        operator's vault with directories and lock files on a lookup that
        found nothing, which is exactly what #1332 and #1611 closed.

        The re-ask is not a formality either: between the two the index
        may have been repaired by whoever held the key, so the locked pass
        refreshes the cache (#1603) and re-verifies before writing
        anything.

        Args:
            model_id: The ID to search for.
            target_dir: The directory to search in.

        Returns:
            The path to the existing file, or ``None`` — same contract as
            :meth:`_find_existing_locked`.

        Raises:
            creek._fslock.VaultLockTimeoutError: If another holder keeps
                the directory key for longer than the lock timeout, and
                only on the path where a write was owed.
        """
        with self._lock:
            located = self._lookup_locked(model_id, target_dir, may_write=False)
        if not located.owes_write:
            return located.path
        with vault_lock(self._index_lock_path(target_dir)), self._lock:
            return self._find_existing_locked(model_id, target_dir)

    def _lookup_locked(
        self,
        model_id: str,
        target_dir: Path,
        *,
        may_write: bool,
    ) -> _Located:
        """Resolve *model_id* in *target_dir*, writing only if permitted.

        Caller must hold ``self._lock``, and must additionally hold
        ``vault_lock(self._index_lock_path(target_dir))`` when *may_write*
        is ``True``. The single place that decides whether answering this
        id costs an index write: a mismatched entry needs a repair append,
        and an absent index file needs a cold persist. Both are declined
        rather than deferred silently, so :meth:`_find_existing_unlocked`
        can take the key and come back.

        Args:
            model_id: The ID to search for.
            target_dir: The directory to search in.
            may_write: Whether the caller holds the directory key and the
                index may therefore be written.

        Returns:
            The located path, or the fact that a write is owed. Never both.
        """
        view = self._load_index_view_locked(target_dir, may_write=may_write)
        if view.owes_write:
            return _Located(None, owes_write=True)
        index = view.entries
        filename = index.get(model_id)
        if filename is None:
            return _Located(None, owes_write=False)
        candidate = target_dir / filename
        if candidate.exists():
            if _file_declares_id(candidate, model_id):
                return _Located(candidate, owes_write=False)
            if not may_write:
                return _Located(None, owes_write=True)
            repaired = self._repair_index_locked(index, model_id, target_dir)
            return _Located(repaired, owes_write=False)
        # Stale entry — drop it from the in-memory cache so the next
        # write reuses the slot. The on-disk JSONL still contains the
        # stale line; it is harmless, because the next write appends a
        # new mapping that overrides it on rebuild, and since #1300
        # :meth:`compact_index` reclaims the space. Dropping it is a
        # cache edit, not an index write, so it is allowed either way.
        del index[model_id]
        return _Located(None, owes_write=False)

    def _repair_index_locked(
        self,
        index: dict[str, str],
        model_id: str,
        target_dir: Path,
    ) -> Path | None:
        """Re-resolve *model_id* by scanning *target_dir*, and persist the fix.

        Caller must hold ``vault_lock(self._index_lock_path(target_dir))``
        **and** ``self._lock``, in that order. Reached only when the
        indexed file exists but declares a different id, so the scan is
        paid once per poisoned entry rather than per lookup.

        Until #1621 this append was reachable from a caller holding only
        ``self._lock`` — every lookup-shaped entry point — and it was not
        the only one: :meth:`_load_index_locked`'s cold persist was a
        second, and a worse one, because a whole-file rename-into-place
        can replace a file another process just finished writing where a
        lost append costs a single line. Taking the key *here* was not
        available: the house order is ``vault_lock``-then-``self._lock``
        (see :meth:`_write_model`), and the naive inversion does not
        deadlock — it burns
        :data:`creek._fslock.DEFAULT_LOCK_TIMEOUT_SECONDS` and raises
        :class:`~creek._fslock.VaultLockTimeoutError` out of a read-only
        lookup, which is worse than the hazard it closes. So the decision
        moved outward instead: :meth:`_lookup_locked` reports that a write
        is owed and :meth:`_find_existing_unlocked` re-enters with both
        locks held. That is what makes #1300's compaction pass correct — a
        whole-file rewrite is only safe once every appender takes the key.

        The corrected mapping is persisted with
        :meth:`_append_index_entry`, never :meth:`_persist_full_index`:
        a whole-file rewrite from this process's in-memory snapshot
        would destroy every entry another process appended since this
        writer loaded the index. The append is later-wins and keeps the
        file append-only, so a fresh :class:`VaultWriter` resolves the
        id directly without repeating the scan.

        Args:
            index: The in-memory index for *target_dir*, mutated in place.
            model_id: The ID whose entry was found to be mis-mapped.
            target_dir: The directory to re-scan.

        Returns:
            The path of the file that genuinely declares *model_id*, or
            ``None`` when no live file in *target_dir* declares it.

        Raises:
            ValueError: If the repaired entry exceeds
                :data:`_PIPE_BUF_BYTES` when encoded.
            OSError: If the repaired entry cannot be written.

        Both propagate from :meth:`_append_index_entry`. The in-memory
        mapping is corrected *before* the append, so a failure to persist
        leaves this process holding ground truth and the on-disk index
        merely stale — a cost, not a correctness loss. Across processes
        the same holds since #1120: the torn record this path can leave
        is self-delimiting, and the unparseable line it forms is exactly
        the damage signal that makes the next load re-resolve by scan.
        """
        resolved = self._rebuild_index(target_dir).get(model_id)
        if resolved is None:
            del index[model_id]
            return None
        index[model_id] = resolved
        self._append_index_entry(target_dir, model_id, resolved)
        return target_dir / resolved

    def _find_existing(self, model_id: str, target_dir: Path) -> Path | None:
        """Return the path of an existing file for *model_id*, or ``None``.

        Retained for tests and tooling that introspect the writer
        without going through ``_write_model``. Delegates to
        :meth:`_find_existing_unlocked`, which takes whichever locks the
        answer turns out to need, so the caller does not have to know
        about the lock invariant — and, since #1621, so that a shim used
        from a caller holding nothing cannot be the way an index write
        escapes the directory key.

        Args:
            model_id: The ID to search for.
            target_dir: The directory to search in.

        Returns:
            The path to the existing file, or ``None`` if not found.
        """
        return self._find_existing_unlocked(model_id, target_dir)

    @staticmethod
    def _index_lock_path(target_dir: Path) -> Path:
        """Return the advisory lock file guarding *target_dir*'s index.

        Args:
            target_dir: The fragment directory being written into.

        Returns:
            The lock file path. It need not exist yet;
            :func:`creek._fslock.vault_lock` creates it and its parent.
        """
        return target_dir / INDEX_LOCK_FILENAME

    def _refresh_index_locked(
        self,
        target_dir: Path,
        cached: dict[str, str],
    ) -> dict[str, str] | None:
        """Fold anything appended since *cached* was built into it (#1603).

        Caller must hold ``self._lock``. This is what keeps a cached
        index honest about writes another process (or another
        :class:`VaultWriter` in this one) made after the cache was
        populated. Without it the fix for the write race would be half a
        fix: the lock makes each check-then-act atomic, but a writer
        answering from a snapshot taken before its partner's entries
        existed still concludes "not here" and creates a second file.

        Cheap by construction — the index is append-only in steady
        state, so the refresh reads only the bytes past the cursor,
        which after this writer's own last append is a single line.

        Args:
            target_dir: The directory whose index is cached.
            cached: The mapping to bring up to date, mutated in place so
                every holder of the same dict sees the new entries.

        Returns:
            *cached*, updated, when it could be brought current; ``None``
            when the caller must reload the index from scratch — the file was
            atomically replaced, shrank, the tail would not parse, or the
            previous load was damaged and its mapping outranks what the file
            claims.
        """
        cursor = self._index_cursors.get(target_dir)
        if cursor is None:
            return None
        size, identity = self._index_state(target_dir)
        if identity != cursor.identity:
            return None
        if size == cursor.consumed:
            # Includes "absent then, absent now" (both ``_NO_INDEX_FILE``),
            # which is what keeps #1332's empty-directory memo intact.
            return cached
        if min(size, cursor.consumed) < 0 or size < cursor.consumed:
            return None
        if not cursor.incremental:
            return None
        appended = self._read_index_tail(
            target_dir / INDEX_FILENAME,
            cursor.consumed,
            expected_identity=identity,
        )
        if appended is None:
            return None
        cached.update(appended)
        self._index_cursors[target_dir] = _IndexCursor(
            size,
            incremental=True,
            identity=identity,
        )
        return cached

    @staticmethod
    def _index_state(target_dir: Path) -> tuple[int, tuple[int, int] | None]:
        """Return the index byte size and its atomic-replacement generation."""
        try:
            stat = (target_dir / INDEX_FILENAME).stat()
        except OSError:
            return _NO_INDEX_FILE, None
        return stat.st_size, (stat.st_dev, stat.st_ino)

    @staticmethod
    def _index_size(target_dir: Path) -> int:
        """Return the byte size of *target_dir*'s index file.

        Args:
            target_dir: The directory whose index is being measured.

        Returns:
            The size in bytes, or :data:`_NO_INDEX_FILE` when the file
            does not exist or cannot be stat'ed. The sentinel is negative
            so it can never collide with a real size, which lets one
            equality test cover "unchanged" for both a present and an
            absent index.
        """
        return VaultWriter._index_state(target_dir)[0]

    @staticmethod
    def _read_index_tail(
        index_path: Path,
        offset: int,
        *,
        expected_identity: tuple[int, int] | None,
    ) -> dict[str, str] | None:
        """Parse the index records written past *offset*.

        Args:
            index_path: The ``.id-index.jsonl`` file.
            offset: Byte position the previous parse stopped at. Every
                record is framed with a leading newline
                (:meth:`_append_index_entry`), so a read resuming at a
                record boundary always starts on a self-delimiting line.
            expected_identity: Generation the cached mapping was read from.

        Returns:
            The mappings the tail declares, or ``None`` when the tail
            could not be read or did not parse cleanly — in which case
            the caller falls back to a full load, which owns the damage
            recovery.
        """
        try:
            with index_path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                if (stat.st_dev, stat.st_ino) != expected_identity:
                    return None
                handle.seek(offset)
                raw = handle.read().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        load = VaultWriter._parse_index_text(raw)
        if load.damaged:
            return None
        return load.entries

    def _load_index_locked(self, target_dir: Path) -> dict[str, str]:
        """Return the cached per-directory index, loading it if needed.

        Caller must hold ``vault_lock(self._index_lock_path(target_dir))``
        **and** ``self._lock``: this is the write-permitted spelling, and
        the cold rebuild below persists. A caller holding only
        ``self._lock`` uses
        ``_load_index_view_locked(..., may_write=False)`` instead (#1621).

        On first access for *target_dir* the index is reconstructed from
        the JSONL file (later entries overwrite earlier ones, so the
        last successful write wins). If the JSONL file is missing the
        index is rebuilt by scanning the directory's ``.md`` files and
        the result is persisted so subsequent processes skip the scan —
        **unless the rebuild found nothing**, in which case nothing is
        written (#1332). A memo of "no ids here" saves a glob over an
        empty directory and costs a file created in the operator's vault
        by a *lookup*; the sole caller that reached this path with an
        empty directory was the tomb scan, which left a trail of zero-byte
        ``.id-index.jsonl`` files behind every miss. Re-globbing an empty
        directory once per :class:`VaultWriter` is the cheaper side of that
        trade, and it keeps :meth:`find_fragment` from *creating* anything
        in a directory it only asked about. It does not make that method
        read-only — the persist below, and the repair in
        :meth:`_repair_index_locked`, are both reachable from a lookup,
        which is why #1621 put them under the directory key rather than
        pretending they were not there.
        Pre-existing zero-byte index files stay valid: they parse to the
        same empty mapping a rescan produces.

        When the JSONL file is *present but damaged* — an unparseable
        line, or a file that cannot be read at all — the mappings it
        failed to yield are re-derived by scanning the directory (#1120).
        Without that, a mapping lost to a torn append was permanent: a
        rescan only ever ran when the file was missing, so an id absent
        from a present index was never re-resolved and the next write
        minted a second file for it.

        Precedence on the recovery path is **scan wins**: any id a live
        file declares takes the on-disk truth, and the parsed JSONL
        entries only fill gaps the scan cannot see (an id whose file
        was tombed, or whose frontmatter the scanner declines). The
        direction matches :meth:`_repair_index_locked`, which also
        prefers what the directory says over what the index claimed —
        though that method resolves *purely* by scan and drops the id
        when the scan misses, where this one keeps the parsed entry as a
        fallback rather than discarding a mapping it cannot disprove.
        Letting the parsed value win instead would preserve a mapping the
        scan just disproved, and every later lookup would pay
        verification, a second scan and a repair append to arrive at the
        answer this load already had.

        The recovery never calls :meth:`_persist_full_index`: a
        whole-file rewrite from this process's snapshot would destroy
        entries another process appended. The recovered index is cached
        in ``self._dir_indexes``, so the scan is paid at most once per
        directory per :class:`VaultWriter` instance — not once per
        process, since a caller that builds several writers pays it once
        for each.

        Args:
            target_dir: The directory whose index is wanted.

        Returns:
            The ``{id: filename}`` mapping, cached for this writer.
        """
        return self._load_index_view_locked(target_dir, may_write=True).entries

    def _load_index_view_locked(
        self,
        target_dir: Path,
        *,
        may_write: bool,
    ) -> _IndexView:
        """Load *target_dir*'s index, declining the cold persist if forbidden.

        Caller must hold ``self._lock``, and must additionally hold
        ``vault_lock(self._index_lock_path(target_dir))`` when *may_write*
        is ``True``. See :meth:`_load_index_locked` for what the load
        itself does and why; this wrapper exists only to make the one
        *write* on that path — the persist of a freshly rebuilt index —
        conditional on holding the directory key (#1621).

        Declining does **not** cache. That is the whole point: caching the
        rebuilt mapping and its cursor would make the caller's second,
        locked load answer from the snapshot with "nothing changed" and
        skip the persist forever, which is the rejected
        "just stop persisting from lookups" answer wearing a cache. The
        cost of not caching is one extra directory scan, paid once, on a
        directory that has no index file yet.

        Args:
            target_dir: The directory whose index is wanted.
            may_write: Whether the caller holds the directory key.

        Returns:
            The mapping, and whether a persist was owed and declined.
        """
        cached = self._dir_indexes.get(target_dir)
        if cached is not None:
            refreshed = self._refresh_index_locked(target_dir, cached)
            if refreshed is not None:
                return _IndexView(refreshed, owes_write=False)
        index_path = target_dir / INDEX_FILENAME
        incremental = True
        if index_path.exists():
            load = self._read_index_records(index_path)
            index = load.entries
            consumed = load.consumed
            identity = load.identity
            if load.damaged:
                index = self._recover_damaged_index(index_path, target_dir, load)
                incremental = False
        else:
            index = self._rebuild_index(target_dir) if target_dir.is_dir() else {}
            if index and not may_write:
                return _IndexView(index, owes_write=True)
            if index:
                self._persist_full_index(target_dir, index)
            # Measured *after* the optional persist, so the freshly
            # written file is already accounted for and the very next
            # lookup does not re-read what this call just produced.
            consumed, identity = self._index_state(target_dir)
        self._dir_indexes[target_dir] = index
        self._index_cursors[target_dir] = _IndexCursor(
            consumed,
            incremental,
            identity,
        )
        return _IndexView(index, owes_write=False)

    @staticmethod
    def _recover_damaged_index(
        index_path: Path,
        target_dir: Path,
        load: _IndexLoad,
    ) -> dict[str, str]:
        """Re-derive a damaged index by scanning *target_dir* (#1120).

        Args:
            index_path: The damaged JSONL file, named in the warning.
            target_dir: The directory whose ``.md`` files are the truth.
            load: The partial parse, whose surviving entries fill any
                gap the scan cannot see.

        Returns:
            The merged index, with the disk scan taking precedence.

        Recovery is in-memory only: persisting it would be the whole-file
        rewrite this module refuses everywhere else, so the damage — and
        this scan — used to be permanent, paid by every process that
        opened the directory. Since #1300 the fix is
        :meth:`compact_index`, which makes the same merge durable because
        it holds the directory key while it writes.
        """
        logger.warning(
            "index %s has %d unparseable line(s)%s; re-resolving by directory scan",
            index_path,
            load.torn_lines,
            " and could not be read" if load.read_failed else "",
        )
        recovered = VaultWriter._rebuild_index(target_dir)
        for model_id, filename in load.entries.items():
            recovered.setdefault(model_id, filename)
        return recovered

    @staticmethod
    def read_index(directory: Path) -> dict[str, str]:
        """Return *directory*'s ``{id: filename}`` index, strictly read-only.

        The public, side-effect-free view of one ``.id-index.jsonl``
        (#2124): unlike :meth:`find_fragment` it never repairs, persists or
        locks anything, so a read-only surface such as
        ``GET /v1/pipeline/status`` can resolve ids to files without
        writing into the vault. An absent or unreadable index is ``{}``,
        and a mapping is a hint, not proof: the caller checks the file.

        Args:
            directory: A fragment directory.

        Returns:
            The parsed mappings; later entries win.
        """
        return VaultWriter._load_index_file(directory / INDEX_FILENAME)

    @staticmethod
    def _load_index_file(index_path: Path) -> dict[str, str]:
        """Parse a JSONL index file into ``{id: filename}``.

        Malformed lines are skipped so a partial write under crash
        cannot poison the rest of the index. Later entries overwrite
        earlier ones — appending an entry for an existing id therefore
        rewrites the mapping in-place.

        Reports only the mappings. Callers that must also know whether
        the file was *intact* — and therefore whether the mappings are
        complete — use :meth:`_read_index_records` instead.
        """
        return VaultWriter._read_index_records(index_path).entries

    @staticmethod
    def _read_index_records(index_path: Path) -> _IndexLoad:
        """Parse a JSONL index file, reporting damage alongside the entries.

        Only two outcomes count as damage, because only they mean a
        mapping that *should* be here is missing: a failure to read or
        decode the file at all, and a ``json.JSONDecodeError`` (a torn
        record, per #1120). A line that parses as valid JSON but is not
        a ``{id: str, filename: str}`` object is *not* damage — it is a
        well-formed line the schema declines, and treating it as damage
        would buy a directory-wide scan for a file that is perfectly
        intact.

        ``UnicodeDecodeError`` joins ``OSError`` in the read guard. Our
        own writers can only emit ASCII (``json.dumps`` escapes
        non-ASCII by default), so a torn append cannot split a
        multi-byte character — but a hand-edited or externally corrupted
        index can still be undecodable, and letting that escape would
        take down every vault write into the directory rather than
        costing one directory scan.

        Args:
            index_path: The ``.id-index.jsonl`` file to parse.

        Returns:
            An :class:`_IndexLoad` holding the parsed mappings, the
            count of unparseable lines, whether the read failed, and how
            many bytes of the file the parse accounted for.
        """
        try:
            with index_path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                raw = handle.read().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return _IndexLoad(
                {},
                0,
                read_failed=True,
                consumed=_NO_INDEX_FILE,
                identity=None,
            )
        return VaultWriter._parse_index_text(raw)._replace(
            identity=(stat.st_dev, stat.st_ino)
        )

    @staticmethod
    def _parse_index_text(raw: str) -> _IndexLoad:
        """Parse index records out of already-read JSONL text.

        Split from :meth:`_read_index_records` so the incremental
        refresh (#1603) can apply the identical parse — same blank-line
        framing, same torn-record accounting — to the *tail* of a file
        rather than to the whole of it. Two parsers would be two chances
        to disagree about what a record is.

        Args:
            raw: The decoded text to parse.

        Returns:
            The parse outcome, with ``consumed`` set to the UTF-8 byte
            length of *raw* — the cursor a later refresh resumes from.

        """
        index: dict[str, str] = {}
        torn_lines = 0
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                # Load-bearing for the #1120 framing: every appended
                # record opens with its own newline, so a healthy file
                # carries a blank line before each one. Dropping this
                # skip would make every index written after #1120 look
                # damaged.
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError:
                torn_lines += 1
                continue
            if not isinstance(entry, dict):
                continue
            mid = entry.get("id")
            filename = entry.get("filename")
            if isinstance(mid, str) and isinstance(filename, str):
                index[mid] = filename
        return _IndexLoad(
            index,
            torn_lines,
            read_failed=False,
            consumed=len(raw.encode("utf-8")),
            identity=None,
        )

    @staticmethod
    def _rebuild_index(target_dir: Path) -> dict[str, str]:
        """Scan *target_dir* for ``.md`` files and rebuild the ID index.

        Reads each file through :func:`_declared_id`, the same reader
        :func:`_file_declares_id` uses. That is what makes the scanner
        and the verifier agree by construction rather than by keeping
        two guard tuples in step, and it is why a note whose header the
        YAML parser rejects is now *re-resolvable* rather than lost:
        the id line beside the broken one is still readable text (#1543).

        A sibling that genuinely declares no id — a non-fragment, a
        corrupt ``_author.md`` manifest — is still skipped rather than
        crashing the rebuild for the whole directory (#470, #1475).

        A file whose ``id`` YAML types as something *other* than ``str``
        (``id: 12345`` resolves to an ``int``) is also skipped, and that
        is a decision rather than an omission: normalising it to
        ``"12345"`` would merge two identities the vault never said were
        the same. #1291 settled it as "report, do not normalise", and
        the report is :mod:`creek.lint.checks.nonstring_id`.

        Args:
            target_dir: The directory to scan.

        Returns:
            The ``{id: filename}`` mapping the directory's own files declare.
        """
        index: dict[str, str] = {}
        if not target_dir.is_dir():
            return index
        for md_file in target_dir.glob("*.md"):
            mid = _declared_id(md_file)
            if mid is not None:
                index[mid] = md_file.name
        return index

    @staticmethod
    def _persist_full_index(target_dir: Path, index: dict[str, str]) -> None:
        """Atomically write a fresh JSONL index file from *index*.

        Used only on first-time index construction (scanning a vault
        that predates the index file), and only when that scan found at
        least one id — see :meth:`_load_index_locked` for why an empty
        rebuild must not be memoised (#1332). Steady-state updates use
        :meth:`_append_index_entry`, which is O(1) per write, and the
        maintenance rewrite in :meth:`compact_index` shares this method's
        serialiser rather than its ``mkdir``-and-write.

        Args:
            target_dir: The directory whose index file to write.
            index: The mapping to serialise.
        """
        target_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            target_dir / INDEX_FILENAME,
            VaultWriter._render_index(index),
        )

    @staticmethod
    def _render_index(index: dict[str, str]) -> str:
        """Serialise *index* as the entire content of a JSONL index file.

        One serialiser for both whole-file writers —
        :meth:`_persist_full_index` and :meth:`compact_index` — so a
        compacted file is byte-identical to a freshly built one and the
        two can never drift into disagreeing about the record shape.

        Args:
            index: The ``{id: filename}`` mapping to render.

        Returns:
            The file content: one sorted JSON object per line, each
            newline-terminated. Unlike :meth:`_append_index_entry` there
            is no *leading* newline per record — this content is written
            by rename-into-place and can never tear, so it needs no
            self-delimiting frame. Blank-line tolerance in
            :meth:`_parse_index_text` is what lets the two shapes share
            one parser.
        """
        return "".join(
            json.dumps({"id": mid, "filename": filename}, sort_keys=True) + "\n"
            for mid, filename in sorted(index.items())
        )

    @staticmethod
    def _append_index_entry(target_dir: Path, model_id: str, filename: str) -> None:
        """Append a single ``{id, filename}`` JSON line to the index.

        Uses ``O_APPEND`` so concurrent appenders cannot interleave
        partial writes — POSIX guarantees this only for writes up to
        :data:`_PIPE_BUF_BYTES`, so the encoded line size is checked
        before the write to make a regression (e.g. an unusually long
        fragment ID or filename) fail loudly rather than risk silent
        interleaving.

        The line is drained through :func:`creek._fsio.write_all`, so an
        ordinary short ``write(2)`` no longer leaves half a JSON line at
        the tail (#987).

        Each record is framed as ``\\n{json}\\n`` — a newline on *both*
        sides, so it is self-delimiting at its start as well as its end
        (#1120). ``O_APPEND`` writes land at EOF with no separator the
        filesystem supplies, so a record that ends but does not begin
        with a newline is silently concatenated onto whatever remnant
        precedes it; the merged line is not valid JSON and takes the
        innocent record down with the torn one. The leading newline
        terminates any remnant, so a tear costs at most its own entry.
        Both newlines are kept deliberately: leading-only is a byte
        cheaper, but a mixed-version straddle — old code appending
        ``{b}\\n`` straight after a new-code ``\\n{a}`` — would merge the
        two and reintroduce the defect on live vault data.

        The framing needs no migration. :meth:`_read_index_records`
        already skips blank lines, so pre-#1120 files (and the
        :meth:`_persist_full_index` output, which renames atomically and
        can never tear) keep parsing byte-for-byte unchanged.

        This method does **not** ``fsync``, unlike
        :meth:`creek.audit.AuditLog.append`. The index is a
        reconstructible cache, not a ledger: losing an unsynced tail to
        a power cut costs a directory scan, not data.

        That claim needs **two** paired recoveries, and until #1299 it
        only had one. :meth:`_load_index_locked` covers the *torn* append
        — an unparseable line makes the load re-derive by scanning the
        directory. It does not cover the *stalled* one: the ``O_CREAT``
        below runs before :func:`~creek._fsio.write_all`, so a drain that
        makes no progress leaves an index that is present, parses
        cleanly and carries no torn line. It looks intact and is merely
        short one mapping, so no recovery keyed on
        :attr:`_IndexLoad.damaged` fires. The second recovery is in
        :meth:`_atomic_create`, which verifies a colliding filename
        against the id being written rather than assuming a collision
        means a different fragment — see its *expected_id* argument.

        ``ftruncate``-back remains the rejected alternative: under
        concurrent ``O_APPEND`` writers the write offset is chosen
        atomically inside the syscall, so we never reliably learn our own
        start offset, and another appender may already have landed a
        complete line past ours that the truncation would destroy.

        Args:
            target_dir: Directory holding the index file.
            model_id: ID of the model being recorded.
            filename: Name of the markdown file that holds it.

        Raises:
            ValueError: If the encoded line exceeds :data:`_PIPE_BUF_BYTES`,
                which would void the ``O_APPEND`` atomicity guarantee.
                The check counts the two framing bytes, so the ceiling is
                honoured for what actually reaches the descriptor.
            OSError: If the line cannot be written in full. The partial
                record left at the tail is self-terminating, so it costs
                only itself; the id it named is re-resolved by scan on
                the next load (#1120).
        """
        target_dir.mkdir(parents=True, exist_ok=True)
        index_path = target_dir / INDEX_FILENAME
        encoded = (
            "\n"
            + json.dumps({"id": model_id, "filename": filename}, sort_keys=True)
            + "\n"
        ).encode("utf-8")
        if len(encoded) > _PIPE_BUF_BYTES:
            msg = (
                f"Index entry exceeds PIPE_BUF "
                f"({len(encoded)} > {_PIPE_BUF_BYTES} bytes); "
                "atomic O_APPEND cannot be guaranteed."
            )
            raise ValueError(msg)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        fd = os.open(str(index_path), flags, 0o644)
        try:
            write_all(fd, encoded)
        finally:
            os.close(fd)

    @staticmethod
    def _compute_base_name(model: BaseModel) -> str:
        """Return the filename stem for *model*: ``{date}-{title}``, mostly.

        A thread or an eddy is linked by its title from every note in it, and
        Obsidian opens the file with that name, so its title is its file's
        name (#2455).
        """
        date_str = _extract_date_str(model)
        title = getattr(model, "title", "")
        if isinstance(model, (Eddy, Thread)):
            return link_safe_name(title)[:_MAX_PAGE_NAME].strip() or date_str
        sanitized = _sanitize_title(title)
        return f"{date_str}-{sanitized}" if sanitized else date_str

    @staticmethod
    def _atomic_create(
        target_dir: Path,
        base_name: str,
        content: str,
        *,
        expected_id: str | None = None,
    ) -> Path:
        """Create ``target_dir/{base_name}.md`` atomically; retry with a counter.

        Uses ``O_CREAT | O_EXCL`` so two concurrent callers picking the
        same filename will not clobber each other — the second call
        increments a counter suffix and retries. The retry loop is
        capped at :data:`_MAX_FILENAME_COLLISION_RETRIES` so a runaway
        contention pattern surfaces as a loud ``RuntimeError`` rather
        than spinning forever.

        The create-and-drain step is :func:`creek._fsio.create_exclusive`,
        which writes the whole body even when ``write(2)`` goes short
        and unlinks the file if it cannot (#987).

        *expected_id* turns the collision into a **last check of the
        artifact** before a sibling is minted (#1299). The index is the
        only thing that normally answers "does this id already have a
        file?", and it can be silently short one mapping without ever
        looking damaged: :meth:`_append_index_entry` opens with
        ``O_CREAT`` before it writes, so a stalled drain leaves an index
        that is present, parses cleanly and carries no torn line — every
        recovery in :meth:`_load_index_locked` keys off
        :attr:`_IndexLoad.damaged`, which such a file is not. The id then
        resolves as "not indexed", this method finds the note already
        sitting on disk under the stem it wants, and the counter suffix
        turns a lost *cache line* into a duplicate *fragment* — with the
        fresh append leaving the index naming the duplicate and the
        original orphaned for good.

        So when the colliding file already declares the id being
        written, it *is* the file for that id and is returned as-is; the
        caller's normal post-create append then restores the missing
        mapping. Verification is confined to that case: a caller passing
        no *expected_id* — :meth:`_relocate_fragment_locked` — keeps the
        unconditional suffix stacking, because tombstones arriving in one
        flat sink from several platform subfolders collide as
        *strangers*, and reusing a stranger's file is the same data loss
        pointing the other way.

        Deliberately **not** a directory rescan: the check reads one
        candidate path that the failed create just proved exists, so the
        O(1) lookup stands and the everyday vanished-file miss still
        resolves without a scan.

        Args:
            target_dir: Directory the file will live in.
            base_name: Filename stem (without ``.md``).
            content: Full file contents to write.
            expected_id: The id the content declares, when the caller
                wants a colliding file that already declares it treated
                as a recovery rather than a collision. ``None`` keeps the
                pure allocate-a-fresh-name behaviour.

        Returns:
            The path of the created file, or of the pre-existing file
            that already declares *expected_id*.

        Raises:
            RuntimeError: If a unique filename cannot be obtained within
                :data:`_MAX_FILENAME_COLLISION_RETRIES` attempts.
            OSError: If the file was created but its contents could not
                be written in full. The partial file is unlinked, so a
                truncated note is never promoted to the real path.
        """
        encoded = content.encode("utf-8")
        for counter in range(_MAX_FILENAME_COLLISION_RETRIES):
            suffix = "" if counter == 0 else f"-{counter}"
            candidate = target_dir / f"{base_name}{suffix}.md"
            try:
                create_exclusive(candidate, encoded)
            except FileExistsError:
                if expected_id is not None and _declared_id(candidate) == expected_id:
                    return candidate
                continue
            return candidate
        msg = (
            f"Could not allocate a unique filename for '{base_name}.md' in "
            f"{target_dir} after {_MAX_FILENAME_COLLISION_RETRIES} attempts"
        )
        raise RuntimeError(msg)

    def _log_provenance_locked(
        self,
        model_id: str,
        model_type: str,
        file_path: Path,
    ) -> None:
        """Append a provenance entry to the JSONL processing log.

        Caller must hold ``self._lock`` (Batch E lock-to-call-site
        contract). The log is hash-chained JSONL via
        :class:`creek.audit.AuditLog` (Batch C) — flock + fsync +
        prev_hash chain — stored at
        ``00-Creek-Meta/Processing-Log/provenance.jsonl``. Reusing the
        single :attr:`_provenance_log` instance keeps the per-instance
        hash cache warm across the ingest loop so each append is O(1)
        rather than re-reading the growing log.

        Legacy ``provenance.json`` (a JSON array) is migrated forward
        in :meth:`__init__` via :func:`_migrate_legacy_provenance`, so
        this hot-path method does no per-write filesystem stat.

        Args:
            model_id: The ID of the written model.
            model_type: The type string of the written model.
            file_path: The path where the model was written.
        """
        self._provenance_log.append(
            {
                "id": model_id,
                "type": model_type,
                "path": str(file_path),
                "written_at": datetime.now(tz=UTC).isoformat(),
            },
        )
