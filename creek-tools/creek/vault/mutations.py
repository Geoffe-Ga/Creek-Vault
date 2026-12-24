"""One cross-process boundary for vault content mutations (#1799).

Journal upsert and withdrawal, document upload, classification, linking, and
compilation all load state before writing it.  If those paths use different
locks, a writer that loaded plaintext before withdrawal can commit it after
DELETE has already reported success.  Every such operation therefore holds the
lock returned by :func:`content_mutation_lock_path` across its complete
load-to-write window.

Two participants hold it for a gate rather than a write.  ``creek.upload``
holds it from its #970 overwrite gate through the ingest that gate admits
(#2069), and the per-entry classification read ``creek.classify.entry`` holds
it while it takes the one snapshot it both gates on and answers from (#2068):
each reads a privacy tier that classification rewrites under this lock, and
a tier read outside it can be stale by the time it is acted on.

Ingest joins the boundary at its **surfaces** (#2079): ``creek ingest`` and the
``creek sync`` Tier-A ingest (``creek.cli._run_ingest``), the ``creek.ingest``
MCP tool, and the ingest phase of a Drive sync, each of which writes
``01-Fragments``, its ledger and any tombs while classify or link could be
reading them.  They take the lock through :func:`hold_content_mutation`, never
inside :func:`creek.ingest.pipeline.run_ingest`: the lock is not reentrant, and
``creek.upload`` and ``creek.journal`` already call ``run_ingest`` while holding
it.  ``run_ingest`` and :class:`~creek.vault.writer.VaultWriter` therefore stay
lock-free, and whoever calls them owns the boundary.  A Drive sync nests this
lock inside its own ``gdrive.lock`` and around the ingest only, never around
the network download; no holder of this lock ever takes ``gdrive.lock``, so
the order is always connector first, content second.

The remaining ``01-Fragments`` writers joined in #2086, each at its surface
for the same reentrancy reason:

* the ``creek ingest`` vault migrations ``--pin-source-ids`` and
  ``--rewrite-source-paths`` (including their ``--dry-run``),
  ``--refresh-dates`` and ``--refresh-ai-chat`` hold it around their migration
  call, after the vault-exists check, so ``pin_ids``, ``source_path_rewrite``
  and ``refresh`` stay lock-free;
* ``creek process`` holds it across stages 2-4 (ingest, classify, vault
  write) in ``Pipeline.run`` and lets go before stage 5, whose ``run_link``
  takes it itself;
* the ``creek purge`` commands and the ``creek.purge.*`` MCP tools hold it
  around the engine call only — never across a confirmation prompt — and
  :class:`~creek.purge.engine.PurgeEngine` stays lock-free, because the
  ``/v1`` journal withdraw calls it while already holding the lock;
* :func:`creek.ingest.discord.write_fragments` is the one deliberate
  exception to "at the surface": it holds the lock itself, because it is the
  single writer for all three Discord paths (bot capture, Data Package, the
  exporter) and none of their callers holds it. Its callers must not.

The classify, link and compile engines take the lock through
:func:`hold_content_mutation` as well (#2087), so losing the acquisition race
on those paths is :class:`ContentMutationBusyError` and their CLI and sync
callers can tell it from a timeout raised mid-pass.  Manual review
(``creek.classify.review_runner``) keeps its raw acquisition on purpose: its
save path records the timeout as an ``OSError`` and lets the session continue.

A whole-vault classify or link pass does not hold the lock for its whole run
(#2202). It takes a :class:`ContentMutationHold` through
:func:`hold_content_mutation_in_batches`, loads one batch under it, lets go
for the model calls (or the embed batch, or the pure clustering) with
:meth:`ContentMutationHold.released`, and takes it back to write, re-checking
with :func:`file_fingerprint` that each fragment is still there and unchanged.
The linearization point a journal withdrawal needs therefore holds per batch:
a DELETE that lands while the lock is let go is either seen by the re-check
(nothing is written for the withdrawn fragment) or lands before the next batch
loads (which then never sees it). When the pass takes the lock back it defers
to any writer in this process already waiting for it, so a save waits for at
most one batch, not for the pass.

The filename is deliberately content-wide rather than journal-specific.  The
empty lock file contains no vault-derived data, and whole-vault erasure keeps
its inode so deleting a held pathname cannot split the critical section.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final, TypeAlias

from creek._fslock import VaultLockTimeoutError, vault_lock

if TYPE_CHECKING:
    from collections.abc import Iterator

CONTENT_MUTATION_LOCK_RELPATH: Final[Path] = Path(
    "00-Creek-Meta/locks/content-mutations.lock"
)
"""Relative path of the shared vault-content mutation lock."""

CONTENT_MUTATION_BUSY_REASON: Final[str] = "vault content mutation busy"
"""Content-free remote refusal for a bounded mutation-lock timeout."""

Fingerprint: TypeAlias = tuple[int, int, int]
"""A file's ``(inode, size, mtime_ns)``: what :func:`file_fingerprint` reads."""


def content_mutation_lock_path(vault_path: Path) -> Path:
    """Return the lock serialising load-to-write content operations.

    Args:
        vault_path: Root of the vault whose content may be mutated.

    Returns:
        The canonical cross-process lock path inside that vault.
    """
    return vault_path / CONTENT_MUTATION_LOCK_RELPATH


class ContentMutationBusyError(Exception):
    """Another writer held the content-mutation lock past the bounded wait.

    Raised only when *acquiring* the lock times out, so the guarded body never
    started and nothing was written.  Deliberately not a
    :class:`~creek._fslock.VaultLockTimeoutError`: a timeout raised *under* the
    hold (the writer's ``.id-index.lock``, say) can follow writes that already
    landed, and must keep propagating as itself rather than be reported as a
    vault nothing touched.  Keeping the two types disjoint also means no
    existing ``except VaultLockTimeoutError`` arm can swallow this one.
    """


@contextmanager
def hold_content_mutation(vault_path: Path) -> Iterator[None]:
    """Hold *vault_path*'s content-mutation lock for the block (#2079).

    Acquisition-only translation: a timeout while taking the lock becomes
    :class:`ContentMutationBusyError`; every exception the body raises,
    including a :class:`~creek._fslock.VaultLockTimeoutError` from a lock taken
    inside it, propagates unchanged.  The wait is the primitive's default
    (:data:`creek._fslock.DEFAULT_LOCK_TIMEOUT_SECONDS`), which is pinned below
    the ``/v1`` request deadline in one place.

    Args:
        vault_path: Root of the vault whose content the block mutates.

    Yields:
        Nothing. The block runs with the lock held.

    Raises:
        ContentMutationBusyError: If the lock was still held elsewhere when the
            bounded wait expired.
    """
    with ExitStack() as hold:
        try:
            hold.enter_context(vault_lock(content_mutation_lock_path(vault_path)))
        except VaultLockTimeoutError as exc:
            raise ContentMutationBusyError(CONTENT_MUTATION_BUSY_REASON) from exc
        yield


def file_fingerprint(path: Path) -> Fingerprint | None:
    """Return what tells *path*'s current contents from any later ones (#2202).

    A pass records this when it loads a fragment under the lock and compares
    it when it has taken the lock back to write: a different answer means the
    fragment was rewritten or withdrawn while the lock was let go, and what
    the pass computed from it must not be written. Every atomic rewrite
    replaces the inode, and an in-place write moves the size or the
    nanosecond mtime.

    Args:
        path: The file to fingerprint.

    Returns:
        ``(inode, size, mtime_ns)``, or ``None`` when *path* does not exist.
    """
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


class ContentMutationHold:
    """The content lock as a long pass holds it: let go between batches (#2202).

    Built only by :func:`hold_content_mutation_in_batches`, which takes the
    lock first. Every (re)acquisition defers to the writers already waiting
    in this process, so a pass that lets go and takes the lock straight back
    cannot jump the queue it just made.
    """

    def __init__(self, vault_path: Path) -> None:
        """Bind the hold to *vault_path*'s lock; nothing is taken yet.

        Args:
            vault_path: Root of the vault the pass mutates.
        """
        self._lock_path = content_mutation_lock_path(vault_path)
        self._stack: ExitStack | None = None

    @property
    def held(self) -> bool:
        """Whether the lock is held right now."""
        return self._stack is not None

    def take(self) -> None:
        """Take the lock, deferring to the writers already waiting for it.

        The wait is the primitive's bounded default, the same every writer
        gets, so no pass out-waits the ``/v1`` request deadline either.

        Raises:
            VaultLockTimeoutError: When the lock stayed held past the wait.
        """
        stack = ExitStack()
        stack.enter_context(vault_lock(self._lock_path, defer_to_waiters=True))
        self._stack = stack

    def let_go(self) -> None:
        """Release the lock if it is held."""
        stack, self._stack = self._stack, None
        if stack is not None:
            stack.close()

    @contextmanager
    def released(self) -> Iterator[None]:
        """Let go of the lock for the block, then take it back.

        Nothing the pass loaded may be written after this without being
        re-checked: a writer may have changed or withdrawn it meanwhile.

        Yields:
            Nothing. The block runs without the lock.

        Raises:
            VaultLockTimeoutError: When the lock could not be taken back
                within the bounded wait: a foreground writer held it that
                long. The pass may have written by then, so this is not a
                busy refusal; what it wrote is complete, and a resumed pass
                skips it.
        """
        self.let_go()
        try:
            yield
        finally:
            self.take()


@contextmanager
def hold_content_mutation_in_batches(
    vault_path: Path,
) -> Iterator[ContentMutationHold]:
    """Hold *vault_path*'s content lock for a pass that lets go between batches.

    The first acquisition answers exactly like :func:`hold_content_mutation`:
    losing it is :class:`ContentMutationBusyError` and the pass never started.
    After that the pass calls :meth:`ContentMutationHold.released` around its
    unlocked work, and a failure to take the lock back propagates as the
    :class:`~creek._fslock.VaultLockTimeoutError` it is.

    Args:
        vault_path: Root of the vault the pass mutates.

    Yields:
        The hold, taken.

    Raises:
        ContentMutationBusyError: If the lock was still held elsewhere when the
            first bounded wait expired.
    """
    hold = _taken_or_busy(ContentMutationHold(vault_path))
    try:
        yield hold
    finally:
        hold.let_go()


def _taken_or_busy(hold: ContentMutationHold) -> ContentMutationHold:
    """Take *hold* for a pass's start, translating a timeout into busy.

    Args:
        hold: The pass's hold, not yet taken.

    Returns:
        *hold*, taken.

    Raises:
        ContentMutationBusyError: If the bounded wait expired.
    """
    try:
        hold.take()
    except VaultLockTimeoutError as exc:
        raise ContentMutationBusyError(CONTENT_MUTATION_BUSY_REASON) from exc
    return hold
