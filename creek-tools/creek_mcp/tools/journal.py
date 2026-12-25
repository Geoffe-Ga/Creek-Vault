"""``creek.journal`` MCP tool — Adepthood journal entry → fragment (#754).

Lets an Adepthood journal entry (raw content + timestamp + tier + a STABLE
external id) flow into the vault as a fragment so it is classified, linked, and
available to ``reflect``/``wheel`` — reusing the existing ledger-backed markdown
ingest rather than a parallel pipeline.

Idempotency + edit-in-place come for free from the shared
:func:`creek.ingest.pipeline.run_ingest`: the entry is staged as a markdown file
at a **stable path derived from the external id** (under a ``…/journal/…`` dir so
it is classified as :class:`~creek.models.SourcePlatform.JOURNAL`), so the source
ledger keys on that stable path. Re-sending the same entry is a no-op; an edited
entry with the same external id rewrites the fragment in place (preserving its id
and classifications), never orphaning a duplicate.

Tier is honored end-to-end: the tier is written into the staged entry's
frontmatter (which the markdown ingestor carries onto the fragment), and the
write-side ceiling refuses an entry whose tier exceeds the caller's ceiling — so
an INTIMATE entry is stored intimate and never admitted under a lower ceiling.

**The update-in-place path is gated too, on the tier of what it would destroy
(#970): you may only overwrite what you could have read.** The write-side
``write_tier_allowed`` check ranks the *incoming* entry and says nothing about
the fragment an existing ``external_id`` already maps to, so a caller at
``ceiling=open`` used to replace the body of a fragment persisted at
``privacy_tier: intimate``. The persisted tier survived (the escalate-only
privacy merge held) but the intimate body did not. Contrast ``creek.purge.*``,
which requires ``CREEK_MCP_ELEVATED_TOKEN`` for exactly this kind of
destruction; this path requires only the caller's own (lower) ceiling.
:func:`_refuse_unadmitted_overwrite` closes that, and the question it asks —
"could this caller have *read* the thing it is about to destroy?" — is a read
question, which is why it goes through
:func:`creek_mcp.read_gate.refuse_above_ceiling` (and so ``tier_allowed``)
rather than through ``write_tier_allowed``.

Gate ordering, all of it load-bearing:

1. malformed calls (blank ``content``/``external_id``, missing ``tier``,
   unknown ``tier``) refuse without an audit entry — there is no meaningful
   tier to record yet;
2. ``write_tier_allowed`` on the *incoming* tier — audited, then refused;
3. the overwrite gate on the tier of the *resolved existing* fragment —
   audited, then refused;
4. **only then** :func:`_stage_entry`, which before #970 ran first. Moving it
   below the gate is the half of this fix that is easy to miss: the staged
   copy under ``00-Creek-Meta/adepthood/journal/`` has no escalate-only
   ratchet, so a gate added *after* the staging write returns a correct
   refusal over an already-destroyed staged entry — body replaced and
   ``privacy_tier`` rewritten *downward*. It is the worse loss of the two,
   since the fragment at least keeps its tier through the privacy merge.

Two fail-closed rules, deliberately distinct — collapsing them breaks one:

* **no ledger record at all** → ``content_tier=None``, which the primitive
  admits by contract. This is creation, and it must keep working at every
  ceiling; failing closed here would make the ordinary Adepthood write path
  unusable below the tier of whatever the vault happens to hold.
* **a ledger record whose fragment does not resolve** (purged, deleted out of
  band, schema-invalid, or tombed into ``10-Liminal/Orphaned`` where the
  ``01-Fragments`` walk cannot see it) →
  :func:`creek.classify.privacy_filter.max_source_tier` reduces the empty tier
  set to ``INTIMATE``, so the overwrite is refused below ``ceiling=intimate``.
  Every divergence between this gate's locator and the writer's own id index
  therefore fails in the safe direction. Note ``PurgeEngine.purge_fragment``
  leaves a dangling ledger record (#1080), so this branch is reachable in
  normal operation; recovery is one broader call, not a ledger hand-edit —
  true only for a **local stdio** caller on a server started with
  ``--allow-intimate``, per the consequence below.

Consequence to know: that recovery does not exist for a remote consumer.
``_BoundedFastMCP.call_tool`` caps every remote request at
``ceiling=personal`` — on :data:`creek_mcp.policy.REMOTE_ADMITTED_CEILINGS`,
which has owned that rule for every transport since #1073 (``docs/mcp.md``
§"INTIMATE is never reachable remotely") — so a remote caller can never even
*request* ``ceiling=intimate``/``all``. Because ``creek classify``'s privacy
pass is escalate-only, once a journal fragment reaches ``intimate`` a remote
consumer — and Adepthood, the primary journal producer, IS a remote
consumer — can never send that ``external_id`` again: not to edit it, and
not even as an unchanged idempotent re-sync, because this gate sits above
the ``record.content_hash != new_hash`` comparison in
:func:`creek.ingest.pipeline.write_fragment_idempotent`. This is the
correct, intended security behaviour, not a bug; #1082 tracks a possible
content-hash carve-out for the unchanged-resend case specifically — left
for a later design pass, not implemented here.

ACCEPTED RESIDUAL RISK: the refusal is an existence-*and-rank* oracle — "an
above-ceiling fragment exists at this external_id" — matching the honesty
standard :mod:`creek_mcp.tools.reflect`'s own ACCEPTED RESIDUAL RISK block
sets for its analogous oracle. It is no *stronger* than the pre-existing
``action: created|updated`` bit on the existence question those two bits
share over the same caller-owned id namespace; the *rank* bit — "the
fragment at this id is above your ceiling" — is new, and is the price of
refusing at all rather than silently corrupting. It is also deliberately
**blurred**: every fail-closed unresolvable case (purged, tombed into
``10-Liminal/Orphaned``, schema-invalid, deleted out of band) collapses
into the identical refusal as a genuine above-ceiling fragment, so
``refused`` does not read as a clean tier — it means "above your ceiling
OR unresolvable". Option (b) from
#970 — making the refusal indistinguishable from a write failure — was
considered and rejected on the merits: it would have to answer either
``"ingest failed: …"`` (a lie the audit trail then carries) or ``status="ok"``
(worse — the caller believes the entry is stored, stops retrying, and silently
loses its own data). It does not even work, because the refusal returns before
staging, before a full ``MarkdownIngestor`` run and before a fragment write, so
the latency gap is enormous and ``reflect``'s timing-equalisation caveat would
apply with far more force than it does there.

The fix is **preventive only**: a body already clobbered by the pre-#970
behaviour survives nowhere (provenance records hashes and paths, not content).
Operator recovery for an already-clobbered vault is documented in
``docs/mcp.md`` — re-send the original entry at ``ceiling=intimate``/``all``
from a **local stdio** caller on a server started with
``--allow-intimate`` (Adepthood cannot do this step itself: it is a
remote consumer capped at ``ceiling=personal``, per the consequence above),
or restore from a vault-level backup. A pre-image backup is deliberately NOT
taken: it would mint a second plaintext copy of intimate content, i.e. a new
leak surface, to guard against a write this gate now refuses.
"""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

import frontmatter

from creek._fslock import VaultLockTimeoutError, vault_lock
from creek.classify.privacy_filter import max_source_tier, source_tiers
from creek.ingest.journal_staging import JOURNAL_STAGING_RELDIR
from creek.ingest.markdown import MarkdownIngestor
from creek.ingest.pipeline import derive_source_key, ledger_for_source, run_ingest
from creek.models import PrivacyTier
from creek.time import LA_TZ
from creek.vault.mutations import (
    CONTENT_MUTATION_LOCK_RELPATH,
    content_mutation_lock_path,
)
from creek_mcp.audit import MCPAuditLog
from creek_mcp.journal_revisions import (
    read_revision_state,
    record_applied,
    revision_record_path,
)
from creek_mcp.read_gate import refuse_above_ceiling
from creek_mcp.staged_names import safe_stem
from creek_mcp.tier_ceiling import (
    TIER_REQUIRED_REASON,
    TierCeiling,
    refusal_response,
    write_tier_allowed,
)
from creek_mcp.vault_index import FRAGMENTS_SUBDIR, in_subtree, read_through_index

if TYPE_CHECKING:
    from collections.abc import Callable

    from creek.ingest.pipeline import IngestRunResult

    # The ingest runner seam — production is ``run_ingest``; tests inject a stub
    # to exercise the failure path.
    _Runner = Callable[..., IngestRunResult]

TOOL_NAME = "creek.journal"
_SOURCE_TYPE = "markdown"
# A stable per-vault home for staged Adepthood entries — the shared constant
# keeps this tool and the purge engine's RTBF staged-entry sweep pointed at
# the same directory (#845). Aliased so the rest of the module reads unchanged.
_JOURNAL_INBOX = JOURNAL_STAGING_RELDIR
# Where JOURNAL-platform fragments are routed by the writer — recorded as the
# audit ``created_path`` (mirrors ingest_tool's dir-level created_path).
_FRAGMENT_ROUTING_DIR = Path("01-Fragments/Journal")
JOURNAL_MUTATION_LOCK_RELPATH = CONTENT_MUTATION_LOCK_RELPATH
"""Backward-compatible name for the shared vault-content lock path."""
# The staged-name derivation now lives in creek_mcp.staged_names so this tool
# and ``creek.upload`` cannot compute two different stems for one external id
# (#1023). Aliased so the rest of the module reads unchanged.
_safe_stem = safe_stem

STALE_REVISION_REASON = "stale revision"
"""The refusal a revisioned write at or below the entry's marks earns (#2233).

Content-free: it names neither the entry nor whether the mark it met was a
write or a withdrawal.
"""

REVISION_STATE_UNREADABLE_REASON = "revision state unreadable"
"""The refusal a revisioned write earns when the entry's record is untrusted.

A record that cannot be read may hold a tombstone, so the write fails closed.
"""


def _scope_component(consumer: str) -> str:
    """Return a fixed, non-identifying directory component for *consumer*."""
    return sha256(consumer.encode("utf-8")).hexdigest()


def journal_staged_path(
    vault_path: Path,
    external_id: str,
    *,
    consumer_scope: str | None = None,
) -> Path:
    """Return the stable staged path for one optionally scoped identity.

    Contract 0.16 scopes network journal identities by the authenticated
    consumer so equal external-id text from two consumers cannot collide. The
    consumer name itself is hashed rather than copied into a vault path. A
    ``None`` scope preserves the pre-0.16 and local-MCP location.
    """
    inbox = vault_path / _JOURNAL_INBOX
    if consumer_scope is not None:
        inbox /= _scope_component(consumer_scope)
    return inbox / f"{_safe_stem(external_id)}.md"


def journal_mutation_lock_path(vault_path: Path) -> Path:
    """Return the lock shared by journal and downstream content writers."""
    return content_mutation_lock_path(vault_path)


def _stage_entry(
    vault_path: Path,
    external_id: str,
    content: str,
    timestamp: str,
    tier: PrivacyTier,
    *,
    consumer_scope: str | None = None,
) -> Path:
    """Write the entry to its stable staged markdown path and return it."""
    staged = journal_staged_path(
        vault_path,
        external_id,
        consumer_scope=consumer_scope,
    )
    staged.parent.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(
        content,
        privacy_tier=tier.value,
        date=timestamp,
        source_id=external_id,
    )
    staged.write_text(frontmatter.dumps(post), encoding="utf-8")
    return staged


def _entry_name(timestamp: str | None) -> str:
    """Return what an entry's note is called: the day it was written.

    The day and nothing the entry says, because a title is shown in more places
    than a body.

    Args:
        timestamp: The entry's ISO-8601 time, or ``None`` for now.

    Returns:
        ``Journal`` and the date, in the zone the time was given in.
    """
    try:
        written = (
            datetime.fromisoformat(timestamp) if timestamp else datetime.now(LA_TZ)
        )
    except ValueError:
        return "Journal"
    return f"Journal {written.date().isoformat()}"


def _resolve_fragment_id(vault_path: Path, staged: Path) -> str | None:
    """Return the fragment id the ledger mapped this staged entry to."""
    ledger = ledger_for_source(_SOURCE_TYPE, vault_path)
    if ledger is None:
        return None
    record = ledger.get(derive_source_key(str(staged), vault_path))
    return record.fragment_id if record is not None else None


def _existing_tier(vault_path: Path, fragment_id: str) -> PrivacyTier:
    """Return the CURRENT vault tier of *fragment_id*, failing closed.

    Read out of the vault rather than off the staged entry's frontmatter or
    the caller's own ``tier`` argument: both of those are stale the moment
    ``creek classify`` escalates the fragment, and a caller-supplied tier is
    not a gate at all. The shared
    :func:`creek.classify.privacy_filter.source_tiers` walk is used so this
    gate inspects exactly the files the rest of the pipeline treats as
    fragments; :func:`~creek.classify.privacy_filter.max_source_tier` then
    reduces, returning ``INTIMATE`` for an id that resolves to nothing. With
    no evidence about what the id holds, the safe assumption is the worst one.

    Since #2200 the tiers come from the sidecar index rather than from that
    walk: every fresh row carrying *fragment_id* under ``01-Fragments``,
    ranked by its ``declared_tier`` — the same fail-closed reading
    :func:`~creek.classify.privacy_filter.fragment_tier` gives the same file,
    pinned equal by ``tests/test_index_backed_routes.py``. The index covers
    exactly the files the shared loader accepts, so the set the gate inspects
    is unchanged, and it opens none of them. When the index cannot answer,
    the walk runs (:func:`creek_mcp.vault_index.read_through_index`) — never
    an "allow".

    **No whole-corpus refresh first (#1081).** The refresh stats every corpus
    file, so it made each journal update and idempotent re-send cost a walk of
    the vault: linear, about two seconds at 35,000 fragments. It is not what
    makes this gate fresh. :meth:`~creek.vault.index.VaultIndex.find` stats
    each row carrying the id and re-reads any whose file changed, so a tier
    raised, or an id removed, by an edit outside Creek is seen by the very
    next call, as before. Creek's own writes keep the index in step in the
    same locked section, and one whose upkeep failed marks it for a refresh
    on the next open. What the refresh alone found is a file created or
    re-id'd *outside* Creek since the last refresh that carries an id the
    index already holds — a duplicate. The update overwrites the file the
    writer's own id index maps the id to, which is the indexed one, so such
    a duplicate is not what an overwrite destroys; and an id the index holds
    no fresh row for still reduces to ``INTIMATE``, so an outside file under
    an id the index has never seen is refused as it always was.

    The timing property the walk documents on ``source_tiers`` holds by
    construction: the lookup is by id, with no scan to stop at the match, so
    its cost does not depend on *where* the protected fragment sits.

    Args:
        vault_path: Vault root.
        fragment_id: The id the source ledger resolved for this entry.

    Returns:
        The fragment's current tier, or ``INTIMATE`` when the id resolves to
        no readable fragment.
    """
    tiers = read_through_index(
        vault_path,
        lambda index: [
            PrivacyTier(row.declared_tier)
            for row in in_subtree(index.find(fragment_id), FRAGMENTS_SUBDIR)
        ],
        lambda: source_tiers(vault_path, [fragment_id]),
        refresh=False,
    )
    return max_source_tier(tiers)


def _refuse_unadmitted_overwrite(
    vault_path: Path,
    external_id: str,
    ceiling: TierCeiling,
    *,
    consumer_scope: str | None = None,
) -> dict[str, Any] | None:
    """Refuse an update that would destroy content *ceiling* cannot read (#970).

    This is a write gate legitimately adopting a *read* primitive. The target
    is caller-addressed and singular — one ``external_id`` resolves to exactly
    one fragment — which is the property
    :mod:`creek_mcp.read_gate` says decides between refusing and excluding:
    there is nothing to partially admit, because you cannot overwrite half a
    body. And the question being asked really is a read question ("could this
    caller have read what it is about to overwrite?"), so admission is decided
    by ``tier_allowed`` via the primitive rather than by ``write_tier_allowed``.

    Args:
        vault_path: Vault root.
        external_id: The caller's idempotency key.
        ceiling: The caller's admission ceiling.

    Returns:
        ``None`` when the overwrite is admitted — including when the id maps
        to no ledger record at all, which is a *creation* and must keep
        working at every ceiling. Otherwise the canonical four-key refusal,
        which names neither the resolved fragment nor its tier.
    """
    staged = journal_staged_path(
        vault_path,
        external_id,
        consumer_scope=consumer_scope,
    )
    existing_id = _resolve_fragment_id(vault_path, staged)
    existing = None if existing_id is None else _existing_tier(vault_path, existing_id)
    return refuse_above_ceiling(
        tool=TOOL_NAME,
        content_tier=existing,
        ceiling=ceiling,
    )


def _validated_entry_tier(
    *, content: str, external_id: str, tier: str | None, ceiling: TierCeiling
) -> PrivacyTier | dict[str, Any]:
    """Return the parsed entry tier, or the refusal a malformed call earns.

    Malformed calls refuse **without** an audit entry, mirroring
    ``save_tool``/``ingest_tool``: there is no meaningful tier to record yet.
    Both admission gates and the success path do audit, since the audit trail
    is how a privacy-tier violation would be investigated.

    Args:
        content: The journal entry body.
        external_id: The caller's idempotency key.
        tier: The caller's declared tier, as the raw string it arrived as, or
            ``None`` when the caller named no tier at all. Absence is
            **refused, never defaulted** (#1494): only the caller knows what
            the entry it is filing was derived from, so a default here filed
            intimate-derived content in the clear — and did, until it was
            removed.
        ceiling: The caller's admission ceiling, echoed in a refusal.

    Returns:
        The parsed :class:`~creek.models.PrivacyTier`, or a structured refusal
        naming which malformation was found. The three reasons stay distinct
        and specific: none is derived from vault content, so none is an
        oracle, and a client whose call is simply wrong deserves to be told
        which way it is wrong.

        Their order is load-bearing and mirrors ``save_tool``'s — the
        argument-shape check first (there, an unknown ``target``), then the
        missing tier, then the parse. Hoisting the missing-tier guard above
        the blank check would answer a call that is wrong in both ways with
        the tier complaint, leaving nothing to prove blank content is refused
        at all.
    """
    if not content.strip() or not external_id.strip():
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason="content and external_id are required",
        )
    if tier is None:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason=TIER_REQUIRED_REASON,
        )
    try:
        return PrivacyTier(tier)
    except ValueError:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason=f"unknown tier {tier!r}",
        )


def _action_of(result: IngestRunResult) -> str:
    """Collapse the single-entry run tally into one action word."""
    if result.created:
        return "created"
    if result.updated:
        return "updated"
    return "unchanged"


def _selected_storage_scope(
    vault_path: Path,
    external_id: str,
    storage_scope: str | None,
    *,
    allow_legacy: bool,
) -> str | None:
    """Choose a scoped path or an unambiguous pre-0.16 legacy path.

    Called only while :func:`journal_mutation_lock_path` is held, so a
    concurrent withdrawal cannot remove the legacy source between this check
    and the ingest runner opening it.
    """
    if storage_scope is None or not allow_legacy:
        return storage_scope
    if journal_staged_path(vault_path, external_id).exists():
        return None
    return storage_scope


def _ingest_validated_entry(
    *,
    vault_path: Path,
    content: str,
    external_id: str,
    timestamp: str | None,
    tier: str | None,
    entry_tier: PrivacyTier,
    privacy_tier_ceiling: TierCeiling,
    consumer: str,
    run: _Runner | None,
    consumer_scope: str | None,
) -> dict[str, Any]:
    """Run both admission gates and the ingest while the mutation lock is held."""
    audit_args = {
        "has_external_id": True,
        "body_len": len(content),
        "tier": tier,
    }
    if not write_tier_allowed(entry_tier, privacy_tier_ceiling):
        MCPAuditLog(vault_path).append(
            tool=TOOL_NAME,
            args=audit_args,
            tier_ceiling=privacy_tier_ceiling,
            consumer=consumer,
        )
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=f"entry tier {entry_tier.value} exceeds the ceiling",
        )

    refusal = _refuse_unadmitted_overwrite(
        vault_path,
        external_id,
        privacy_tier_ceiling,
        consumer_scope=consumer_scope,
    )
    if refusal is not None:
        MCPAuditLog(vault_path).append(
            tool=TOOL_NAME,
            args=audit_args,
            tier_ceiling=privacy_tier_ceiling,
            consumer=consumer,
        )
        return refusal

    staged = _stage_entry(
        vault_path,
        external_id,
        content,
        timestamp or datetime.now(UTC).isoformat(),
        entry_tier,
        consumer_scope=consumer_scope,
    )
    runner = run if run is not None else run_ingest
    try:
        result = runner(
            ingestor_cls=MarkdownIngestor,
            source_type=_SOURCE_TYPE,
            input_path=staged,
            vault_path=vault_path,
            source_name=_entry_name(timestamp),
        )
    except FileNotFoundError:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason="vault unavailable",
        )
    if result.errors:
        MCPAuditLog(vault_path).append(
            tool=TOOL_NAME,
            args=audit_args,
            tier_ceiling=privacy_tier_ceiling,
            consumer=consumer,
            created_tier=entry_tier.value,
        )
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=f"ingest failed: {result.errors[0]}",
        )

    fragment_id = _resolve_fragment_id(vault_path, staged)
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args=audit_args,
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
        created_path=str(_FRAGMENT_ROUTING_DIR),
        created_tier=entry_tier.value,
        affected_fragment_ids=[fragment_id] if fragment_id else [],
    )
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "external_id": external_id,
        "fragment_id": fragment_id,
        "action": _action_of(result),
        "tier": entry_tier.value,
        "warnings": result.ceiling_safe_warnings.copy(),
    }


def _refuse_stale_revision(
    *,
    vault_path: Path,
    record: Path,
    revision: int,
    content: str,
    tier: str | None,
    privacy_tier_ceiling: TierCeiling,
    consumer: str,
) -> dict[str, Any] | None:
    """Refuse a write the entry's revision record does not admit (#2233).

    Called with the journal mutation lock held, before any gate reads the
    vault and before anything is staged, so a refused write writes nothing.
    A write admitted here is recorded only once it has landed.

    Args:
        vault_path: Vault root.
        record: The entry's record, from
            :func:`creek_mcp.journal_revisions.revision_record_path`.
        revision: The write's revision.
        content: The entry body, measured for the audit and never recorded.
        tier: The declared tier, as it arrived.
        privacy_tier_ceiling: The caller's ceiling.
        consumer: The audit identity.

    Returns:
        ``None`` when *revision* is above both the last applied revision and
        the tombstone; otherwise the audited refusal, carrying
        :data:`STALE_REVISION_REASON`, or
        :data:`REVISION_STATE_UNREADABLE_REASON` when the record cannot be
        trusted.
    """
    try:
        admitted = read_revision_state(record).admits(revision)
        reason = STALE_REVISION_REASON
    except ValueError:
        admitted = False
        reason = REVISION_STATE_UNREADABLE_REASON
    if admitted:
        return None
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={
            "has_external_id": True,
            "body_len": len(content),
            "tier": tier,
            "revision": revision,
        },
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
    )
    return refusal_response(tool=TOOL_NAME, ceiling=privacy_tier_ceiling, reason=reason)


def journal_ingest_tool(
    *,
    vault_path: Path,
    content: str,
    external_id: str,
    timestamp: str | None = None,
    tier: str | None = None,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
    run: _Runner | None = None,
    storage_scope: str | None = None,
    allow_legacy: bool = False,
    revision: int | None = None,
) -> dict[str, Any]:
    """Ingest one Adepthood journal entry as a vault fragment (idempotently).

    Args:
        vault_path: Vault root.
        content: The journal entry body.
        external_id: The Adepthood-side stable id — the idempotency key. The same
            id updates in place; a new id creates a new fragment.
        timestamp: ISO-8601 entry time; defaults to now (UTC) when absent.
        tier: The entry's privacy tier (``open``/``personal``/``intimate``).
            **Required**: it has no default, and omitting it is refused rather
            than filled in as ``open`` (#1494). Only the caller knows what the
            entry was derived from, so a default here filed intimate-derived
            journal content in the clear.
        privacy_tier_ceiling: The caller's admission ceiling — an entry whose
            tier exceeds it is refused, not downgraded, and so is an update
            that would overwrite a fragment the ceiling could not read.
        consumer: Free-form consumer id for the audit log.
        run: Ingest-runner seam; production passes ``None`` and gets
            :func:`creek.ingest.pipeline.run_ingest`.
        storage_scope: Authenticated consumer identity used only to namespace
            network staging. ``None`` preserves the local MCP path.
        allow_legacy: Reuse a pre-0.16 unscoped path when the HTTP adapter has
            proved the configured consumer is its only possible owner.
        revision: The entry's per-entry revision (#2233), or ``None``. When
            given, a write at or below the revision the entry was last written
            or withdrawn at under *storage_scope* is refused with
            :data:`STALE_REVISION_REASON` before anything is read or staged,
            and a write that lands records it. ``None`` reads and writes no
            revision state, so the call is served exactly as before.

    Returns:
        ``{status, tool, tier_ceiling, external_id, fragment_id, action, tier,
        warnings}`` on success (``action`` ∈
        ``created``/``updated``/``unchanged``; ``warnings`` is the run's
        content-free advisory channel, an empty list when the run was quiet),
        or a structured refusal — the canonical four-key one carrying
        :data:`~creek_mcp.read_gate.GENERIC_ABOVE_CEILING_REASON`, naming
        neither the protected fragment nor its tier, when the overwrite gate
        fires (#970).
    """
    entry_tier = _validated_entry_tier(
        content=content,
        external_id=external_id,
        tier=tier,
        ceiling=privacy_tier_ceiling,
    )
    # A non-tier answer is the refusal a malformed call earned; from here down
    # ``entry_tier`` is narrowed to the parsed tier.
    if not isinstance(entry_tier, PrivacyTier):
        return entry_tier

    revisioned = (
        None
        if revision is None
        else (revision_record_path(vault_path, storage_scope, external_id), revision)
    )
    try:
        with vault_lock(journal_mutation_lock_path(vault_path)):
            if revisioned is not None:
                stale = _refuse_stale_revision(
                    vault_path=vault_path,
                    record=revisioned[0],
                    revision=revisioned[1],
                    content=content,
                    tier=tier,
                    privacy_tier_ceiling=privacy_tier_ceiling,
                    consumer=consumer,
                )
                if stale is not None:
                    return stale
            selected_scope = _selected_storage_scope(
                vault_path,
                external_id,
                storage_scope,
                allow_legacy=allow_legacy,
            )
            result = _ingest_validated_entry(
                vault_path=vault_path,
                content=content,
                external_id=external_id,
                timestamp=timestamp,
                tier=tier,
                entry_tier=entry_tier,
                privacy_tier_ceiling=privacy_tier_ceiling,
                consumer=consumer,
                run=run,
                consumer_scope=selected_scope,
            )
            if revisioned is not None and result["status"] == "ok":
                record_applied(*revisioned)
            return result
    except VaultLockTimeoutError:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason="journal mutation busy",
        )
