"""``creek.draft`` MCP tool — generate an essay draft from a mined idea.

The wrapper accepts an injectable, **tier-keyed** ``llm_factory`` so
tests can exercise it without hitting a real model. In production the
server bootstrap injects a factory that resolves the provider through
:class:`creek.classify.llm.router.ModelRouter`, so an intimate draft is
forced onto the local model — or refused — instead of egressing (#958).
This module never picks a provider itself; it derives the routing tier
and hands it over.

Three properties of that routing rule, none of them visible at the call
site, all of them load-bearing:

- **The tier is derived from every fragment the prompt carries, not just
  the seed's ``source_fragments``.** The ``## Threads`` and ``## Eddies``
  sections render compiled-page bodies and frontmatter descriptions with
  no tier filtering of their own
  (``creek.generate.drafts.DraftGenerator._compose_thread_section`` /
  ``._compose_eddy_section``, fed by
  :func:`creek.generate.drafts._load_threads_by_id` /
  :func:`creek.generate.drafts._load_eddies_by_id`) — and they *cannot*
  filter, because neither :class:`~creek.models.Thread` nor
  :class:`~creek.models.Eddy` carries a ``privacy_tier`` to filter on.
  Until #1013 that let a compiled page summarising ``intimate``
  fragments reach a cloud provider on a draft routed ``open``: the #931
  laundering shape, where a derived artifact carries above-ceiling
  content past a source-tier computation that cannot see it.

  :func:`_compiled_source_ids` closes it by surveying what those pages
  already record — :attr:`~creek.models.CompiledPage.provenance`, the
  fragment ids behind each claim — and folding those ids into the same
  survey the seed's own sources go through. A named thread or eddy whose
  sources cannot be enumerated (no compiled page, or a page recording no
  provenance) fails closed to ``intimate``. Since #1538 the rule itself
  lives in :func:`creek.generate.compile_routing.compiled_source_ids`,
  shared with the ``creek draft`` CLI, which had the identical hole for
  the identical reason: it could not import this module, so the survey
  had to move to the ``creek`` side rather than be written twice.

  The blast radius is deliberate and worth knowing: a vault whose
  compiled pages predate provenance recording will route every threaded
  draft to the local model. That is the safe direction, but it is a
  behaviour change, not a no-op.
- **The ceiling alone is not sufficient** — which is the whole reason
  the sources are surveyed at all.
  :func:`creek.generate.drafts._render_fragment_section` emits
  ``### {fid}: {fragment.title}`` unconditionally, and under an ``open``
  ceiling :func:`creek.classify.privacy_filter.filter_fragments_by_tier`
  replaces a *personal* fragment's body with
  ``[Personal-tier summary: {title}]`` rather than dropping the fragment
  — so a personal fragment's id and title reach the prompt even though
  its body was redacted. Routing on ``routing_tier(ceiling, None)``
  would hand those to the cloud ``generation`` stage on the caller's
  say-so. ``intimate`` fragments, by contrast, are dropped outright at
  ceilings below intimate, so the personal case is the one that makes
  the survey necessary.
- **The derived tier never leaves this module.** It must not appear in
  any response, refusal reason, or audit payload: echoing it would hand
  the caller a per-call tier-classification oracle over the corpus — the
  same invariant :mod:`creek_mcp.tools.compile` documents in
  :func:`~creek_mcp.tools.compile._survey_sources`, where since #962 it
  holds structurally: that wrapper derives no tier at all, because the
  compile engine derives its own. The audit append records only the
  caller's own declared ceiling, and an ``ok`` response carries no tier
  at all.

  One narrow exception, stated rather than left implied because the
  claim above would otherwise be false: when the router refuses, the
  refusal reason is
  :class:`~creek.classify.llm.router.IntimateRoutingError`'s own message,
  which names the word "Intimate" and the configured cloud provider.
  That is a one-bit signal, and an *ambiguous* one — the fail-closed
  default routes a named-but-unresolved id as ``INTIMATE`` too, so the
  message cannot distinguish "a source really is intimate" from "an id
  did not resolve". It is also unreachable on any correctly-configured
  vault: it fires only when ``generation`` **and** ``default`` are both
  cloud, i.e. when no intimate content could be processed at all. This
  is the same residual ``creek.compile`` already accepts for the same
  error, and it is deliberately not widened here.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final, Protocol

import frontmatter

from creek.classify.llm.providers import (
    PROVIDER_CALL_FAILURES,
    REQUEST_KEY_REJECTED_REASON,
    RequestKeyRejectedError,
)
from creek.classify.llm.router import IntimateRoutingError
from creek.classify.privacy_filter import (
    max_source_tier,
    recorded_override,
    source_tiers,
)
from creek.config import CONFIG_LOAD_FAILURES, load_vault_config
from creek.generate.ai_style.fingerprint import load_fingerprint
from creek.generate.ai_style.guard import VOICE_GUARD_STATUS_KEY
from creek.generate.ai_style.rating import VOICE_RATING_KEY
from creek.generate.compile_routing import (
    NO_COMPILED_SOURCES,
    CompiledSources,
    load_compiled_pages,
)
from creek.generate.drafts import (
    INFERENCE_SOURCE_FRONTMATTER_KEY,
    DraftGenerator,
    DraftLLMResponse,
    rendered_compiled_sources,
)
from creek.generate.grounding import GroundingThresholds, default_embedding_fn
from creek.generate.mining import IdeaMiner
from creek.link.embeddings import (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    EmbeddingModelUnavailableError,
)
from creek.models import Phase, PrivacyTier
from creek.progress import CompositionStage, StageCallback, ignore_stage
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS
from creek_mcp.audit import MCPAuditLog
from creek_mcp.config_refusal import config_unavailable_refusal
from creek_mcp.grounding_route import mining_similarity
from creek_mcp.tier_ceiling import (
    TierCeiling,
    refusal_response,
    routing_tier,
    to_privacy_override,
)

if TYPE_CHECKING:
    from pathlib import Path

    from creek.config import CreekConfig
    from creek.generate.mining import IdeaSeed
    from creek_mcp.provenance import InferenceProvenance

TOOL_NAME = "creek.draft"

logger = logging.getLogger(__name__)

DRAFT_PROVIDER_UNAVAILABLE_REASON: Final[str] = "LLM provider unavailable for draft"
"""The fixed refusal when the draft provider could not be built (#2073).

Answered for any failure of the tier-keyed factory other than the router's
:class:`~creek.classify.llm.router.IntimateRoutingError`: a provider that is
unavailable or not the pinned model, or a constructor that refused (a missing
key or consent). It is the prefix of the server's own
``LLM provider unavailable for draft. Check ...`` text on purpose; the
remediation half of that text now rides only the operator log's traceback.
"""

DRAFT_PROVIDER_FAILED_REASON: Final[str] = "LLM provider call failed for draft"
"""The fixed refusal when the draft provider was built but the call failed (#2073).

Distinct from :data:`DRAFT_PROVIDER_UNAVAILABLE_REASON` because a provider that
answered with a 4xx, returned an empty body or dropped the connection is not
one that is missing. The vendor's own message — which
:func:`creek.classify.llm.providers._error_detail` forwards for a 4xx — and an
Ollama URL ride only the operator log's traceback, never the refusal.
"""

_CONFIG_UNAVAILABLE_PREFIX: Final[str] = "draft unavailable: "
"""How a refusal for an unloadable vault config opens; a type name follows (#2096)."""

DRAFT_STAGES: Final[tuple[CompositionStage, ...]] = tuple(CompositionStage)
"""The six boundaries a ``creek.draft`` call reports, in order (#1966)."""

_JOB_RESULT_KEYS: Final[tuple[str, ...]] = (
    "status",
    "tool",
    "tier_ceiling",
    "draft_path",
    "idea_strategy",
    "source_count",
    "voice_guard_status",
    "voice_rating",
)
"""The content-free keys of a success envelope a job record always keeps.

``title`` and ``source_fragments`` are the two keys left out, on purpose: the
first is the seed's own title, the second names fragments. A job result is
served to whoever holds the handle, possibly long after the call, so it keeps
only paths, counts and status words (#1966).
"""


class _DraftLLM(Protocol):
    """A prompt-completion callable returning the draft body."""

    # Positional-only (`/`) to match the canonical
    # :data:`creek.generate.drafts.DraftLLM` alias, which is a bare
    # ``Callable[[str], ...]`` and therefore names no parameter;
    # ``DraftGenerator`` likewise calls ``self._llm(prompt)`` positionally.
    # Without the `/` this Protocol would demand a keyword every real
    # implementor is free not to offer — do not drop it.
    def __call__(self, prompt: str, /) -> str | DraftLLMResponse:
        """Return the completion for *prompt*, with its stop reason when known."""


class DraftLLMFactory(Protocol):
    """Tier-keyed builder for the prompt → draft-body LLM client.

    ``factory(tier)`` returns the client for a call carrying *tier*
    content. The production factory resolves through
    :class:`creek.classify.llm.router.ModelRouter`, so an ``INTIMATE``
    draft is forced onto the local model — or refused — rather than
    egressing (#958); this module never picks a provider itself, it only
    derives the routing tier (:func:`_source_routing_tier`) and hands it
    over.

    The factory is invoked lazily so an unconfigured LLM provider only
    fails an actual ``creek.draft`` invocation, not server startup — and
    not at all on the paths that return before a prompt exists (no idea
    seeds, out-of-range index). The server bootstrap supplies a
    production factory; tests pass a stub.
    """

    def __call__(self, tier: PrivacyTier) -> _DraftLLM: ...


def _source_routing_tier(
    vault_path: Path, idea: IdeaSeed, ceiling: TierCeiling
) -> PrivacyTier:
    """Return the tier this draft's LLM call must be keyed with (#958).

    Split out of :func:`draft_tool` to keep that function within the
    complexity budget, and because the empty-sources branch below needs
    more justification than a call site can carry.

    **An empty ``source_fragments`` is not the same as "nothing
    resolved".** The distinction has to be made *before* the survey runs,
    because :func:`creek.classify.privacy_filter.source_tiers` returns an empty
    list for both cases and the two must route differently:

    - ``source_fragments == ()`` means there is no vault content in this
      prompt at all. ``UNEXPLORED_ONTOLOGY`` is the only seed strategy
      that produces it (``creek.generate.mining._seed_from_ontology_tuple``),
      and it is also the only one with empty ``threads`` *and* empty
      ``eddies`` — its title and description are built purely from
      ontology enum labels. Failing closed to ``INTIMATE`` here would
      push every unexplored-ontology draft onto the local model for no
      privacy gain whatsoever, so the ceiling alone decides.
    - Sources were named but none resolved: fail closed to ``INTIMATE``.
      That default is not spelled out here — it belongs to the shared
      :func:`creek.classify.privacy_filter.max_source_tier` called below,
      which ``creek.compile.engine._routing_tier_for`` reduces with too,
      so the two tools cannot drift. With no evidence about what the call
      would carry, the safe assumption is the worst one.

    Reconciliation goes through the shared
    :func:`creek_mcp.tier_ceiling.routing_tier` rather than a bespoke
    ``max``: it takes the more sensitive of the ceiling-derived tier and
    the content tier, which is what makes the result uncheatable from
    outside. A caller can neither declare a low ceiling to win cloud
    routing for personal sources, nor pick low-tier sources to win it
    under a broad ceiling.

    Args:
        vault_path: Vault root; source fragments are read from
            ``01-Fragments`` by the shared survey.
        idea: The mined seed about to be drafted. Its ``source_fragments``
            *and* the provenance behind any ``threads`` / ``eddies`` it
            names are surveyed — see :func:`_compiled_source_ids`.
        ceiling: The caller's declared ceiling.

    Returns:
        The :class:`~creek.models.PrivacyTier` to key the LLM factory
        with. It is a routing signal only and **must never** be echoed
        back to the caller in any form.
    """
    compiled = _compiled_source_ids(vault_path, idea)
    if compiled.opaque:
        return routing_tier(ceiling, PrivacyTier.INTIMATE)
    if not idea.source_fragments and not compiled.fragment_ids:
        return routing_tier(ceiling, None)
    tiers = source_tiers(vault_path, [*idea.source_fragments, *compiled.fragment_ids])
    return routing_tier(ceiling, max_source_tier(tiers))


def _compiled_source_ids(vault_path: Path, idea: IdeaSeed) -> CompiledSources:
    """Survey the fragment ids behind this prompt's compiled sections (#1013).

    A thin vault-resolving wrapper around
    :func:`creek.generate.compile_routing.compiled_source_ids`, which owns the
    rule and its reasoning. The survey moved to the ``creek`` side in #1538 so
    the ``creek draft`` CLI — which cannot import ``creek_mcp`` — reduces over
    the same one; a second copy here is exactly how the CLI came to be blind to
    this channel in the first place.

    The short-circuit is the only behaviour this wrapper adds: a seed naming no
    thread and no eddy skips the compiled-layer scan entirely rather than
    walking three vault directories to learn nothing.

    Args:
        vault_path: Vault root; compiled pages are read from ``02-Threads``,
            ``03-Eddies`` and ``06-Frequencies``.
        idea: The seed about to be drafted.

    Returns:
        The :class:`~creek.generate.compile_routing.CompiledSources` survey.
        Its ``opaque`` flag means "sources unenumerable", and the caller fails
        closed on it rather than reducing over the ids it did collect.
    """
    if not idea.threads and not idea.eddies:
        return NO_COMPILED_SOURCES
    return rendered_compiled_sources(
        load_compiled_pages(vault_path),
        vault_path,
        thread_ids=idea.threads,
        eddy_ids=idea.eddies,
    )


def draft_tool(
    *,
    vault_path: Path,
    llm_factory: DraftLLMFactory,
    skills_root: Path | None = None,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    phase: str = "unclassified",
    index: int = 0,
    consumer: str = "unknown",
    on_stage: StageCallback = ignore_stage,
    provenance: InferenceProvenance | None = None,
) -> dict[str, Any]:
    """Mine ideas, draft the *index*-th, and persist with full provenance.

    The full draft body never enters the response so tier violations
    cannot leak via MCP — callers follow up with ``creek.state.read``
    or open the saved file directly to inspect the body.

    Args:
        llm_factory: Tier-keyed builder for the draft LLM client;
            ``llm_factory(tier)`` returns it. Invoked lazily, and only
            once the seed to be drafted is known, so neither the "no idea
            seeds" nor the out-of-range-index path spends a provider
            handshake (or a cloud credential) on a call that never
            drafts. The tier is the more sensitive of
            *privacy_tier_ceiling* and the seed's source fragments' own
            classifications, so the production factory's router forces an
            intimate draft onto the local model (#958).
        privacy_tier_ceiling: The caller's ceiling. It bounds which
            fragments the generator may render (via
            :func:`creek_mcp.tier_ceiling.to_privacy_override`) *and*
            contributes to the routing tier, but it is a floor rather
            than the whole answer — see the module docstring.
        on_stage: Sink told each :data:`DRAFT_STAGES` boundary as the draft
            crosses it (#1966) — ``SEED`` here, the rest from the generator.
            Stage names only; defaults to a no-op.
        provenance: The call's route recorder (#1967), filled by the
            production factory when it resolves the provider. Its label is
            stamped into the draft's frontmatter and echoed as
            ``inference_source``; ``None`` (or nothing recorded) stamps
            nothing.

    Returns:
        ``{status, tool, tier_ceiling, ...}`` — ``ok`` with the saved
        ``draft_path`` (plus its ``source_count``, ``voice_guard_status`` and,
        when recorded, ``inference_source``), ``empty`` when mining surfaced
        no seeds, or a
        structured ``refused`` response for an out-of-range *index*, an
        unavailable provider (:data:`DRAFT_PROVIDER_UNAVAILABLE_REASON`), the
        router's :class:`~creek.classify.llm.router.IntimateRoutingError`
        when intimate sources have no local backend to fall back to, a
        writer's key its vendor refused
        (:data:`~creek.classify.llm.providers.REQUEST_KEY_REJECTED_REASON`),
        a failed provider call (:data:`DRAFT_PROVIDER_FAILED_REASON`), an
        embedding space mining cannot reach
        (:data:`~creek.link.embeddings.EMBEDDING_MODEL_UNAVAILABLE_REASON`,
        #2162), or a vault config that cannot load (``draft unavailable:
        <TypeName>``, #2096). No refusal reason names a fragment, its tier,
        the provider's own error text (#2073) or the config's path.

    A run above ``open`` that got as far as mining is recorded in
    ``audit/privacy.jsonl`` with the chosen seed's source ids, as ``creek
    draft`` records its own, whatever it answers and however it was run: a
    call that became a job runs this same function (#2616).
    """
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={"phase": phase, "index": index},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
    )
    override = to_privacy_override(privacy_tier_ceiling)
    skills_dir = skills_root if skills_root is not None else vault_path / "creek-skills"
    # The vault's own ``creek_config.yaml`` (not the bare process-wide
    # ``load_config()`` the other tool wrappers use) so an operator's
    # calibrated grounding thresholds and embedding space apply to MCP
    # drafts too. The missing-file warning is suppressed because this is a
    # per-call hot path, not a setup surface — ``creek init`` is where a
    # missing config is worth saying out loud, and
    # :mod:`creek.lint.checks.draft_grounding` resolves the same section the
    # same quiet way.
    #
    # Read here, before mining and before the factory is built, and in its
    # own narrow ``try`` (#2096): the production factory re-reads the same
    # file, so a config that cannot load is refused by type name before any
    # provider is resolved, and a fault raised while *building* a provider
    # is never relabelled as a config failure — it keeps the provider arm
    # below, or escapes.
    try:
        config = load_vault_config(vault_path)
    except CONFIG_LOAD_FAILURES as exc:
        return config_unavailable_refusal(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            prefix=_CONFIG_UNAVAILABLE_PREFIX,
            exc=exc,
        )
    current_phase = Phase(phase)
    with recorded_override(
        vault_path=vault_path,
        command=TOOL_NAME,
        operator=consumer,
        override=override,
    ) as used:
        return _mine_and_draft(
            vault_path,
            config=config,
            llm_factory=llm_factory,
            skills_dir=skills_dir,
            ceiling=privacy_tier_ceiling,
            phase=current_phase,
            index=index,
            on_stage=on_stage,
            provenance=provenance,
            used=used,
        )


def _mine_and_draft(
    vault_path: Path,
    *,
    config: CreekConfig,
    llm_factory: DraftLLMFactory,
    skills_dir: Path,
    ceiling: TierCeiling,
    phase: Phase,
    index: int,
    on_stage: StageCallback,
    provenance: InferenceProvenance | None,
    used: list[str],
) -> dict[str, Any]:
    """Mine the seeds, add the chosen one's ids to *used*, and draft it."""
    override = to_privacy_override(ceiling)
    try:
        seeds = IdeaMiner(
            similarity=mining_similarity(config), privacy_override=override
        ).mine_all(vault_path, current_phase=phase)
    except EmbeddingModelUnavailableError as exc:
        # Mining compares texts by embedding similarity (#2162); with no
        # model there is no seed to draft, and nothing is guessed.
        logger.exception("draft mining refused as unavailable: %s", type(exc).__name__)
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason=EMBEDDING_MODEL_UNAVAILABLE_REASON,
        )
    if not seeds:
        return {
            "status": "empty",
            "tool": TOOL_NAME,
            "tier_ceiling": ceiling.value,
            "reason": "no idea seeds surfaced",
        }
    if index < 0 or index >= len(seeds):
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=ceiling,
            reason=f"index {index} out of range (0..{len(seeds) - 1})",
        )
    idea = seeds[index]
    used.extend(idea.source_fragments)
    on_stage(CompositionStage.SEED)
    # Deriving the tier and building the client sit here — below both
    # non-drafting exits, above anything that touches a model — so a call that
    # produces no prompt never reaches a provider.
    tier = _source_routing_tier(vault_path, idea, ceiling)
    try:
        llm = llm_factory(tier)
    except PROVIDER_CALL_FAILURES as exc:
        # ``IntimateRoutingError`` is a ``RuntimeError`` subclass, so this is
        # what turns "intimate content and no local backend configured" into a
        # structured refusal rather than an exception across the MCP boundary
        # (#958). A plainly unavailable provider takes the same path, with a
        # fixed reason (#2073). Kept as its own narrow ``try`` so ``generator``
        # below cannot be possibly-unbound.
        return _provider_refusal(
            exc, ceiling, default=DRAFT_PROVIDER_UNAVAILABLE_REASON
        )
    generator = DraftGenerator(
        llm=llm,
        skills_root=skills_dir,
        privacy_override=override,
        # FEAT-032 grounding guard — supplied as a pair, because
        # ``DraftGenerator`` skips the guard when either is missing (#1040).
        embedding_fn=default_embedding_fn(config.embeddings),
        grounding_thresholds=GroundingThresholds.from_config(config.draft),
        # The owner's fingerprint and AI-style config, as ``creek draft``
        # passes them: without them the voice-fidelity guard and the
        # end-state voice rating never ran on an MCP draft, which was stamped
        # ``skipped:disabled`` whatever the vault's config said. The guard
        # measures and reports; it never rewrites the draft (#2162).
        fingerprint=load_fingerprint(vault_path, config.ai_style),
        ai_style_config=config.ai_style,
        on_stage=on_stage,
    )
    try:
        draft = generator.generate_draft(idea, vault_path=vault_path)
    except PROVIDER_CALL_FAILURES as exc:
        return _provider_refusal(exc, ceiling, default=DRAFT_PROVIDER_FAILED_REASON)
    source = None if provenance is None else provenance.source
    # Stamped with the tier the draft was written under -- the more sensitive
    # of the ceiling and the sources' own tiers -- so creek.drafts.read hands
    # it back only to a caller whose ceiling admits that tier.
    saved = generator.save_draft(
        draft, vault_path, inference_source=source, privacy_tier=tier
    )
    response: dict[str, Any] = {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": ceiling.value,
        "draft_path": str(saved.relative_to(vault_path)),
        "title": draft.title,
        "idea_strategy": draft.idea_strategy,
        "source_fragments": list(draft.source_fragments),
        "source_count": len(draft.source_fragments),
        "voice_guard_status": _voice_guard_status(saved),
        "voice_rating": _voice_rating(saved),
    }
    if source is not None:
        response[INFERENCE_SOURCE_FRONTMATTER_KEY] = source
    return response


def _provider_reason(exc: Exception, *, default: str) -> str:
    """Return the refusal reason for a draft provider failure.

    Args:
        exc: What the factory or the generate call raised.
        default: The fixed reason for the branch that caught it.

    Returns:
        The router's own message for
        :class:`~creek.classify.llm.router.IntimateRoutingError` — the residual
        the module docstring documents, deliberately not widened —
        :data:`~creek.classify.llm.providers.REQUEST_KEY_REJECTED_REASON` for a
        writer's key its vendor refused, and *default* for anything else.
    """
    if isinstance(exc, IntimateRoutingError):
        return str(exc)
    if isinstance(exc, RequestKeyRejectedError):
        return REQUEST_KEY_REJECTED_REASON
    return default


def _provider_refusal(
    exc: Exception, ceiling: TierCeiling, *, default: str
) -> dict[str, Any]:
    """Log a provider failure for the operator and return its fixed refusal.

    The record's message carries the exception's type name only; its text — a
    vendor 4xx message, an Ollama URL — rides the traceback, which is passed
    explicitly rather than read from the handler's context (#2073).

    Args:
        exc: What the factory or the generate call raised.
        ceiling: The caller's declared tier ceiling, echoed by the refusal.
        default: The fixed reason for the branch that caught it.

    Returns:
        The structured ``refused`` response.
    """
    logger.exception(
        "draft refused on a provider failure: %s", type(exc).__name__, exc_info=exc
    )
    return refusal_response(
        tool=TOOL_NAME,
        ceiling=ceiling,
        reason=_provider_reason(exc, default=default),
    )


def _voice_guard_status(saved: Path) -> str | None:
    """Return the ``voice_guard_status`` the generator stamped on *saved*.

    Read back from the file rather than threaded out of the generator, because
    the stamp is the generator's own record of what its guard did — a status
    word such as ``rewritten`` or ``skipped:disabled``, never prose. An
    unreadable file or a missing stamp is ``None``.

    Args:
        saved: The draft file the generator just wrote.

    Returns:
        The stamped status, or ``None``.
    """
    try:
        status = frontmatter.load(saved).get(VOICE_GUARD_STATUS_KEY)
    except FRONTMATTER_LOAD_ERRORS:
        return None
    return status if isinstance(status, str) else None


def _voice_rating(saved: Path) -> dict[str, Any] | None:
    """Return the end-state ``voice_rating`` the generator stamped on *saved*.

    Numbers and closed feature keys only. ``None`` when the vault's voice
    could not be judged, or the file is unreadable. Off-voice is reported
    here, never refused.

    Args:
        saved: The draft file the generator just wrote.

    Returns:
        The stamped rating mapping, or ``None``.
    """
    try:
        rating = frontmatter.load(saved).get(VOICE_RATING_KEY)
    except FRONTMATTER_LOAD_ERRORS:
        return None
    return rating if isinstance(rating, dict) else None


def draft_job_result(response: dict[str, Any]) -> dict[str, Any] | None:
    """Project a ``creek.draft`` response onto what a job record may keep.

    The success envelope minus its two content-bearing keys — see
    :data:`_JOB_RESULT_KEYS`. Any other status projects to ``None``, the job
    store's ``failed``: like ``/v1`` (#1605), a job never republishes a tool's
    refusal text.

    Args:
        response: The dict :func:`draft_tool` returned.

    Returns:
        The content-free result, or ``None``.
    """
    if response.get("status") != "ok":
        return None
    result = {key: response.get(key) for key in _JOB_RESULT_KEYS}
    if INFERENCE_SOURCE_FRONTMATTER_KEY in response:
        result[INFERENCE_SOURCE_FRONTMATTER_KEY] = response[
            INFERENCE_SOURCE_FRONTMATTER_KEY
        ]
    return result
