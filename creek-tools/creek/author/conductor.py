"""The Conductor that orchestrates the Creek Writing Desk (FEAT-041, #455).

The conductor drives the end-to-end flow: each specialist gathers structured
evidence, the bundles are synthesized, the voice agent renders a draft, and the
reflection node judges it — looping on ``REVISE`` up to ``max_rounds``. A draft
still in ``REVISE`` once the round budget is exhausted is escalated to a human
(``ESCALATE``) rather than shipped (#473), then returned as a shaped
:class:`~creek.author.models.AuthoredDraft`. The specialists (graph, retrieval,
ontology) and the reflection node do real, deterministic work; the voice agent
renders live through the router-resolved provider when one is available
(tier-routed so Intimate content stays local, #658/#661), falling back to a
deterministic rendering otherwise.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol, TypedDict, cast

from creek.author.agents import Specialist, default_specialists, fragment_tier_map
from creek.author.contracts import CHAT_MAX_CHARS, load_medium_contract
from creek.author.models import (
    AuthoredDraft,
    EvidenceBundle,
    EvidenceClaim,
    Medium,
    ReflectionFinding,
    ReflectionResult,
    ReflectionVerdict,
    UnjudgedCheck,
)
from creek.author.reflection import ReflectionNode
from creek.author.voice import VOICE_MAX_TOKENS, VoiceAgent
from creek.compile.provenance import ProvenanceEntry
from creek.models import PrivacyTier
from creek.progress import (
    CompositionStage,
    StageCallback,
    ignore_stage,
    once_per_stage,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from creek.author.client import AuthorLLMClient
    from creek.classify.llm.base import LLMProvider
    from creek.classify.privacy_filter import PrivacyTierOverride
    from creek.config import AIStyleConfig
    from creek.generate.ai_style.model import VoiceFingerprint
    from creek.models import MediumContract

    #: A callable that builds the voice client for a run's content tier (#661).
    VoiceClientFactory = Callable[[PrivacyTier | None], "AuthorLLMClient | None"]

logger = logging.getLogger(__name__)


def _content_tier(
    evidence: EvidenceBundle,
    vault: Path,
    override: PrivacyTierOverride | None,
) -> PrivacyTier | None:
    """Return the most-sensitive tier among the evidence's fragments (#661).

    The voice call sends the evidence to the LLM, so its routing tier is the
    highest ``privacy_tier`` actually cited. ``INTIMATE`` outranks ``PERSONAL``
    outranks ``OPEN``.

    Evidence with **no claims** carries no corpus content at all — the prompt
    holds only the caller's own query — so it routes as ``OPEN``,
    exactly as a draft prompt naming no source does
    (:meth:`creek.generate.drafts.DraftGenerator._bind_routing_tier`).
    Claims none of whose cited tiers is known (untraceable or uncited
    sources, or only ``unclassified`` ones) return ``None``, which the router
    gates as ``Intimate`` (#1948): an unknown tier is not evidence of safety.

    The evidence is the only corpus content the voice request carries: cached
    voice skills enter it as source-free style only (#1986, see
    :func:`creek.author.voice._source_free_skill_sections`), so they add no
    tier for this reduction to cover.

    Args:
        evidence: The gathered evidence.
        vault: Vault root (to look up fragment tiers).
        override: The admission ceiling used when gathering (same corpus view).

    Returns:
        The content tier; ``OPEN`` for evidence with no claims; ``None`` for
        claims whose cited tiers are all unknown.
    """
    if not evidence.claims:
        return PrivacyTier.OPEN
    tier_map = fragment_tier_map(vault, override)
    tiers = {
        tier_map[fid] for fid in evidence.all_source_fragments() if fid in tier_map
    }
    for tier in (PrivacyTier.INTIMATE, PrivacyTier.PERSONAL, PrivacyTier.OPEN):
        if tier in tiers:
            return tier
    return None


#: Mediums the conductor will run. ``research``/``chat``/``essay``/
#: ``research-piece``/``book-report``/``how-to`` are all wired — ``how-to``
#: completes the medium set.
SUPPORTED_MEDIUMS: frozenset[str] = frozenset(
    {"research", "chat", "essay", "research-piece", "book-report", "how-to"}
)

#: Fixed pipeline steps that follow the specialist roster, in order.
_DOWNSTREAM_STEPS: tuple[str, ...] = ("synthesize", "voice", "reflect")

#: Excerpt length kept on each provenance entry's ``claim_excerpt``.
_EXCERPT_LEN: int = 80


class VoiceRenderer(Protocol):
    """Anything that renders evidence into a draft body."""

    #: Token usage from the most recent render, or ``None`` when no LLM call
    #: was made (the deterministic path). The conductor reads this to surface a
    #: run's cost and cache-hit rate on the draft (#474).
    last_usage: dict[str, int] | None
    last_truncated: bool

    def render(
        self,
        query: str,
        evidence: EvidenceBundle,
        vault: Path | None = None,
        *,
        medium: Medium | None = None,
        contract: MediumContract | None = None,
        client: AuthorLLMClient | None = None,
    ) -> str:
        """Return draft prose for *query* from *evidence* (in the owner's voice).

        *client* (#661) overrides the agent's own client for this render — the
        conductor passes the tier-routed voice client; ``None`` falls back.
        """
        ...


class Reflector(Protocol):
    """Anything that judges a draft body against its evidence."""

    def review(
        self,
        body: str,
        evidence: EvidenceBundle,
        rubric: dict[str, float] | None = None,
        *,
        contract: MediumContract | None = None,
        vault: Path | None = None,
        fingerprint: VoiceFingerprint | None = None,
        ai_style_config: AIStyleConfig | None = None,
    ) -> ReflectionResult:
        """Return a structured result for *body* given *evidence* and *rubric*."""
        ...


def require_supported_medium(medium: str) -> Medium:
    """Validate *medium* and return it as a :data:`Medium` literal.

    Args:
        medium: The requested medium.

    Returns:
        The validated medium literal.

    Raises:
        ValueError: When *medium* is not wired in the Writing Desk.
    """
    if medium not in SUPPORTED_MEDIUMS:
        wired = ", ".join(repr(m) for m in sorted(SUPPORTED_MEDIUMS))
        msg = (
            f"Unsupported medium {medium!r}; only {wired} "
            "are wired in the Writing Desk (FEAT-041)."
        )
        raise ValueError(msg)
    # Echo back the validated medium rather than a hard-coded literal so that
    # adding a medium to SUPPORTED_MEDIUMS cannot silently mislabel a draft.
    return cast("Medium", medium)


def _claims_to_provenance(claims: Sequence[EvidenceClaim]) -> list[ProvenanceEntry]:
    """Render evidence *claims* into provenance entries.

    Args:
        claims: The claims to trace.

    Returns:
        One :class:`ProvenanceEntry` per claim, numbered ``claim-001`` up.
    """
    stamped = datetime.now(tz=UTC)
    return [
        ProvenanceEntry(
            claim_id=f"claim-{index:03d}",
            claim_excerpt=claim.claim[:_EXCERPT_LEN],
            fragment_ids=claim.source_fragments.copy(),
            compiled_at=stamped,
            compile_method="manual",
        )
        for index, claim in enumerate(claims, start=1)
    ]


class Conductor:
    """Orchestrates specialists, the voice agent, and the reflection node.

    Attributes:
        specialists: The ordered specialist roster.
        voice: The agent that renders evidence into a draft.
        reflection: The node that judges each drafted body.
        max_rounds: Upper bound on voice/reflect rounds.
        llm_client: Optional voice client; when set,
            :func:`build_default_conductor` threads it into the voice agent so
            the desk renders live voicing (#658). ``None`` keeps the
            deterministic rendering. The specialists and reflection node are
            deterministic and do not use it.
        contract: The medium contract driving this run; its reflection rubric
            is exposed to the reflection node (FEAT-041 #459).
    """

    def __init__(
        self,
        specialists: Sequence[Specialist],
        voice: VoiceRenderer,
        reflection: Reflector,
        *,
        max_rounds: int,
        llm_client: AuthorLLMClient | None = None,
        voice_client_factory: VoiceClientFactory | None = None,
        contract: MediumContract | None = None,
    ) -> None:
        """Store collaborators, the round bound, and the medium contract.

        Args:
            voice_client_factory: When set (#661), the conductor builds the
                voice client *after* gathering evidence, passing the run's
                content tier so the ``Intimate``-never-cloud chokepoint fires on
                the actual content. Takes precedence over a static *llm_client*.

        Raises:
            ValueError: When *max_rounds* is below 1 — the voice/reflect loop
                must run at least once, otherwise ``run`` could not produce a
                judged draft (``AuthorConfig.max_author_rounds`` is bound
                ``[1, 10]``; this guards a direct construction with ``0``).
        """
        if max_rounds < 1:
            msg = f"max_rounds must be >= 1, got {max_rounds}"
            raise ValueError(msg)
        self.specialists = list(specialists)
        self.voice = voice
        self.reflection = reflection
        self.max_rounds = max_rounds
        self.llm_client = llm_client
        self.voice_client_factory = voice_client_factory
        self.contract = contract

    def plan(self) -> list[str]:
        """Return the ordered pipeline step names for display/dry-run."""
        return [s.name for s in self.specialists] + list(_DOWNSTREAM_STEPS)

    def gather_evidence(
        self,
        query: str,
        vault: Path,
        *,
        override: PrivacyTierOverride | None = None,
    ) -> EvidenceBundle:
        """Run the specialist roster then the synthesize step.

        Args:
            query: The user query.
            vault: The vault the specialists read from.
            override: The privacy admission ceiling (#660) threaded to every
                specialist so above-ceiling fragments never enter the evidence.
                ``None`` defaults to ``OPEN``.

        Returns:
            The synthesized :class:`EvidenceBundle`.
        """
        bundles = [
            specialist.gather(query, vault, override=override)
            for specialist in self.specialists
        ]
        return self.synthesize(bundles)

    def synthesize(self, bundles: Sequence[EvidenceBundle]) -> EvidenceBundle:
        """Merge per-specialist *bundles* into one GROUNDED bundle.

        Every retained claim must trace to at least one source fragment: a
        claim with empty ``source_fragments`` is dropped (and logged), never
        fabricated. The retained claims keep their stable specialist/insertion
        order; when ``self.contract`` is present that order is the documented
        assembly order honouring the contract's ``structure`` (the load-bearing
        invariant is grounding, not per-section placement). The first non-None
        ontology any specialist produced is carried through.

        Args:
            bundles: One evidence bundle per specialist.

        Returns:
            A single :class:`EvidenceBundle` of grounded claims plus the first
            ontological analysis any specialist produced.
        """
        claims: list[EvidenceClaim] = []
        ontology = None
        for bundle in bundles:
            claims.extend(self._grounded_claims(bundle))
            if ontology is None and bundle.ontology is not None:
                ontology = bundle.ontology
        return EvidenceBundle(claims=claims, ontology=ontology)

    @staticmethod
    def _grounded_claims(bundle: EvidenceBundle) -> list[EvidenceClaim]:
        """Return *bundle*'s claims that trace to a fragment, logging drops.

        A claim with no ``source_fragments`` cannot be grounded, so it is
        dropped here rather than passed to the voice agent where it could be
        presented as fact without provenance.
        """
        kept: list[EvidenceClaim] = []
        for claim in bundle.claims:
            if claim.source_fragments:
                kept.append(claim)
            else:
                logger.warning(
                    "Dropping ungrounded claim (no source fragments): %r",
                    claim.claim,
                )
        return kept

    @staticmethod
    def _load_voice_inputs(
        vault: Path,
    ) -> tuple[AIStyleConfig | None, VoiceFingerprint | None]:
        """Load the owner's AI-style config and persisted voice fingerprint.

        Threads the voice-fidelity inputs the reflection node needs (#506).
        Loads the vault's :class:`~creek.config.CreekConfig`, takes its
        ``ai_style`` block, and loads the persisted fingerprint from
        ``config.ai_style.fingerprint_path``. An EMPTY fingerprint (one that was
        never built — ``fragment_count == 0``) is returned as ``None`` so the
        voice check stays dormant on a vault with no built fingerprint, leaving
        behaviour identical to before the check was wired. Loading is
        best-effort: any error (a thin/offline/malformed vault) degrades to
        ``(None, None)`` so the desk never crashes.

        Args:
            vault: The vault to load voice inputs from.

        Returns:
            ``(ai_style_config, fingerprint)``. The fingerprint is ``None`` when
            absent/empty; both are ``None`` when config loading failed.
        """
        from pydantic import ValidationError

        from creek.config import load_vault_config
        from creek.generate.ai_style import load_fingerprint

        try:
            config = load_vault_config(vault)
        except (OSError, ValueError, ValidationError):
            # A malformed config must not crash the desk: voice-fidelity simply
            # stays dormant. ``ValidationError`` is not a ``ValueError`` subclass
            # in Pydantic v2, so it is named explicitly (#506 review).
            return (None, None)
        ai_style = config.ai_style
        fingerprint = load_fingerprint(vault, ai_style)
        if fingerprint.fragment_count == 0:
            return (ai_style, None)
        return (ai_style, fingerprint)

    def run(
        self,
        *,
        medium: str,
        query: str,
        vault: Path,
        override: PrivacyTierOverride | None = None,
        on_stage: StageCallback = ignore_stage,
    ) -> AuthoredDraft:
        """Run the full author pipeline and return a shaped draft.

        Args:
            medium: The requested medium (only ``research`` is wired).
            query: The user query.
            vault: The vault to author from.
            override: The privacy admission ceiling (#660); above-ceiling
                fragments are excluded from the evidence. ``None`` => ``OPEN``.
            on_stage: Sink told each stage boundary the desk crosses (#1966):
                ``SOURCES`` once the evidence is gathered, then ``COMPOSED``
                and ``VOICE_GUARDED`` after the voice and reflection nodes.
                Wrapped in :func:`creek.progress.once_per_stage`, so a revision
                round reports nothing new and the sequence stays monotonic.

        Returns:
            The :class:`AuthoredDraft` with mock provenance and a verdict. A
            draft that never cleared ``REVISE`` within ``max_rounds`` carries
            an ``ESCALATE`` verdict rather than the sub-threshold ``REVISE``.

        Raises:
            ValueError: When *medium* is unsupported.
        """
        validated = require_supported_medium(medium)
        report = once_per_stage(on_stage)
        evidence = self.gather_evidence(query, vault, override=override)
        report(CompositionStage.SOURCES)
        # #661: route the voice call by the evidence's content tier so Intimate
        # content is redirected to a local provider by the chokepoint. The
        # factory (built per content tier) takes precedence over a static client.
        if self.voice_client_factory is not None:
            voice_client = self.voice_client_factory(
                _content_tier(evidence, vault, override),
            )
        else:
            voice_client = self.llm_client
        rubric = self.contract.reflection_rubric if self.contract else None
        # Voice-fidelity is wired from the owner's persisted fingerprint (#506):
        # loaded once before the loop. When no fingerprint has been built the
        # fingerprint is ``None``, so the reflection node's voice check stays
        # dormant — behaviour identical to a vault with no fingerprint.
        ai_style_config, fingerprint = self._load_voice_inputs(vault)

        body = ""
        verdict: ReflectionVerdict = "ESCALATE"
        findings: list[ReflectionFinding] = []
        unjudged: list[UnjudgedCheck] = []
        rounds = 0
        for attempt in range(1, self.max_rounds + 1):
            rounds = attempt
            body = self.voice.render(
                query,
                evidence,
                vault,
                medium=validated,
                contract=self.contract,
                client=voice_client,
            )
            report(CompositionStage.COMPOSED)
            result = self.reflection.review(
                body,
                evidence,
                rubric,
                contract=self.contract,
                vault=vault,
                fingerprint=fingerprint,
                ai_style_config=ai_style_config,
            )
            report(CompositionStage.VOICE_GUARDED)
            verdict = result.decision
            findings = result.findings
            unjudged = result.unjudged
            if verdict != "REVISE":
                break

        if self.voice.last_truncated:
            logger.warning(
                "Writing Desk draft stopped at the voice output ceiling "
                "(%d tokens); the body ends mid-thought.",
                VOICE_MAX_TOKENS,
            )

        # Never ship a sub-threshold draft: a still-REVISE verdict after the
        # round budget is exhausted escalates to a human (#473). Carry the
        # findings on the draft (and log them) so the escalation is actionable.
        if verdict == "REVISE":
            logger.warning(
                "Escalating draft after %d round(s); unresolved dimensions: %s",
                rounds,
                sorted({finding.dimension for finding in findings}),
            )
            verdict = "ESCALATE"

        return AuthoredDraft(
            medium=validated,
            query=query,
            body=body,
            provenance=_claims_to_provenance(evidence.claims),
            verdict=verdict,
            rounds=rounds,
            findings=findings,
            usage=self.voice.last_usage,
            truncated=self.voice.last_truncated,
            unjudged=unjudged,
        )


def build_default_conductor(
    *,
    max_rounds: int,
    llm_client: AuthorLLMClient | None = None,
    voice_client_factory: VoiceClientFactory | None = None,
    contract: MediumContract | None = None,
    paradox_admit: Callable[[LLMProvider], bool] | None = None,
) -> Conductor:
    """Build a conductor wired with the default desk collaborators.

    Args:
        max_rounds: Upper bound on voice/reflect rounds.
        llm_client: Optional network seam passed through to the conductor.
        voice_client_factory: Optional tier-aware voice-client factory (#661);
            takes precedence over a static *llm_client*.
        contract: Optional medium contract passed through to the conductor.
        paradox_admit: The provider admission test the ontology agent's
            paradox judgment (#2235) and the reflection node's
            paradox-preservation judgment (#2250) apply (a pinned surface's
            model pin), or ``None``.

    Returns:
        A ready-to-run :class:`Conductor`.
    """
    return Conductor(
        # #658: thread the client into the voice agent — the only collaborator
        # that calls the LLM — so an injected client produces live voicing
        # instead of the deterministic rendering. ``None`` keeps it.
        specialists=default_specialists(paradox_admit=paradox_admit),
        voice=VoiceAgent(llm_client=llm_client),
        reflection=ReflectionNode(admit=paradox_admit),
        max_rounds=max_rounds,
        llm_client=llm_client,
        voice_client_factory=voice_client_factory,
        contract=contract,
    )


def _resolve_max_rounds(vault: Path, max_rounds: int | None) -> int:
    """Resolve the voice/reflect round bound for a desk run (#1465).

    An explicit argument wins and short-circuits the read entirely; with
    none, the bound comes from *vault*'s ``author.max_author_rounds``
    (``AuthorConfig``'s built-in 3 when no config is reachable).
    ``CREEK_CONFIG``/vault precedence is whatever
    :func:`creek.config.load_vault_config` says — the one shared resolver every
    vault-scoped consumer went through in #1409.

    A malformed or unreachable config is deliberately left to raise. The
    specialists load the same config unguarded ten lines later
    (``creek/author/agents.py:96``), so a ``try/except`` here could not
    change the caller's outcome — it would be unreachable code that the
    gated vulture check flags — while turning a typo'd config into a silent
    fallback to 3, which is the exact defect this function exists to fix.

    Args:
        vault: The vault whose config supplies the default.
        max_rounds: An explicit bound, or ``None``.

    Returns:
        The effective round bound.
    """
    if max_rounds is not None:
        return max_rounds
    from creek.config import load_vault_config

    return load_vault_config(vault).author.max_author_rounds


def run_author(
    *,
    medium: str,
    query: str,
    vault: Path,
    max_rounds: int | None = None,
    llm_client: AuthorLLMClient | None = None,
    voice_client_factory: VoiceClientFactory | None = None,
    override: PrivacyTierOverride | None = None,
    on_stage: StageCallback = ignore_stage,
    paradox_admit: Callable[[LLMProvider], bool] | None = None,
) -> AuthoredDraft:
    """Author *query* for *medium* against *vault* with the default desk.

    Args:
        medium: The requested medium (only ``research`` is wired).
        query: The user query.
        vault: The vault to author from.
        max_rounds: Optional override for the round bound. Precedence
            (#1465): this explicit argument, else ``CREEK_CONFIG`` /
            ``<vault>/00-Creek-Meta/creek_config.yaml``'s
            ``author.max_author_rounds``, else the built-in 3. This
            sentence was false before #1465 — the value came from a bare
            ``AuthorConfig()``, so the vault's config was never read.
        llm_client: Optional voice client (#658). When supplied, the desk
            renders live voicing; ``None`` keeps the deterministic rendering.
        override: The privacy admission ceiling (#660) threaded to the
            specialists; above-ceiling fragments are excluded. ``None`` =>
            ``OPEN``.
        on_stage: Sink told each stage boundary the desk crosses (#1966); see
            :meth:`Conductor.run`. Defaults to a no-op.
        paradox_admit: The provider admission test the ontology agent's
            paradox judgment applies, or ``None`` (#2235).

    Returns:
        The shaped :class:`AuthoredDraft`.
    """
    require_supported_medium(medium)
    contract = load_medium_contract(medium, vault)
    rounds = _resolve_max_rounds(vault, max_rounds)
    draft = build_default_conductor(
        max_rounds=rounds,
        llm_client=llm_client,
        voice_client_factory=voice_client_factory,
        contract=contract,
        paradox_admit=paradox_admit,
    ).run(
        medium=medium,
        query=query,
        vault=vault,
        override=override,
        on_stage=on_stage,
    )
    return _enforce_chat_ceiling(draft)


class AuthorPlan(TypedDict):
    """The dry-run preview returned by :func:`plan_author` (FEAT-041 #460).

    Attributes:
        plan: Ordered pipeline step names.
        evidence: Counts of synthesized ``claims`` and ``source_fragments``.
    """

    plan: list[str]
    evidence: dict[str, int]


def plan_author(
    *,
    medium: str,
    query: str,
    vault: Path,
    override: PrivacyTierOverride | None = None,
    paradox_admit: Callable[[LLMProvider], bool] | None = None,
) -> AuthorPlan:
    """Return the pipeline plan + evidence summary without authoring (dry run).

    A lightweight preview for ``creek author --dry-run`` and the MCP verb's
    ``dry_run``: it runs the specialists and synthesize step but skips the
    voice/reflect loop, so no draft is produced.

    Args:
        medium: The requested medium.
        query: The user query.
        vault: The vault to gather evidence from.
        override: The privacy admission ceiling (#660); above-ceiling fragments
            are excluded from the previewed evidence. ``None`` => ``OPEN``.
        paradox_admit: The provider admission test the ontology agent's
            paradox judgment applies, or ``None`` (#2235).

    Returns:
        An :class:`AuthorPlan` with the step plan and evidence counts.

    Raises:
        ValueError: When *medium* is unsupported.
    """
    require_supported_medium(medium)
    contract = load_medium_contract(medium, vault)
    conductor = build_default_conductor(
        max_rounds=1, contract=contract, paradox_admit=paradox_admit
    )
    evidence = conductor.gather_evidence(query, vault, override=override)
    return {
        "plan": conductor.plan(),
        "evidence": {
            "claims": len(evidence.claims),
            "source_fragments": len(evidence.all_source_fragments()),
        },
    }


def _enforce_chat_ceiling(draft: AuthoredDraft) -> AuthoredDraft:
    """Truncate an over-length ``chat`` reply to :data:`CHAT_MAX_CHARS`.

    The chat medium's post-generation gate (FEAT-041 §5): a reply that reaches
    the caller must stay under the character ceiling. Other mediums pass
    through unchanged.

    Args:
        draft: The freshly authored draft.

    Returns:
        *draft* unchanged, or a copy with its body truncated to the ceiling.
    """
    if draft.medium != "chat" or len(draft.body) <= CHAT_MAX_CHARS:
        return draft
    truncated = draft.body[: CHAT_MAX_CHARS - 1].rstrip() + "…"
    return draft.model_copy(update={"body": truncated})
