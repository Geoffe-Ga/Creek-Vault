"""``creek.ingest`` MCP tool — wrap a single ingestor stage (FEAT-011).

The ingestor's default tier is ``personal`` (matches the CLI), so
``ceiling=open`` calls are refused before any source data is read.
``affected_fragment_ids`` records what the run produced; the ingestor
errors flow back in the response without entering the audit body.

**This tool runs the shared pipeline** —
:func:`creek.ingest.pipeline.run_ingest` — exactly as ``creek ingest`` and
``creek.journal`` do (#1467). It used to re-implement the write loop inline
with a bare ``writer.write_fragment``, which cost it three things at once: a
repeat ingest of an *edited* in-vault ``.md`` minted a new id and orphaned its
predecessor; nothing it wrote carried ``source.origin_key``, so the RTBF purge
sweep — which resolves its targets from exactly that field — could not see it;
and it was structurally *mute*, computing no advisories to drop or deliver.

The stated reason for keeping it separate had gone stale. It read: ``run_ingest``
with a ``ledger_source`` plus a *directory* ``input_path`` arms
:func:`creek.ingest.pipeline.tomb_missing_units` for that ledger. #1329 had
already moved that gate onto the ingestor's registry key rather than onto
holding a ledger, and this tool needs no ``ledger_source`` at all. The
collision hazard #953 fixes is likewise unreachable here:
:func:`~creek_mcp.path_confinement.resolve_within_vault` refuses anything
outside the vault, so every path this tool ingests takes the in-vault arm of
``derive_source_key``.

What *was* real is narrower: ``source_type="markdown"`` plus a directory input
does arm the tomb sweep, and soft-deleting vault content is authority this
surface has never held. That is closed by passing ``may_tomb=False`` — a
restrictive conjunct that can only subtract authority — rather than by
declining to run the pipeline and keeping the three defects above.

**It runs inside the vault content-mutation boundary (#2079).** An ingest
writes ``01-Fragments``, its ledger and the fragment index, which is exactly the
state ``creek classify`` and ``creek link`` load and rewrite under
:func:`creek.vault.mutations.content_mutation_lock_path`. The tool therefore
holds that lock across the whole ``run_ingest`` call, through
:func:`~creek.vault.mutations.hold_content_mutation`, waiting at most
:data:`creek._fslock.DEFAULT_LOCK_TIMEOUT_SECONDS` (10 s) before refusing with
the content-free :data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON`.
The lock is taken here, at the surface, and never inside ``run_ingest``:
``creek.upload`` and ``creek.journal`` call ``run_ingest`` while already
holding it, and it is not reentrant.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from creek._containment import EscapingSymlinkError
from creek.config import CONFIG_LOAD_FAILURES, load_vault_config
from creek.ingest import INGESTOR_REGISTRY
from creek.ingest.images import OCR_SETTINGS_REASON, OcrConfigError
from creek.ingest.pipeline import run_ingest
from creek.models import PrivacyTier
from creek.vault.mutations import (
    CONTENT_MUTATION_BUSY_REASON,
    ContentMutationBusyError,
    hold_content_mutation,
)
from creek_mcp.audit import MCPAuditLog
from creek_mcp.config_refusal import config_unavailable_refusal
from creek_mcp.path_confinement import resolve_within_vault
from creek_mcp.tier_ceiling import (
    TierCeiling,
    refusal_response,
    write_tier_allowed,
)

TOOL_NAME = "creek.ingest"
DEFAULT_INGEST_TIER = PrivacyTier.PERSONAL
_CONFIG_UNAVAILABLE_PREFIX = "ingest unavailable: "


def ingest_tool(
    *,
    vault_path: Path,
    source_type: str,
    input_path: str,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
) -> dict[str, Any]:
    """Run a single ingestor and persist its fragments under the vault.

    The default ingestor tier is :data:`DEFAULT_INGEST_TIER` (personal);
    callers with ``ceiling=open`` cannot run an ingest because the
    fragments would exceed the ceiling. The wrapper refuses *before*
    touching the source file so no side effects occur on rejection.

    Args:
        vault_path: Vault root used for path validation and audit logging.
        source_type: Registry key selecting the ingestor to run.
        input_path: Source to ingest; may be absolute or relative to the
            vault root. The path must resolve *inside* the vault to prevent
            the MCP surface from ingesting arbitrary disk content. Refusals
            are checked in order: tier ceiling, unknown ``source_type``,
            path confinement, existence, and only then the content-mutation
            lock (#2079) — so contention never masks a gate's answer.
        privacy_tier_ceiling: Caller's tier ceiling; the personal-tier
            default is refused when the ceiling is lower.
        consumer: Identifier of the calling client (recorded in audit).

    Returns:
        A dict with ``status`` (``ok`` / ``refused``), the count and ids of
        written fragments, and any per-fragment errors. A refusal with
        :data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON` means
        another writer held the vault past the bounded wait: nothing was
        written, and only the attempt row was audited. Retry it.

    Raises:
        VaultLockTimeoutError: When a lock taken *under* the content hold —
            the writer's ``.id-index.lock`` — times out. Fragments may already
            have been written by then, so it is never reported as busy.
    """
    # Audit the ATTEMPT, unconditionally, before any gate can refuse it
    # (#885). Four refusal arms below used to return with no entry at all --
    # unknown source_type, the confinement refusal, not-found, and the
    # escaping-symlink refusal -- so a remote consumer could probe this
    # vault's boundary and leave nothing behind.
    #
    # This is the discipline ``read_gate.py:20-23`` already states, and the
    # shape ``creek.redact.scan`` has used since #972 (``redact.py:179``).
    # Two deliberate omissions, both required by that record: the entry
    # carries no outcome, so the trail cannot answer "was this refused?"
    # either way; and it echoes the caller's own ``input_path`` string, never
    # the resolved path -- which for a staged symlink IS an intimate
    # fragment's path (``read_gate.py:651-657``).
    #
    # The success append near the end of this function stays: it carries
    # write-side facts (created_tier, affected_fragment_ids) that an attempt
    # entry cannot know. A completed ingest therefore writes two rows.
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={"source_type": source_type, "input_path": input_path},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
    )

    if not write_tier_allowed(DEFAULT_INGEST_TIER, privacy_tier_ceiling):
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=(
                f"ingest default tier {DEFAULT_INGEST_TIER.value!r} "
                f"exceeds ceiling {privacy_tier_ceiling.value!r}"
            ),
        )
    ingestor_cls = INGESTOR_REGISTRY.get(source_type)
    if ingestor_cls is None:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=f"unknown source_type {source_type!r}",
        )
    resolved = resolve_within_vault(vault_path, input_path)
    if resolved is None:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=(
                f"input_path {input_path!r} resolves outside the vault root; "
                "the ingest tool only operates on vault-relative paths."
            ),
        )
    if not resolved.exists():
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=f"input path not found: {input_path}",
        )

    try:
        ocr = load_vault_config(vault_path).ocr
    except CONFIG_LOAD_FAILURES as exc:
        return config_unavailable_refusal(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            prefix=_CONFIG_UNAVAILABLE_PREFIX,
            exc=exc,
        )
    try:
        with hold_content_mutation(vault_path):
            result = run_ingest(
                ingestor_cls=ingestor_cls,
                source_type=source_type,
                input_path=resolved,
                vault_path=vault_path,
                privacy_tier=DEFAULT_INGEST_TIER,
                may_tomb=False,
                ocr=ocr,
            )
    except ContentMutationBusyError:
        # ACQUISITION only (#2079): the helper raises this solely when taking
        # the lock timed out, so ``run_ingest`` never started. A timeout from a
        # lock taken under the hold is a different type and propagates.
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=CONTENT_MUTATION_BUSY_REASON,
        )
    except OcrConfigError:
        return refusal_response(
            tool=TOOL_NAME, ceiling=privacy_tier_ceiling, reason=OCR_SETTINGS_REASON
        )
    except EscapingSymlinkError as exc:
        # ``resolve_within_vault`` above confines the path the caller NAMED;
        # it says nothing about a link *underneath* a legitimately in-vault
        # source. ``run_ingest`` drives the ingestor's own walk, so the
        # containment refusal still raises through it. Refusals on this
        # surface are structured responses, so it must not surface as a
        # transport crash (#1294). ``exc.path`` names the link as walked,
        # never its resolved target.
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=(f"source tree contains a symlink that escapes it: {exc.path}"),
        )
    written_ids = result.fragment_ids

    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={"source_type": source_type, "input_path": input_path},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
        created_path=str(Path("01-Fragments")),
        created_tier=DEFAULT_INGEST_TIER.value,
        affected_fragment_ids=written_ids,
    )
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "written": len(written_ids),
        "errors": result.errors,
        "affected_fragment_ids": written_ids,
        "created_tier": DEFAULT_INGEST_TIER.value,
        # ``ceiling_safe_warnings``, never ``warnings``: the operator
        # rendering may name real vault fragments, and this caller's ceiling
        # has not admitted them (#1372). The choice is the producer's, made in
        # ``run_ingest``; this surface only picks the channel.
        "warnings": result.ceiling_safe_warnings,
    }
