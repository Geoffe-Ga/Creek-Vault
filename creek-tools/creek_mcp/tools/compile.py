"""``creek.compile`` MCP tool — roll fragments into a compiled page.

Wraps :func:`creek.compile.engine.compile_to_vault` (FEAT-003).

Four guarantees this module enforces (#848 — before that fix the first
of them was asserted in this docstring and implemented nowhere):

- **The write-side ceiling is checked against the *source* tiers, before
  any state-affecting step.** Compile's variant of the FEAT-011 write-side
  rule gates the classified tiers of the fragments being rolled up
  rather than the tier of the page being created: a caller cannot
  compile a page out of fragments they could not read — nor out of a
  fragment whose *ancestry* they could not read. Since #931 the survey
  ranks the named ids **and** every ancestor reached by walking
  ``parent_id``, because the prompt renders an admitted fragment's
  persisted ``structural_path`` (ancestor headings the splitter baked in
  at ingest) whether or not the caller named the ancestor. An
  above-ceiling ancestor refuses the whole call, with the same
  content-free :data:`_ABOVE_CEILING_REASON` and the same audit row as a
  named-id violation — a distinguishable refusal would be a fresh oracle
  saying "the offender is above you in the tree".
  Since #930 the check is *evaluated by the engine*: this wrapper hands
  :func:`creek.compile.engine.compile_to_vault` a
  :class:`~creek.compile.engine.SourceAdmission` hook, which the engine
  runs on the one ``01-Fragments`` walk it makes, inside the
  content-mutation lock it already holds. It still runs
  ahead of any LLM client being built, any page being written, and any
  paradox being logged — the three places the source ids would
  otherwise escape (enumerated in :func:`compile_tool`). And when that
  client *is* built, it is built **for the routing tier** — the more
  sensitive of the ceiling and the admitted sources — so the source
  titles the prompt carries reach a model only through
  :class:`creek.classify.llm.router.ModelRouter`'s
  ``Intimate``-never-cloud chokepoint (#928). Since #962 the *content*
  half of that tier is derived inside
  :func:`creek.compile.engine.compile_to_vault`, from the fragments it
  loaded itself, and the engine calls the factory; this wrapper
  contributes only the ceiling half, by wrapping the factory it was
  handed. The client is therefore still built after admission and before
  any write, but no longer by evaluating a call argument here.
- **The refusal names nothing.** It carries the fixed
  :data:`_ABOVE_CEILING_REASON`: no ids, no titles, no tiers, not even a
  count of how many sources were above the ceiling.
- **The refusal is audited, while the argument-validation refusals are
  not.** An attempted ceiling violation is an operator-relevant signal;
  a typo'd ``target_kind`` is not. This mirrors ``save`` / ``journal``
  and is a deliberate departure from ``reflect``, which appends
  unconditionally at the top of the call — :func:`compile_tool`
  explains why compile cannot do the same.
- **Admission and content are one snapshot.** The gate and the engine
  share one fragment loader, and since #930 one *call* of it: the engine
  walks ``01-Fragments`` once, inside the content-mutation lock, and both
  the admission decision and the fragments it compiles come from that
  walk. The two can therefore never disagree about which files exist,
  which of them are fragments, or what tier any of them carries (see
  :func:`_survey_sources`).

**Idempotency semantics (audit-dedup only).** The wrapper fingerprints
the target file after each compile and stamps the hash under
``00-Creek-Meta/audit/compile-<target_id>.hash``. On a re-run whose
output matches the stored hash, the wrapper returns ``status="noop"``
**and skips the audit-log append** — but the underlying engine still
ran (LLM call + file write). This satisfies the FEAT-011 acceptance
test ("re-invoking ``creek.compile`` doesn't double-write audit
entries on no-op runs"); it deliberately does *not* attempt to skip
the LLM call itself, because that would require an input fingerprint
(source fragment IDs + bodies + prompt) the wrapper does not own.
Engine-side LLM-call dedup is tracked separately as a follow-up.
"""

from __future__ import annotations

import hashlib
import logging
from typing import TYPE_CHECKING, Any, Final, NamedTuple, Protocol, cast

from creek._fslock import VaultLockTimeoutError
from creek.classify.llm.providers import PROVIDER_CALL_FAILURES
from creek.classify.llm.router import IntimateRoutingError
from creek.compile.engine import (
    TARGET_KINDS,
    CompileRequestError,
    SourceAdmissionRefusedError,
    compile_to_vault,
)
from creek.vault.mutations import (
    CONTENT_MUTATION_BUSY_REASON,
    ContentMutationBusyError,
)
from creek_mcp.audit import MCPAuditLog
from creek_mcp.tier_ceiling import (
    TierCeiling,
    refusal_response,
    routing_tier,
    write_tier_allowed,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from creek.classify.privacy_filter import AncestorIndex
    from creek.compile.engine import CompileLLM, SourceAdmission
    from creek.models import CompileTargetKind, PrivacyTier

TOOL_NAME = "creek.compile"

logger = logging.getLogger(__name__)

COMPILE_PROVIDER_FAILED_REASON: Final[str] = "LLM provider call failed for compile"
"""The fixed refusal when the compile LLM provider failed (#2074).

Answered for every member of
:data:`~creek.classify.llm.providers.PROVIDER_CALL_FAILURES` other than the
router's :class:`~creek.classify.llm.router.IntimateRoutingError`: a vendor 4xx
whose own message :func:`creek.classify.llm.providers._error_detail` forwards,
an Ollama ``httpx`` error carrying its URL, a provider that could not be built.
That text rides only the operator log's traceback.

There is deliberately no separate "unavailable" constant, as ``creek.draft``
has: the engine both builds the client (through the factory this tool wraps)
and calls it, inside one ``compile_to_vault`` call, so this boundary cannot tell
a provider that was never built from one that failed mid-call.
"""

COMPILE_FAILED_REASON: Final[str] = "compile failed"
"""The fixed refusal for any other engine failure (#2074).

The fail-closed fallback: an ``OSError`` from resolving or writing the target
page (whose text names a vault path), a pydantic ``ValidationError`` raised
while reading a page's existing provenance (whose text can quote vault
frontmatter), or any other exception creek did not phrase for a client. Only
:class:`~creek.compile.engine.CompileRequestError` is echoed; everything else
answers this and leaves its text on the operator log's traceback.
"""

# The above-ceiling refusal reason is a fixed string naming no fragment id, no
# title, no tier, and no count. Echoing the offending ids would turn a single
# call into a bulk tier-classification oracle — submit 100 ids, learn 100 tiers
# in one round trip. A count would be nearly as useful to an attacker: it makes
# group testing *exact*, so a caller could binary-search a batch knowing
# precisely how many above-ceiling ids each half holds.
#
# SINCE #931 THE BOOL ANSWERS A WIDER PROPOSITION: not "a named id is above
# your ceiling" but "a named id *or any of its transitive ancestors* is above
# your ceiling". Re-analysed and accepted as no worse than the residual below,
# and in one respect better:
#
# - It is one bit per ancestry chain, and it does not localise the offender.
#   Ids are derivable *downward* only (``generate_child_fragment_id`` hashes
#   ``f"{parent_id}:{level}:{index}"``), so a caller cannot enumerate upward
#   from an admitted child to name the ancestor the bit refers to.
# - It is strictly less than what the bug leaked, which was the ancestor's
#   literal heading text into a compiled page the caller then reads.
# - It *degrades* the group-testing oracle below: subset resubmission can no
#   longer isolate a named id's own tier, because an above-ceiling ancestor
#   contaminates every subset containing any of its descendants.
#
# ACCEPTED RESIDUAL RISK: a bare boolean is still a group-testing oracle — a
# caller who resubmits subsets of a batch identifies every above-ceiling id in
# O(k log n) calls. Two things that argument must NOT lean on:
#
# - *Id unguessability is not a control here.* Ids are deterministic
#   (``creek.ingest.base.generate_fragment_id`` hashes source+timestamp+content;
#   ``generate_child_fragment_id`` hashes ``f"{parent_id}:{level}:{index}"``), so
#   from a single admitted parent id a caller can enumerate every child id with
#   no knowledge of the content. The id space around known content IS sweepable;
#   only a blind sweep of the full 48-bit space is infeasible.
# - *Probe cost does NOT leak where the offending fragment sits.* The walk that
#   makes that true left this module with the code it describes (#958): it is
#   now ``creek.classify.privacy_filter.source_tiers``, whose docstring carries the
#   full analysis — the loader materialises the whole directory before
#   returning and the id filter runs to completion, so the cost of a probe is
#   uniform *by construction* rather than resting on an accident of iteration
#   order. The reasoning moved rather than being dropped because the property
#   is now shared: switching that one function to a lazy loader would re-open
#   the timing channel here and in ``creek.draft`` at the same time. Compile
#   ranks ancestry (#931) through ``AncestorIndex.chain_tiers`` over the index
#   the engine builds from its single walk (#930), which preserves the
#   property in both halves: one non-short-circuiting walk
#   (``creek.compile.engine._load_fragments_for_compile`` materialises the
#   whole corpus before admission is asked), then an exhaustive ranking of
#   every resolved id's whole chain before any decision is read
#   (``AncestorIndex.chain_tiers`` rule (f)). A lazy per-parent lookup would
#   re-open the channel this constant guards.
#
# Accepted because the real control is the audit trail, not id entropy: every
# True probe appends a ``creek.compile`` entry distinguishable from a success
# (no ``created_path``, no ``affected_fragment_ids``), so a sweep is detectable
# by rate. Noting the attacker's counter honestly — appending one known-missing
# id makes the negative half fall through to the engine's not-found refusal,
# which is NOT audited, so only positive probes are logged. Accepted also
# because *some* distinguishable refusal is required for a legitimate client's
# bug to be debuggable at all.
_ABOVE_CEILING_REASON: Final[str] = "source fragments exceed tier ceiling"


class CompileLLMFactory(Protocol):
    """Tier-keyed builder for the prompt → JSON-text LLM client.

    ``factory(tier)`` returns the client for a call carrying *tier*
    content. The production factory resolves through
    :class:`creek.classify.llm.router.ModelRouter`, so an ``INTIMATE``
    tier is forced onto the local model — or refused — rather than
    egressing (#928); this module never picks a provider itself. Nor,
    since #962, does it derive the whole tier: the engine supplies the
    sources' content tier and this module reconciles it against the
    caller's ceiling (:func:`creek_mcp.tier_ceiling.routing_tier`).

    The factory is invoked lazily so an unconfigured LLM provider only
    fails the ``creek.compile`` invocation, not server startup — and not
    at all when the source-tier admission refuses. The server bootstrap
    supplies a production factory; tests pass a stub.
    """

    def __call__(self, tier: PrivacyTier) -> CompileLLM: ...


def _fingerprint(path: Path) -> str | None:
    """Return a content hash for *path* or ``None`` if it does not exist."""
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _SourceGate(NamedTuple):
    """The admission signal one ranking of the requested sources yields.

    A single field, and still a :class:`~typing.NamedTuple` rather than a
    bare ``bool``: the anti-vacuous-truth property in :func:`_survey_sources`
    depends on the return type not being truthy-by-construction, and
    :mod:`creek_mcp.read_gate` pins ``_survey_sources`` as this tool's gate
    symbol. It carried a second ``max_tier`` field until #962 moved routing
    into the engine.

    Attributes:
        above_ceiling: Whether at least one requested fragment sits above
            the caller's ceiling, i.e. whether the call must be refused.
    """

    above_ceiling: bool


def _survey_sources(
    ancestors: AncestorIndex,
    fragment_ids: Sequence[str],
    ceiling: TierCeiling,
) -> _SourceGate:
    """Survey the requested source fragments for an admission decision.

    Deliberately *not* named as a predicate. It returns a
    :class:`_SourceGate`, not a bool, so ``if _survey_sources(...)`` would be
    vacuously true; the caller must branch on ``.above_ceiling`` explicitly.

    **It reads the engine's walk, not one of its own (#930).** *ancestors* is
    the whole-corpus index :func:`creek.compile.engine._load_fragments_for_compile`
    builds from the single :func:`creek.vault.reader.iter_vault_fragments`
    pass it makes inside the content-mutation lock, and this survey runs as
    the :class:`~creek.compile.engine.SourceAdmission` hook
    :func:`_ceiling_admission` hands the engine. So the set of files this gate
    inspects and the set the engine compiles are not merely identical by
    construction — the shared-loader argument #848 made against a bespoke
    ``frontmatter.load`` scan, which would read files
    :func:`creek.vault.reader.try_load_fragment` rejects — they are the *same
    records*. A file the loader skips (unreadable, non-fragment,
    schema-invalid) is invisible to gate and engine alike, and so fails closed
    to the engine's "not found".

    Before #930 this survey walked the vault itself, outside the lock, and
    the engine then walked it again inside. A concurrent writer that *raised*
    a fragment's tier between the two (``creek classify``, the
    ``creek.classify`` MCP tool) was **admitted** under the pre-write tier and
    compiled under the post-write one. Moving the decision into the engine's
    walk closes that, and it has to be a hook rather than a load in this
    wrapper: :func:`creek._fslock.vault_lock` is non-reentrant, so this
    wrapper cannot take the content lock around ``compile_to_vault`` (which
    takes it itself), and a load taken *before* the engine's lock is
    unserialised against ``creek classify`` however few walks there are.

    Residual risks, stated rather than left for a reader to assume away:

    - **Text-editor writes are not coordinated by the lock.** One can still
      land while a compile runs. What it can no longer do is split admission
      from content: both come from the one snapshot, so a write after the
      walk is simply not part of this compile.
    - **Under lock contention a would-be refusal is the busy refusal.** A
      call that cannot take the content lock within its bounded wait returns
      :data:`creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON` without
      admission ever being evaluated, and that refusal is not audited. It is
      content-free and independent of every tier, so it is no oracle — but a
      ceiling probe sent while the vault is busy leaves no audit row. That gap
      is accepted (#2071): unaudited busy is the convention ``creek.classify``,
      ``creek.link`` and ``creek.upload`` already follow, and a busy probe
      learns nothing because admission never ran.
    - **A refused probe now holds the content lock for one walk**, and so
      creates the zero-byte ``00-Creek-Meta/locks/content-mutations.lock``
      if it did not already exist. The file carries no vault-derived bytes.

    Admission is decided by :func:`creek_mcp.tier_ceiling.write_tier_allowed`
    rather than the :func:`~creek_mcp.tier_ceiling.tier_allowed` it delegates
    to. The two are behaviourally identical today, but this is a *write* tool
    enforcing the FEAT-011 write-side rule, and keeping every write gate on one
    predicate (``save.py``, ``journal.py``, here) means ``grep
    write_tier_allowed`` enumerates them all — and any future divergence
    between the read-side and write-side rules lands compile on the correct
    side automatically. For the same reason there is deliberately no
    ``ceiling is TierCeiling.ALL`` fast path: a second route to the answer
    would silently desync if ``ALL``'s semantics ever changed.

    Args:
        ancestors: The whole-corpus index from the engine's one walk.
        fragment_ids: The ids the caller asked to compile. An id with no
            matching fragment in the vault is **not** a violation — it
            contributes nothing to the ranking and falls through to the
            engine's ``ValueError("Fragment(s) not found in vault: ...")`` so
            a legitimate caller still learns the id does not resolve. The
            engine raises that only after this survey has admitted the call,
            so an above-ceiling id still wins over a missing one.
        ceiling: The caller's declared ceiling.

    Since #931 the ranking is
    :meth:`~creek.classify.privacy_filter.AncestorIndex.chain_tiers` rather
    than the ancestry-blind ``source_tiers``, so "requested fragment" below
    means the named ids **and** their ancestors. Compile is the only
    tool that needs the wider survey: its prompt renders an admitted
    fragment's persisted ``structural_path``, which is a list of ancestor
    headings, so #848's named-ids-only gate admitted an ``open`` child of an
    ``intimate`` parent and shipped the parent's heading to the provider.
    ``draft`` / ``journal`` / ``upload`` render no breadcrumb and keep the
    narrower survey deliberately.

    Returns:
        A :class:`_SourceGate` whose ``above_ceiling`` is ``True`` when at
        least one requested fragment — or one of its ancestors — is above
        *ceiling*. The two are deliberately indistinguishable in the result
        and everywhere downstream of it.

        The refusal decision is deliberately a bare bool: the offending ids
        never leave this function; see :data:`_ABOVE_CEILING_REASON` for why.
        The companion invariant — that a tier derived from the sources **must
        never appear in any response, refusal reason, or audit payload**,
        because echoing it would hand the caller the per-call
        tier-classification oracle that constant exists to prevent, strictly
        worse than the bool (which says only "something you named is above
        your ceiling") — is now enforced structurally rather than by
        discipline: since #962 the routing tier is derived inside
        ``creek.compile.engine`` from fragments it loaded itself and never
        reaches this wrapper at all, so there is nothing here to leak.
    """
    # Compile ranks ancestry (#931) because compile — alone among the
    # source-tier gates — renders an admitted fragment's ancestors into its
    # prompt. ``chain_tiers`` is exhaustive by rule (f): every resolved id's
    # chain is ranked before the reduction below reads any of it.
    tiers = ancestors.chain_tiers(fragment_ids)
    return _SourceGate(
        above_ceiling=any(not write_tier_allowed(tier, ceiling) for tier in tiers),
    )


def _ceiling_admission(ceiling: TierCeiling) -> SourceAdmission:
    """Return the engine admission hook enforcing *ceiling* (#930).

    The hook is :func:`_survey_sources` and nothing more, adapted to the
    :class:`~creek.compile.engine.SourceAdmission` shape: the engine supplies
    the index from its one walk and the requested ids, and reads back whether
    the call may proceed. A refusal surfaces from ``compile_to_vault`` as
    :class:`~creek.compile.engine.SourceAdmissionRefusedError`, which
    :func:`compile_tool` audits and answers with :data:`_ABOVE_CEILING_REASON`.

    Args:
        ceiling: The caller's declared ceiling.

    Returns:
        A hook admitting a compile only when no requested fragment, and no
        ancestor of one, ranks above *ceiling*.
    """

    def _admit(ancestors: AncestorIndex, fragment_ids: Sequence[str], /) -> bool:
        """Admit the compile when nothing it would render is above *ceiling*."""
        return not _survey_sources(ancestors, fragment_ids, ceiling).above_ceiling

    return _admit


def _compile_reason(exc: Exception) -> str:
    """Return the refusal reason for an engine failure (#2074).

    Args:
        exc: What ``compile_to_vault`` raised, past the admission and busy
            arms.

    Returns:
        The exception's own text for the two creek-written cases — a
        :class:`~creek.compile.engine.CompileRequestError`, and the router's
        :class:`~creek.classify.llm.router.IntimateRoutingError`, the residual
        ``creek.draft`` and ``creek.author`` keep too — then
        :data:`COMPILE_PROVIDER_FAILED_REASON` for any other
        :data:`~creek.classify.llm.providers.PROVIDER_CALL_FAILURES` member,
        and :data:`COMPILE_FAILED_REASON` for everything else. The router's
        error is a ``RuntimeError``, so it is named before the provider tuple
        would claim it. There is no
        :class:`~creek.classify.llm.providers.RequestKeyRejectedError` branch:
        compile takes no request-scoped key, so that error cannot arise here,
        and were it to it is a ``RuntimeError`` that reads as a provider
        failure.
    """
    if isinstance(exc, (CompileRequestError, IntimateRoutingError)):
        return str(exc)
    if isinstance(exc, PROVIDER_CALL_FAILURES):
        return COMPILE_PROVIDER_FAILED_REASON
    return COMPILE_FAILED_REASON


def _compile_refusal(exc: Exception, ceiling: TierCeiling) -> dict[str, Any]:
    """Log an engine failure for the operator and return its refusal (#2074).

    A :class:`~creek.compile.engine.CompileRequestError` is the caller's own
    malformed or unresolvable request, answered in creek-written text and not
    logged: it is no operator signal, as the argument-validation refusals in
    :func:`compile_tool` are not. Every other failure is logged exactly once,
    with a message carrying the exception's type name only; its text — a
    vendor 4xx message, an Ollama URL, a vault path — rides the traceback,
    passed explicitly rather than read from the handler's context.

    Args:
        exc: What ``compile_to_vault`` raised.
        ceiling: The caller's declared tier ceiling, echoed by the refusal.

    Returns:
        The structured ``refused`` response; see :func:`_compile_reason`.
    """
    if not isinstance(exc, CompileRequestError):
        logger.exception(
            "compile refused on an engine failure: %s",
            type(exc).__name__,
            exc_info=exc,
        )
    return refusal_response(
        tool=TOOL_NAME, ceiling=ceiling, reason=_compile_reason(exc)
    )


def compile_tool(
    *,
    vault_path: Path,
    fragment_ids: list[str],
    target_kind: str,
    target_id: str,
    target_title: str,
    llm_factory: CompileLLMFactory,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
) -> dict[str, Any]:
    """Compile *fragment_ids* into a compiled-layer page and audit the run.

    A re-run whose output matches the last hash returns ``status="noop"``
    and the wrapper skips the audit-log append. The engine still runs
    every call; see the module docstring for the idempotency scope.

    Args:
        llm_factory: Tier-keyed builder for the compile LLM client;
            ``llm_factory(tier)`` returns it. It is not called here: it is
            wrapped and handed to the engine, which calls it once, with the
            content tier of the fragments it loaded. The wrapper folds in
            *privacy_tier_ceiling* so the tier the factory finally sees is
            the more sensitive of the two, and the production factory's
            router forces an intimate compile onto the local model
            (#928/#962). Nothing is built when the source-tier gate refuses,
            nor when the engine cannot resolve a requested id.
        privacy_tier_ceiling: The caller's ceiling. Compile's variant of
            the FEAT-011 write-side rule gates the *source* fragments'
            classified tiers, not the tier of the content created (which
            is what ``save`` gates): rolling an ``intimate`` fragment
            into a compiled page under ``ceiling=open`` is refused,
            because the page, its provenance, and the compile prompt
            would each carry content the caller cannot read.

    Returns:
        ``{status, tool, tier_ceiling, ...}`` — ``ok`` with the written
        ``compiled_path``, ``noop`` when a re-run reproduced the stored
        hash, or a structured ``refused`` response for one of: an
        unknown *target_kind*; an empty *fragment_ids*; a source
        fragment above *privacy_tier_ceiling*
        (:data:`_ABOVE_CEILING_REASON`, #848 — the only refusal that is
        audited); a busy vault
        (:data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON`,
        unaudited by decision, #2071); or an engine failure, answered by
        :func:`_compile_refusal` — a
        :class:`~creek.compile.engine.CompileRequestError` (an id that
        does not resolve, a target that escapes its directory, a
        malformed LLM payload) and the router's
        :class:`~creek.classify.llm.router.IntimateRoutingError` keep
        their creek-written text, a provider failure is
        :data:`COMPILE_PROVIDER_FAILED_REASON`, and anything else is
        :data:`COMPILE_FAILED_REASON` (#2074).
    """
    if target_kind not in TARGET_KINDS:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=(
                f"unknown target_kind {target_kind!r}; "
                f"supported: {', '.join(TARGET_KINDS)}"
            ),
        )
    if not fragment_ids:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason="fragment_ids must be non-empty",
        )

    # The write-side source-tier gate (#848), evaluated since #930 by the
    # engine on its one walk, inside the content-mutation lock, through the
    # ``admit_sources`` hook passed below. Its position is load-bearing in
    # both directions.
    #
    # It sits *below* the two argument-validation refusals above because
    # neither ordering leaks — those checks read only caller-supplied input and
    # touch no vault state, so they can answer nothing about the corpus. The
    # tiebreaker is cost asymmetry: admission needs a full ``01-Fragments``
    # walk, so gating first would let any caller force a 35k-file parse with a
    # syntactically invalid call.
    #
    # It sits *above* everything else the engine does — the engine evaluates
    # the hook straight after its load — because each of those steps hands the
    # source fragments somewhere the caller is not admitted to:
    #
    # - ``compile_to_vault`` builds an LLM client from the factory passed
    #   below, and the prompt the engine builds emits ``id:`` and ``title:``
    #   for every source unconditionally (``_fragment_excerpt_for_prompt``
    #   redacts only the *body*). That provider is tier-routed — the engine
    #   keys the factory with the sources' content tier and the wrapper below
    #   folds in the ceiling, so an admitted intimate source is forced onto
    #   the local model or refused (#928/#962). Routing is not admission,
    #   though: sending a fragment the caller may not read to a *local* model
    #   still hands it to a summariser they were never admitted to, and the
    #   compiled page that summary lands in is the leak. So the gate must
    #   still win.
    # - ``compile_to_vault`` writes the compiled page — carrying per-claim
    #   provenance that names the source ids — into ``02-Threads`` /
    #   ``03-Eddies`` / ``06-Frequencies``, pages any ``open``-ceiling read
    #   tool then serves: intimate ids laundered into open-tier artifacts.
    # - ``_append_paradox_log`` writes LLM-authored text plus the source ids to
    #   ``00-Creek-Meta/Processing-Log/paradoxes-during-compile.jsonl``.
    # - the hash marker further below: a refused call must leave zero
    #   idempotency state behind.
    #
    # The gate also deliberately wins over the engine's missing-id
    # ``ValueError`` (the engine runs the hook before it checks for missing
    # ids). Were it the other way round, a caller could pair one above-ceiling
    # id with a batch of guesses and read back from the "not found" list which
    # of those guesses exist.
    #
    # The refusal is audited after ``compile_to_vault`` has returned, so the
    # audit append happens with the content lock already released; it touches
    # only the MCP audit log, never vault content.
    #
    # This refusal is audited while the two argument-validation refusals above
    # are not, mirroring ``save_tool`` / ``journal_ingest_tool``: an attempted
    # ceiling violation is an operator-relevant signal, a malformed call is
    # not. That is a deliberate departure from ``reflect_tool``, which appends
    # unconditionally at the top of the function. Appending unconditionally
    # here would append on *every* compile including no-ops, breaking
    # ``test_compile_writes_audit_then_noop_on_re_run`` — the FEAT-011
    # acceptance test asserting exactly one ``creek.compile`` entry across two
    # calls. Compile's audit contract is "one entry per materially-new page",
    # not "one entry per call".
    #
    # The audited args carry no source content: ``summarise_args`` collapses
    # ``fragment_ids`` to ``{"count": N}``, and ``affected_fragment_ids`` — the
    # one field the log persists verbatim — is omitted, as are ``created_path``
    # and ``created_tier`` (nothing was created). ``target_title`` is omitted
    # too: caller free text, irrelevant to a refusal.
    kind = cast("CompileTargetKind", target_kind)
    try:
        written = compile_to_vault(
            fragment_ids=fragment_ids.copy(),
            vault_path=vault_path,
            target_kind=kind,
            target_id=target_id,
            target_title=target_title,
            # The engine supplies the *content* tier, from the fragments it
            # loaded; this wrapper reconciles it against the ceiling the caller
            # declared, taking the more sensitive of the two. That
            # reconciliation belongs here and only here: it is the MCP's,
            # because only the MCP has a caller to reconcile against. So no
            # declaration buys cloud routing for intimate content — a low
            # ceiling loses to the sources' own tiers, and low-tier sources
            # lose to a high ceiling. (``creek compile`` correctly has no
            # ceiling term at all; its operator is the vault owner.) The engine
            # runs this only after ``admit_sources`` has admitted the call, so
            # a refused call still reaches no provider.
            llm_factory=lambda content_tier: llm_factory(
                routing_tier(privacy_tier_ceiling, content_tier),
            ),
            admit_sources=_ceiling_admission(privacy_tier_ceiling),
        )
    except SourceAdmissionRefusedError:
        MCPAuditLog(vault_path).append(
            tool=TOOL_NAME,
            args={
                "target_kind": target_kind,
                "target_id": target_id,
                "fragment_ids": fragment_ids.copy(),
            },
            tier_ceiling=privacy_tier_ceiling,
            consumer=consumer,
        )
        return refusal_response(
            tool=TOOL_NAME, ceiling=privacy_tier_ceiling, reason=_ABOVE_CEILING_REASON
        )
    except (ContentMutationBusyError, VaultLockTimeoutError):
        # Acquiring the content lock past its wait is ContentMutationBusyError
        # (#2087). The bare-timeout arm is kept on purpose: a lock timeout
        # under the engine's hold still reads busy, as it always has, rather
        # than escaping as a FastMCP error or a /v1 job `internal_error`.
        # Unaudited, and accepted as such (#2071): see ``_survey_sources``.
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=CONTENT_MUTATION_BUSY_REASON,
        )
    except Exception as exc:
        # Fail closed (#2074). This arm must stay *below* the two above:
        # neither SourceAdmissionRefusedError nor ContentMutationBusyError is a
        # ValueError or RuntimeError, so a catch-all placed first would answer
        # the audited ceiling refusal and the busy refusal with the generic
        # reason. BaseException (KeyboardInterrupt, SystemExit) still escapes.
        return _compile_refusal(exc, privacy_tier_ceiling)

    # Both sides resolved: the engine answers with a resolved path, so a vault
    # reached through a symlink would otherwise raise after the page is written.
    relative = str(written.resolve().relative_to(vault_path.resolve()))
    post_hash = _fingerprint(written)
    pre_hash_marker_path = (
        vault_path / "00-Creek-Meta" / "audit" / f"compile-{target_id}.hash"
    )
    pre_hash = (
        pre_hash_marker_path.read_text(encoding="utf-8")
        if pre_hash_marker_path.exists()
        else None
    )
    if pre_hash is not None and pre_hash == post_hash:
        return {
            "status": "noop",
            "tool": TOOL_NAME,
            "tier_ceiling": privacy_tier_ceiling.value,
            "compiled_path": relative,
            "affected_fragment_ids": fragment_ids.copy(),
        }

    pre_hash_marker_path.parent.mkdir(parents=True, exist_ok=True)
    if post_hash is not None:
        pre_hash_marker_path.write_text(post_hash, encoding="utf-8")

    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={
            "target_kind": target_kind,
            "target_id": target_id,
            "target_title": target_title,
            "fragment_ids": fragment_ids.copy(),
        },
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
        created_path=relative,
        created_tier=None,
        affected_fragment_ids=fragment_ids.copy(),
    )
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "compiled_path": relative,
        "target_kind": target_kind,
        "target_id": target_id,
        "affected_fragment_ids": fragment_ids.copy(),
    }
