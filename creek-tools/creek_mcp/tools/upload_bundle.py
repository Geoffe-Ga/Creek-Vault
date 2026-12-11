"""Bundle upload — one ZIP of loose documents, each ingested as a lone upload (#2309).

A folder of ten thousand notes sent one ``POST /v1/uploads`` at a time costs
ten thousand requests. :func:`upload_bundle_tool` takes one ZIP and a declared
list of ``(path, external_id)`` members and ingests each member through
:func:`creek_mcp.tools.upload.bundle_member_outcome` — the code path a lone
upload of ``{filename: basename(path), external_id, tier}`` takes, after its
payload is admitted — so a member has one identity however it arrives: staged
under the path its ``external_id`` derives, ledgered under
:data:`~creek.ingest.journal_staging.UPLOAD_LEDGER_SOURCE`, updated in place
on a re-send, receipted for ``GET /v1/pipeline/status`` and audited once.

What this module adds is only what a bundle has and a document does not:

1. **The declared set is the contract.** The ZIP's file entries must be
   exactly the declared paths — no undeclared entry, no missing one, no
   duplicate entry name — or the whole bundle is refused with
   :data:`BUNDLE_MISMATCH_REASON` and nothing is written. An unreadable ZIP,
   an unsafe entry or a bound exceeded is refused with the same constants an
   export archive is (:mod:`creek.ingest.archive`), because the unpack is
   that module's :func:`~creek.ingest.archive.extract_archive`, reused.
2. **Never a directory ingest.** The unpacked tree is read member by member
   and never handed to a directory ingestor: ``markdown`` is the one
   tombing source (:data:`creek.ingest.pipeline.TOMBING_SOURCES`), so a
   ledgered directory ingest over one bundle could soft-tomb the notes of
   every other bundle. No fragment outside the declared members is touched.
3. **A soft time budget.** Members run in declared order, and the budget is
   checked *between* members: a member that has started always finishes, and
   every member not yet started when the budget is spent is answered
   ``deferred`` with nothing of it written. Re-send those. A member whose id
   has an earlier upload still staged by ``POST /v1/uploads`` is answered
   ``deferred`` the same way (#2129), so it never lands before that older
   copy and is then overwritten by it.
4. **One lock hold, one scratch directory.** The whole bundle runs inside the
   vault content-mutation lock an upload takes (busy answers
   :data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON`, nothing
   written), and the unpack directory is removed on every outcome, a refusal
   and an exception included.

Gate ordering, as on the single upload: malformed calls refuse unaudited; the
write-tier gate runs before a byte is decoded and is audited once per declared
member (the facts a file-by-file import would have left); the encoded and
decoded size caps; then the lock, the unpack and the declared-set check; then
each member through the lone upload's gates 4-7.
"""

from __future__ import annotations

import base64
import binascii
import io
import secrets
import shutil
import time
import zipfile
from collections import Counter
from contextlib import ExitStack
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Final

from creek._fslock import VaultLockTimeoutError, vault_lock
from creek.ingest.archive import ArchiveRefusedError, extract_archive
from creek.ingest.staged_uploads import staged_uploads
from creek.models import PrivacyTier
from creek.vault.mutations import (
    CONTENT_MUTATION_BUSY_REASON,
    content_mutation_lock_path,
)
from creek_mcp.api.models import MAX_BUNDLE_MEMBERS
from creek_mcp.audit import MCPAuditLog
from creek_mcp.tier_ceiling import (
    TIER_REQUIRED_REASON,
    TierCeiling,
    refusal_response,
    write_tier_allowed,
)
from creek_mcp.tools.upload import (
    MAX_ENCODED_UPLOAD_CHARS,
    MAX_UPLOAD_BYTES,
    TOOL_NAME,
    bundle_member_outcome,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from creek.ingest.pipeline import IngestRunResult

    _Runner = Callable[..., IngestRunResult]

BUNDLE_SOFT_BUDGET_SECONDS: Final[float] = 45.0
"""How long a bundle may spend starting members before it defers the rest.

Soft: it is read between members, never inside one, so a member that has
started always finishes and the request can overrun by one member's ingest.
"""

BUNDLE_UNPACK_RELDIR: Final[Path] = Path("00-Creek-Meta/adepthood/bundle-unpack")
"""Vault-relative scratch root a bundle is unpacked into, one directory per call.

Beside, never inside,
:data:`~creek.ingest.journal_staging.ARCHIVE_UNPACK_RELDIR`: an archive's
scratch directory is named after its ``external_id``, so sharing the parent
would let a bundle's random name meet an archive upload's id. Nothing here is
staged content; every byte is removed before the call returns.
"""

OUTCOME_REFUSED: Final[str] = "refused"
"""A member outcome: this member was refused, with the lone upload's reason."""

OUTCOME_DEFERRED: Final[str] = "deferred"
"""A member outcome: the budget ran out before this member started."""

BUNDLE_MISMATCH_REASON: Final[str] = (
    "the bundle's entries are not exactly its declared member paths"
)
"""Refusal for a ZIP whose file entries differ from the declared paths.

An undeclared entry, a missing one or a duplicated entry name. Content-free:
it names no path, so it cannot list what the archive held.
"""

BUNDLE_MEMBERS_REASON: Final[str] = (
    f"a bundle declares 1 to {MAX_BUNDLE_MEMBERS} members, each with a "
    "distinct path and a distinct external_id"
)
"""Refusal for a member list that is empty, too long, or repeats a path or id."""


def _parsed_tier(
    tier: str | None, ceiling: TierCeiling
) -> PrivacyTier | dict[str, Any]:
    """Return the declared tier, or the unaudited refusal a malformed one earns.

    Args:
        tier: The caller's declared tier, or ``None``.
        ceiling: The caller's admission ceiling, echoed in a refusal.

    Returns:
        The parsed tier, or a structured refusal.
    """
    if tier is None:
        return refusal_response(
            tool=TOOL_NAME, ceiling=ceiling, reason=TIER_REQUIRED_REASON
        )
    try:
        return PrivacyTier(tier)
    except ValueError:
        return refusal_response(
            tool=TOOL_NAME, ceiling=ceiling, reason=f"unknown tier {tier!r}"
        )


def _members_admissible(members: Sequence[tuple[str, str]]) -> bool:
    """Return whether *members* is a non-empty, bounded, duplicate-free list.

    Args:
        members: The declared ``(path, external_id)`` pairs.

    Returns:
        ``True`` when every path and every id is non-blank and distinct.
    """
    if not 1 <= len(members) <= MAX_BUNDLE_MEMBERS:
        return False
    paths = [path for path, _id in members]
    ids = [external_id for _path, external_id in members]
    blank = any(not value.strip() for value in (*paths, *ids))
    return not blank and len(set(paths)) == len(paths) and len(set(ids)) == len(ids)


def _member_audit_args(
    filename: str, external_id: str, tier: str, size: int
) -> dict[str, Any]:
    """Return the audit summary a lone upload of this member would record.

    ``encoded_len`` is the length the member's own base64 would have had —
    what a file-by-file import's audit entry carries — never its bytes.

    Args:
        filename: The member's basename.
        external_id: The member's id.
        tier: The declared tier.
        size: The member's decoded size.

    Returns:
        The sanitised argument summary.
    """
    return {
        "filename": filename[:64],
        "external_id": external_id[:64],
        "tier": tier,
        "encoded_len": 4 * ((size + 2) // 3),
    }


def _refuse_whole(
    *,
    vault_path: Path,
    members: Sequence[tuple[str, str]],
    tier: str,
    ceiling: TierCeiling,
    consumer: str,
    reason: str,
) -> dict[str, Any]:
    """Audit a whole-bundle refusal once per declared member, then return it.

    One entry per member because a file-by-file import of the same folder
    would have left one refusal per file; the entries carry each member's own
    arguments and nothing else.

    Args:
        vault_path: Vault root.
        members: The declared members.
        tier: The declared tier.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        reason: The refusal reason.

    Returns:
        The canonical four-key refusal.
    """
    log = MCPAuditLog(vault_path)
    for path, external_id in members:
        log.append(
            tool=TOOL_NAME,
            args=_member_audit_args(PurePosixPath(path).name, external_id, tier, 0),
            tier_ceiling=ceiling,
            consumer=consumer,
        )
    return refusal_response(tool=TOOL_NAME, ceiling=ceiling, reason=reason)


def _decoded_bundle(content_base64: str) -> bytes | str:
    """Return the bundle's bytes, or the content-free reason they are refused.

    Args:
        content_base64: The caller's base64 ZIP.

    Returns:
        The decoded bytes, or a refusal reason the upload route already maps.
    """
    if len(content_base64) > MAX_ENCODED_UPLOAD_CHARS:
        return f"encoded upload exceeds the {MAX_UPLOAD_BYTES}-byte cap"
    try:
        raw = base64.b64decode(content_base64, validate=True)
    except binascii.Error:
        return "content_base64 is not valid base64"
    if len(raw) > MAX_UPLOAD_BYTES:
        return f"decoded upload exceeds the {MAX_UPLOAD_BYTES}-byte cap"
    return raw


def _unpacked_files(raw: bytes, root: Path) -> list[str] | str:
    """Unpack *raw* under *root* and list its file entries, or refuse.

    Args:
        raw: The bundle's bytes.
        root: The call's own, empty scratch directory.

    Returns:
        Every file entry's root-relative POSIX path, or a refusal reason: one
        of :mod:`creek.ingest.archive`'s constants, or
        :data:`BUNDLE_MISMATCH_REASON` for a duplicated entry name.
    """
    try:
        extract_archive(raw, root)
    except ArchiveRefusedError as refusal:
        return refusal.reason
    # A ZIP may name one entry twice, and extraction would let the second
    # silently overwrite the first; the declared set must see both.
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = Counter(name for name in archive.namelist() if not name.endswith("/"))
    if any(count > 1 for count in names.values()):
        return BUNDLE_MISMATCH_REASON
    return sorted(
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    )


def _member_result(
    path: str, external_id: str, outcome: dict[str, Any]
) -> dict[str, Any]:
    """Project one member's lone-upload return onto the bundle's member row.

    Args:
        path: The declared path.
        external_id: The declared id.
        outcome: :func:`~creek_mcp.tools.upload.bundle_member_outcome`'s return.

    Returns:
        ``{path, external_id, outcome, ...}``: ``fragment_id`` and
        ``affected_fragment_ids`` when written, ``reason`` when refused.
    """
    if outcome.get("status") != "ok":
        return {
            "path": path,
            "external_id": external_id,
            "outcome": OUTCOME_REFUSED,
            "reason": str(outcome.get("reason", "")),
        }
    return {
        "path": path,
        "external_id": external_id,
        "outcome": str(outcome["action"]),
        "fragment_id": outcome["fragment_id"],
        "affected_fragment_ids": list(outcome["affected_fragment_ids"]),
    }


def _one_member(
    *,
    vault_path: Path,
    root: Path,
    path: str,
    external_id: str,
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    timestamp: str | None,
    run: _Runner | None,
) -> dict[str, Any]:
    """Ingest one unpacked member as a lone upload would, under the lock.

    Args:
        vault_path: Vault root.
        root: The scratch directory the bundle was unpacked into.
        path: The member's declared (and verified) path.
        external_id: The member's id.
        upload_tier: The declared tier.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        timestamp: The caller's upload time, echoed only.
        run: Ingest-runner seam.

    Returns:
        The member's row.
    """
    raw = (root / path).read_bytes()
    filename = PurePosixPath(path).name
    audit_args = _member_audit_args(filename, external_id, upload_tier.value, len(raw))
    if len(raw) > MAX_UPLOAD_BYTES:
        reason = f"decoded upload exceeds the {MAX_UPLOAD_BYTES}-byte cap"
        MCPAuditLog(vault_path).append(
            tool=TOOL_NAME, args=audit_args, tier_ceiling=ceiling, consumer=consumer
        )
        return _member_result(
            path, external_id, {"status": "refused", "reason": reason}
        )
    outcome = bundle_member_outcome(
        vault_path=vault_path,
        audit_args=audit_args,
        external_id=external_id,
        filename=filename,
        raw=raw,
        upload_tier=upload_tier,
        ceiling=ceiling,
        consumer=consumer,
        timestamp=timestamp,
        run=run,
    )
    return _member_result(path, external_id, outcome)


def _members_outcome(
    *,
    vault_path: Path,
    root: Path,
    members: Sequence[tuple[str, str]],
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    timestamp: str | None,
    run: _Runner | None,
    budget_seconds: float,
    clock: Callable[[], float],
) -> list[dict[str, Any]]:
    """Run every member in declared order until the soft budget is spent.

    A member whose ``external_id`` has an earlier upload staged by
    ``POST /v1/uploads`` and not yet run is ``deferred`` too, nothing of it
    written (#2129): written now, it would be overwritten by that older copy.
    Send it again, as any deferred member.

    Args:
        vault_path: Vault root.
        root: The unpacked bundle.
        members: The declared members, already matched to the entries.
        upload_tier: The declared tier.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        timestamp: The caller's upload time, echoed only.
        run: Ingest-runner seam.
        budget_seconds: The soft budget, read between members.
        clock: A monotonic clock.

    Returns:
        One row per declared member, in order.
    """
    started = clock()
    # Read once, under the bundle's lock hold: every upload staged before the
    # bundle started. One staged during it is newer than the bundle (#2129).
    waiting = {item.external_id for item in staged_uploads(vault_path)}
    rows: list[dict[str, Any]] = []
    for path, external_id in members:
        if clock() - started >= budget_seconds or external_id in waiting:
            rows.append(
                {"path": path, "external_id": external_id, "outcome": OUTCOME_DEFERRED}
            )
            continue
        rows.append(
            _one_member(
                vault_path=vault_path,
                root=root,
                path=path,
                external_id=external_id,
                upload_tier=upload_tier,
                ceiling=ceiling,
                consumer=consumer,
                timestamp=timestamp,
                run=run,
            )
        )
    return rows


def _locked_bundle(
    *,
    vault_path: Path,
    raw: bytes,
    members: Sequence[tuple[str, str]],
    upload_tier: PrivacyTier,
    ceiling: TierCeiling,
    consumer: str,
    timestamp: str | None,
    run: _Runner | None,
    budget_seconds: float,
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Unpack, check the declared set, and run the members; call under the lock.

    The scratch directory is this call's own and is removed in ``finally``,
    so a refusal and an exception leave nothing of it behind.

    Args:
        vault_path: Vault root.
        raw: The bundle's decoded bytes.
        members: The declared members.
        upload_tier: The declared tier.
        ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        timestamp: The caller's upload time, echoed only.
        run: Ingest-runner seam.
        budget_seconds: The soft budget.
        clock: A monotonic clock.

    Returns:
        The success payload, or a whole-bundle refusal.
    """
    root = vault_path / BUNDLE_UNPACK_RELDIR / secrets.token_hex(8)
    root.mkdir(parents=True)
    try:
        entries = _unpacked_files(raw, root)
        if isinstance(entries, list) and entries != sorted(
            path for path, _id in members
        ):
            entries = BUNDLE_MISMATCH_REASON
        if isinstance(entries, str):
            return _refuse_whole(
                vault_path=vault_path,
                members=members,
                tier=upload_tier.value,
                ceiling=ceiling,
                consumer=consumer,
                reason=entries,
            )
        rows = _members_outcome(
            vault_path=vault_path,
            root=root,
            members=members,
            upload_tier=upload_tier,
            ceiling=ceiling,
            consumer=consumer,
            timestamp=timestamp,
            run=run,
            budget_seconds=budget_seconds,
            clock=clock,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": ceiling.value,
        "members": rows,
    }


def upload_bundle_tool(
    *,
    vault_path: Path,
    content_base64: str,
    members: Sequence[tuple[str, str]],
    tier: str | None,
    timestamp: str | None = None,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
    run: _Runner | None = None,
    budget_seconds: float = BUNDLE_SOFT_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Ingest one ZIP of loose documents, each member as a lone upload would.

    Args:
        vault_path: Vault root.
        content_base64: The ZIP's bytes, base64-encoded. Never audited.
        members: The declared ``(path, external_id)`` pairs, in the order to
            process them. Each path is a ZIP entry name; its basename plays
            the lone upload's ``filename`` (only its extension is trusted).
        tier: The tier every member is filed at; required, as on an upload.
        timestamp: ISO-8601 upload time, echoed only.
        privacy_tier_ceiling: The caller's admission ceiling.
        consumer: Free-form consumer id for the audit log.
        run: Ingest-runner seam; ``None`` selects the real ingest.
        budget_seconds: The soft time budget, checked between members.
        clock: A monotonic clock, injectable so the budget can be tested.

    Returns:
        ``{status: "ok", tool, tier_ceiling, members}`` with one row per
        declared member in order — ``outcome`` ``created``, ``updated``,
        ``unchanged`` (with ``fragment_id`` and ``affected_fragment_ids``),
        ``refused`` (with the lone upload's ``reason``) or ``deferred`` — or a
        whole-bundle four-key refusal with nothing written.
    """
    upload_tier = _parsed_tier(tier, privacy_tier_ceiling)
    if not isinstance(upload_tier, PrivacyTier):
        return upload_tier
    if not content_base64.strip() or not _members_admissible(members):
        return refusal_response(
            tool=TOOL_NAME, ceiling=privacy_tier_ceiling, reason=BUNDLE_MEMBERS_REASON
        )
    if not vault_path.is_dir():
        return refusal_response(
            tool=TOOL_NAME, ceiling=privacy_tier_ceiling, reason="vault unavailable"
        )
    refuse_whole = partial(
        _refuse_whole,
        vault_path=vault_path,
        members=members,
        tier=upload_tier.value,
        ceiling=privacy_tier_ceiling,
        consumer=consumer,
    )
    # Before a byte is decoded, exactly as on a lone upload.
    if not write_tier_allowed(upload_tier, privacy_tier_ceiling):
        return refuse_whole(
            reason=f"upload tier {upload_tier.value} exceeds the ceiling"
        )
    raw = _decoded_bundle(content_base64)
    if isinstance(raw, str):
        return refuse_whole(reason=raw)
    with ExitStack() as hold:
        try:
            hold.enter_context(vault_lock(content_mutation_lock_path(vault_path)))
        except VaultLockTimeoutError:
            return refusal_response(
                tool=TOOL_NAME,
                ceiling=privacy_tier_ceiling,
                reason=CONTENT_MUTATION_BUSY_REASON,
            )
        return _locked_bundle(
            vault_path=vault_path,
            raw=raw,
            members=members,
            upload_tier=upload_tier,
            ceiling=privacy_tier_ceiling,
            consumer=consumer,
            timestamp=timestamp,
            run=run,
            budget_seconds=budget_seconds,
            clock=clock,
        )
