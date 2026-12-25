"""Download what changed in Google Drive and file it, as one step (#1527, #2445).

``creek sync`` and the network's ``creek.drive.sync`` both do this, and it is
only safe done one way: the download and the ingest under one lock, the ingest
under the vault's content lock too, and a file that was fetched but not filed
kept for the next run.

Each file is filed on its own. A *directory* input is what makes
:func:`~creek.ingest.pipeline.tomb_missing_units` computable, and over a
partial Drive listing a gone set isn't one. No ``privacy_tier`` is passed: the
owner's mark or the content decides it, as for any other import.
"""

from __future__ import annotations

import json
import logging
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from creek._fsio import atomic_write_text
from creek._fslock import (
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    VaultLockTimeoutError,
    vault_lock,
)
from creek.ingest import (
    INGESTOR_REGISTRY,
    UnsupportedSourceError,
    gdrive,
    route_to_ingestor,
)
from creek.ingest.ledger import SourceLedger
from creek.ingest.pipeline import run_ingest
from creek.vault.mutations import ContentMutationBusyError, hold_content_mutation

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from creek.config import CreekConfig
    from creek.ingest.gdrive import DownloadResult, DriveClient, TokenInspection

logger = logging.getLogger(__name__)

_SYNC_LOCK_TIMEOUT_SECONDS: Final[float] = DEFAULT_LOCK_TIMEOUT_SECONDS
"""How long a queued sync waits for the running one before refusing.

Comfortably under the ``/v1`` request timeout
(:data:`~creek_mcp.httpapi.middleware.limits.DEFAULT_TIMEOUT_SECONDS`, 30 s)
so a caller that loses the race is told that another sync is running rather
than sitting on the connection for as long as that takes. That is the whole of the
bound on this path since #1109: sync is a write, so the request deadline
deliberately does not shed it, and this lock timeout is what keeps a queued
caller's wait finite.

An **alias**, not a second value (#1603). It was an independent ``10.0``
carrying the same justification the primitive's own default already
carried, so the two could drift and only one of them was pinned by a
test. The name survives because it is the seam the ``/v1`` busy-path
tests shorten; the number now has one home,
:data:`creek._fslock.DEFAULT_LOCK_TIMEOUT_SECONDS`, and
``tests/test_fslock.py`` pins every in-tree call site against the request
deadline in one place.
"""

DRIVE_LEDGER_SOURCE: Final[str] = "gdrive"
"""The ingest ledger a synced Drive file is recorded under.

Its own name rather than ``upload``'s, so a right-to-be-forgotten sweep, a
re-sync and an ordinary upload of the same document cannot collide on one
ledger key — and so an operator reading the ledger can tell which door a
fragment came through.
"""


class DriveSyncBusyError(Exception):
    """Another sync of this vault held ``gdrive.lock`` past the bounded wait.

    Raised only when *acquiring* the connector lock times out, so it can never
    be confused with a :class:`~creek._fslock.VaultLockTimeoutError` raised by
    a lock taken under it (#2079).
    """


class DriveReadError(Exception):
    """Drive couldn't be listed or read at all. Nothing was filed.

    Its text is what Drive or the network said, which can name the owner's
    files: print it to the owner, never to a remote caller.
    """


@dataclass
class DriveIntake:
    """What one sync fetched, and what became of it.

    Attributes:
        download: The files Drive offered: fetched, unchanged and failed.
        created: Notes written for the first time.
        updated: Notes rewritten because their file changed.
        unchanged: Notes that already said the same.
        unsupported: Fetched files of a kind no ingestor reads. They stay in
            the staging folder.
        errors: One line for each part of a file that couldn't be filed.
    """

    download: DownloadResult
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    unsupported: list[Path] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def drive_is_connected(token: TokenInspection) -> bool:
    """Report whether a sync can run with nobody there to sign in.

    Args:
        token: What the cached token file says of itself.

    Returns:
        ``True`` for a current token and for a lapsed one that carries a
        refresh token, which google-auth renews by itself.
    """
    return token.present and (token.valid is True or token.refreshable)


def drive_lock_path(vault_path: Path) -> Path:
    """Return the lock file that serialises Drive syncs of *vault_path*.

    Derived from the Drive ingest ledger's own path rather than spelled
    out, so the lock and the state it protects cannot drift apart: it is
    ``00-Creek-Meta/State/ingest/gdrive.lock`` beside
    ``…/gdrive.jsonl``.

    Naming the *connector* rather than the vault is the scoping decision
    for the **download**: this lock is contended only by two syncs of the
    same Drive into the same vault, which have no useful parallelism anyway
    — :meth:`~creek.ingest.gdrive.GoogleDriveDownloader.download_all` is a
    serial loop — so a journal write, an upload or a ``creek ingest`` never
    waits on a sync's network phase.

    The **ingest** phase is different (#2079). It writes ``01-Fragments``
    and its ledger, which is what ``creek classify`` and ``creek link``
    load and rewrite, so it additionally takes the vault content-mutation
    lock — and therefore waits on, and is waited on by, every other content
    writer for as long as the ingest runs. The order is always this lock
    first, the content lock second, and no content-lock holder ever takes
    this one, so the two cannot invert.

    Args:
        vault_path: Vault root.

    Returns:
        The lock file path. It need not exist yet.
    """
    return SourceLedger.path_for(vault_path, DRIVE_LEDGER_SOURCE).with_suffix(".lock")


def deferred_ingest_path(vault_path: Path) -> Path:
    """Return the sidecar listing staged files a refused sync could not ingest.

    Beside the Drive ledger and ``gdrive.lock``
    (``00-Creek-Meta/State/ingest/gdrive.pending.json``) and, like the ledger,
    only ever read or written under ``gdrive.lock``. Its suffix is not
    ``.jsonl``, so nothing that enumerates ledgers mistakes it for one.

    Args:
        vault_path: Vault root.

    Returns:
        The sidecar path. It need not exist.
    """
    return SourceLedger.path_for(vault_path, DRIVE_LEDGER_SOURCE).with_suffix(
        ".pending.json"
    )


def _staged_files(staging: Path) -> frozenset[Path]:
    """Snapshot every file currently staged under *staging*.

    Taken before a download so that a refused run can tell the files it
    *created* from the ones it overwrote (#2079). One ``stat`` per staged file,
    the same order of work the downloader's own skip check already does.

    Args:
        staging: Where the mirror lives.

    Returns:
        The staged files, spelled as the downloader spells them
        (``staging / relative path``), or an empty set before the first sync.
    """
    if not staging.is_dir():
        return frozenset()
    return frozenset(path for path in staging.rglob("*") if path.is_file())


def _confined_staged_file(staging: Path, entry: object) -> Path | None:
    """Return *entry* as a staged file, or ``None`` if it is not one.

    The sidecar lives in the vault rather than in code, so each entry is
    checked as untrusted: a relative POSIX path that resolves inside
    *staging* and names a file that is still there. A file a Drive deletion
    has since removed simply drops out, and so does an entry the OS cannot
    resolve at all.

    Args:
        staging: Where the mirror lives.
        entry: One decoded sidecar entry.

    Returns:
        The staged path, or ``None``.
    """
    if not isinstance(entry, str):
        return None
    candidate = staging / entry
    try:
        inside = candidate.resolve().is_relative_to(staging.resolve())
        there = inside and candidate.is_file()
    except (OSError, ValueError):
        # A path the OS cannot even stat (an embedded NUL, a name past the
        # length limit) is just another unusable entry: dropping it keeps one
        # bad line from wedging every later sync on the same sidecar.
        return None
    return candidate if there else None


def load_deferred(vault_path: Path, staging: Path) -> tuple[Path, ...]:
    """Return the staged files earlier refused syncs left for this one to ingest.

    Args:
        vault_path: Vault root.
        staging: Where the mirror lives.

    Returns:
        The deferred files that still exist in *staging*, in recorded order.
        Empty when there is no sidecar, or when it cannot be read — logged,
        because the files then wait for their next edit in Drive.
    """
    sidecar = deferred_ingest_path(vault_path)
    try:
        entries = json.loads(sidecar.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    except (OSError, ValueError):
        logger.warning("Drive sync could not read its deferred-ingest list")
        return ()
    if not isinstance(entries, list):
        return ()
    confined = (_confined_staged_file(staging, entry) for entry in entries)
    return tuple(path for path in confined if path is not None)


def save_deferred(vault_path: Path, staging: Path, paths: Iterable[Path]) -> None:
    """Record *paths* for the next sync to ingest, or clear the record.

    Args:
        vault_path: Vault root.
        staging: Where the mirror lives; entries are stored relative to it.
        paths: The staged files still owed an ingest. Empty clears the sidecar.
    """
    sidecar = deferred_ingest_path(vault_path)
    entries = sorted({path.relative_to(staging).as_posix() for path in paths})
    if not entries:
        sidecar.unlink(missing_ok=True)
        return
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(sidecar, json.dumps(entries, indent=2) + "\n")


def _defer_unconsumed(
    fetched: Iterable[Path],
    *,
    existed: frozenset[Path],
    deferred: Iterable[Path],
    staging: Path,
    vault_path: Path,
) -> None:
    """Set aside what a content-busy run fetched but could not ingest (#2079).

    The downloader stamps each file with Drive's ``modified_time`` and skips any
    staged file at least that new, so a fetched file left as it is would be
    skipped by every later sync and never become a fragment. The two kinds of
    fetched file are therefore handled differently:

    * A file this run **created** is unlinked. Staging is exactly as it was
      before the run, and the next sync fetches the file again.
    * A file this run **overwrote** — already staged, edited in Drive since —
      is kept, with its new bytes and Drive's own ``modified_time``, and
      recorded in the deferred-ingest sidecar so the next sync ingests it
      although the skip check passes over it. Unlinking it instead would send
      the signal staging reserves for a Drive *deletion*: a ``creek ingest
      --type markdown`` of staging would soft-tomb its fragment.

    Rewinding the mtime instead would be unsafe either way: the ingestors
    derive a unit's timestamp — and with it the fragment id — from the file's
    ``st_mtime`` (``creek/ingest/base.py``), so anything reading staging before
    the next sync would mint wrongly dated fragments.

    Args:
        fetched: The files this run downloaded.
        existed: Every file staged before this run's download began.
        deferred: Files earlier refused runs deferred; still owed an ingest.
        staging: Where the mirror lives.
        vault_path: Vault root.
    """
    overwritten: list[Path] = []
    for path in fetched:
        if path in existed:
            overwritten.append(path)
        else:
            path.unlink(missing_ok=True)
    save_deferred(vault_path, staging, (*deferred, *overwritten))


def _file_each(
    intake: DriveIntake, paths: Iterable[Path], vault_path: Path, config: CreekConfig
) -> None:
    """Make notes of *paths*, one file at a time, and add up what happened.

    ``ledger_source`` is passed so that a file fetched again is recognised as
    the same one. A file that can't be routed or filed is recorded and the rest
    go on: a sync that stopped at the first would lose every file after it.

    Args:
        intake: The running total, changed in place.
        paths: The staged files to file.
        vault_path: Vault root.
        config: The vault's settings, for its CSV encodings (#1610) and
            whether a picture or a scan is read (#2420).
    """
    for path in paths:
        try:
            source_type = route_to_ingestor(path)
            ingestor_cls = INGESTOR_REGISTRY[source_type]
        except (UnsupportedSourceError, KeyError):
            intake.unsupported.append(path)
            continue
        result = run_ingest(
            ingestor_cls=ingestor_cls,
            source_type=source_type,
            input_path=path,
            vault_path=vault_path,
            ledger_source=DRIVE_LEDGER_SOURCE,
            encodings=config.pinned_encodings(),
            ocr=config.ocr,
        )
        intake.created += result.created
        intake.updated += result.updated
        intake.unchanged += result.unchanged
        intake.errors.extend(result.errors)


def _fetch(client: DriveClient, config: CreekConfig, staging: Path) -> DownloadResult:
    """Mirror the changed Drive files into *staging*.

    Args:
        client: The Drive backend.
        config: The vault's settings.
        staging: Where the mirror lives.

    Returns:
        What was fetched, skipped and failed.

    Raises:
        DriveReadError: When the listing itself failed. Broad, for the reason
            :func:`creek.ingest.gdrive.check_drive` documents: ``HttpError``,
            network and sign-in failures can't be imported at the top level.
    """
    downloader = gdrive.GoogleDriveDownloader(client=client, config=config.google_drive)
    try:
        fetched = downloader.download_all(staging)
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        raise DriveReadError(message) from exc
    return fetched


def sync_drive(
    *, client: DriveClient, config: CreekConfig, vault_path: Path
) -> DriveIntake:
    """Mirror Drive and file the result as **one** connector-locked window.

    The download and the ingest are held together under ``gdrive.lock`` on
    purpose. Locking only the ingest would still let two runs both pass the
    downloader's incremental mtime check against a staging file neither had
    written yet, and locking only the download would still let two ingests
    race the fragment index. Measured before the lock existed, two
    overlapping syncs of one Drive file produced two notes carrying one
    fragment id and two ledger rows for one ``source_key`` (#1590).

    Only the ingest additionally holds the vault content-mutation lock
    (#2079), nested inside ``gdrive.lock`` and never around the download, so
    the network phase cannot stall journal writes, uploads, classify or link.
    When that lock is busy, what this run fetched is set aside (see
    :func:`_defer_unconsumed`), and the next run files it.

    Args:
        client: The Drive backend, already known to be connected: one that
            isn't opens a browser to sign in.
        config: The vault's settings.
        vault_path: Vault root: both the ingest target and the lock's home.

    Returns:
        What was fetched and what became of it.

    Raises:
        DriveSyncBusyError: If another sync of this vault held ``gdrive.lock``
            for longer than :data:`_SYNC_LOCK_TIMEOUT_SECONDS`.
        DriveReadError: If Drive couldn't be read. Nothing was filed.
        ContentMutationBusyError: If another content writer held the vault
            past the bounded wait; nothing was filed.
        FileNotFoundError: If the vault vanished under the ingest.
        VaultLockTimeoutError: If a lock taken *under* the ingest, the
            writer's ``.id-index.lock``, timed out. Notes may already be
            written, so it is none of the reasons above.
    """
    staging = config.source_drive / config.google_drive.staging_dir
    with ExitStack() as hold:
        try:
            hold.enter_context(
                vault_lock(
                    drive_lock_path(vault_path), timeout=_SYNC_LOCK_TIMEOUT_SECONDS
                )
            )
        except VaultLockTimeoutError as exc:
            raise DriveSyncBusyError from exc
        existed = _staged_files(staging)
        intake = DriveIntake(download=_fetch(client, config, staging))
        fetched = intake.download.downloaded
        deferred = load_deferred(vault_path, staging)
        try:
            with hold_content_mutation(vault_path):
                owed = dict.fromkeys((*fetched, *deferred))
                # Written down first: the downloader passes over a fetched file
                # next time, so a run that is stopped here must leave a list.
                save_deferred(vault_path, staging, owed)
                _file_each(intake, owed, vault_path, config)
        except ContentMutationBusyError:
            # Acquisition only: the ingest never started, so every file this
            # run fetched, and every file an earlier refusal deferred, is
            # still unconsumed.
            _defer_unconsumed(
                fetched,
                existed=existed,
                deferred=deferred,
                staging=staging,
                vault_path=vault_path,
            )
            raise
        save_deferred(vault_path, staging, ())
        return intake


__all__ = [
    "DRIVE_LEDGER_SOURCE",
    "DriveIntake",
    "DriveReadError",
    "DriveSyncBusyError",
    "drive_is_connected",
    "drive_lock_path",
    "sync_drive",
]
