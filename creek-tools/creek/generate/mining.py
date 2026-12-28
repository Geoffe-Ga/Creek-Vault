"""Blog idea mining — surface essay-worthy seeds from vault content.

Section 11.5 of the Creek Ontology defines four mining strategies that
convert raw vault activity into publishable-essay candidates:

1. *Liminal fragment x Eddy* — unnamed or compost fragments whose text
   echoes an established eddy (the fragment has resisted a thread but
   orbits a known cluster — an essay may want to name what is stirring).
2. *Thread terminus* — an active thread accumulates many fragments but
   never becomes a published essay (the thread is straining toward an
   argument that hasn't crystallised).
3. *Resonance chain* — three or more fragments linked by high-similarity
   synchronicities across distinct sources (a cross-source echo long
   enough to carry an essay).
4. *Wavelength-phase window* — the current phase of the Archetypal
   Wavelength surfaces fragments whose praxis potential aligns with that
   phase's voice (a seasonal essay prompt).

Whether two texts say the same thing (strategies 1 and 2) is judged in the
vault's embedding space, at its calibrated cosine threshold
(:mod:`creek.generate.mining_similarity`, #2162). The Jaccard token overlap
that stood in for it is deleted (epic #2155); with no embedder a strategy
that has something to compare refuses, and a text the route may not see
leaves its candidate unscored rather than guessed. Every other step is
deterministic.
"""

from __future__ import annotations

import itertools
import logging
import math
import operator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final, TypeVar

import frontmatter
from pydantic import ValidationError

from creek._containment import contained_markdown, escaping_child
from creek.classify.privacy_filter import (
    PrivacyTierOverride,
    filter_fragments_by_tier,
    raw_privacy_tier,
    tier_of,
    within_ceiling,
)
from creek.generate.compile_routing import (
    COMPILE_GAPS_RELPATH,
    CompiledPageIndex,
    empty_index,
    load_compiled_pages,
    record_compile_gap,
)
from creek.generate.indexes import CANONICAL_FREQUENCY_NAMES, frequency_colour_name
from creek.generate.mining_similarity import (
    UNSCORED_REASON,
    MiningSimilarity,
    Vector,
    compiled_tiers,
    cosine,
    require,
)
from creek.generate.state_tiers import wikilink_targets
from creek.generate.synchronicity import recorded_pair
from creek.generate.wavelength import (
    DEFAULT_CURRENT_PHASE_WINDOW_DAYS,
    WavelengthTracker,
)
from creek.models import (
    Dosage,
    Eddy,
    Fragment,
    Frequency,
    Mode,
    Phase,
    PraxisPotential,
    PrivacyTier,
    Thread,
    ThreadStatus,
    VoiceRegister,
)
from creek.vault.links import read_header_meta
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, iter_vault_fragments

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


logger = logging.getLogger(__name__)

_FRAGMENTS_SUBDIR: str = "01-Fragments"
_THREADS_SUBDIR: str = "02-Threads"
_EDDIES_SUBDIR: str = "03-Eddies"
_ESSAYS_SUBDIR: str = "09-Reference/Published-Essays"
_LIMINAL_SUBDIR: str = "10-Liminal"
_SYNCHRONICITIES_SUBDIR: str = "10-Liminal/Synchronicities"

DEFAULT_SIMILARITY_RESONANCE: float = 0.6
"""Minimum similarity for two fragments to share a resonance chain edge."""

DEFAULT_MIN_THREAD_FRAGMENTS: int = 10
"""Threads with strictly more fragments than this become terminus candidates."""

_GOLDEN_SECTION: Final[float] = 0.618
"""The step :func:`_spread_out` takes, as a share of the whole."""

DEFAULT_MIN_CHAIN_LENGTH: int = 3
"""Minimum number of fragments in a resonance chain for it to surface."""

COMPILE_GAPS_LOG_RELPATH: Path = COMPILE_GAPS_RELPATH
"""Re-export of the canonical compile-gaps log path.

CLI callers and tests pinning the diagnostic wording import this symbol
instead of repeating the literal vault-relative string, keeping the
mining surface honest about its single source of truth.
"""


_NO_ACTIVE_THREADS: str = "no active threads available"
_NO_LIMINAL_FRAGMENTS: str = "no liminal fragments in 10-Liminal/{Unnamed,Compost}"
_NO_PHASE_MATCHES: str = "no fragments matched the current phase"
_NO_EXPLICIT_PRAXIS: str = "phase matches found but none had praxis_potential=EXPLICIT"
_NO_SYNCHRONICITIES: str = (
    "no synchronicity records on disk under 10-Liminal/Synchronicities "
    "(run `creek report --type synchronicity` to look for some)"
)
_NO_QUALIFYING_CHAIN: str = (
    "synchronicities exist but largest component has {largest} fragments, "
    "below min_chain_length={threshold}"
)
_UNCLASSIFIED_PHASE: str = "wavelength window skipped (current phase is unclassified)"

DEFAULT_UNEXPLORED_LIMIT: int = 10
"""Default number of under-explored ontology tuples to surface (#356)."""


class MiningStrategy(StrEnum):
    """Which mining strategy produced an idea seed.

    The first four entries are the Section 11.5 strategies; the fifth,
    ``UNEXPLORED_ONTOLOGY`` (#356), surfaces ontology combinations the
    user has not yet inhabited as essay-seed candidates.
    """

    LIMINAL_CROSS_EDDY = "liminal_cross_eddy"
    THREAD_TERMINUS = "thread_terminus"
    RESONANCE_CHAIN = "resonance_chain"
    WAVELENGTH_WINDOW = "wavelength_window"
    UNEXPLORED_ONTOLOGY = "unexplored_ontology"


@dataclass(frozen=True)
class StrategyDiagnostic:
    """One strategy's per-run diagnostic counters (issue #340).

    Attributes:
        strategy: Which mining strategy this diagnostic describes.
        candidates_considered: How many distinct items the strategy
            examined before applying its filters (e.g. threads scanned,
            phase-matching fragments, components walked, liminal
            fragments considered).
        candidates_kept: How many of those items survived all filters
            and became seeds.
        top_score: Highest score observed across *candidates_considered*
            even when none were kept — lets the operator tell "almost
            kept" from "miles off".
        threshold: The dominant per-strategy threshold the score is
            compared against. Score and threshold share units so the
            CLI can present them side by side without conversion.
        fallback_reason: Human-readable reason a strategy had nothing
            to do (e.g. ``"no synchronicity records on disk"``), or
            ``None`` when the strategy ran normally.
    """

    strategy: MiningStrategy
    candidates_considered: int
    candidates_kept: int
    top_score: float
    threshold: float
    fallback_reason: str | None = None


@dataclass(frozen=True)
class MiningRunReport:
    """Snapshot of an :meth:`IdeaMiner.mine_all_with_report` invocation.

    Aggregates the seeds returned by :meth:`IdeaMiner.mine_all` with one
    :class:`StrategyDiagnostic` per strategy so the CLI can explain a
    zero-seed run without re-mining.

    ``top_score`` / ``top_threshold`` aggregates are intentionally
    omitted — the four strategies report scores in incompatible units
    (fragment counts vs. cosine similarity vs. a binary 1.0 gate) and
    ``max()`` across them is meaningless. Callers needing a summary
    must iterate ``diagnostics`` and surface each strategy's units
    side-by-side.
    """

    seeds: tuple[IdeaSeed, ...]
    diagnostics: tuple[StrategyDiagnostic, ...]


@dataclass(frozen=True)
class IdeaSeed:
    """An essay-worthy seed surfaced from the vault.

    Attributes:
        strategy: Which mining strategy generated the seed.
        title: Working title for the essay pitch.
        source_fragments: Fragment IDs that seeded the idea.
        threads: Thread IDs related to the seed.
        eddies: Eddy IDs related to the seed.
        frequency_affinity: APTITUDE frequencies the seed lives in.
        brief_description: One or two sentence pitch for the essay.
        score: Non-negative ranking score; higher is more promising.
    """

    strategy: MiningStrategy
    title: str
    source_fragments: tuple[str, ...]
    threads: tuple[str, ...]
    eddies: tuple[str, ...]
    frequency_affinity: tuple[Frequency, ...]
    brief_description: str
    score: float

    def __post_init__(self) -> None:
        """Validate ranking invariants."""
        if self.score < 0:
            msg = f"IdeaSeed.score must be non-negative, got {self.score!r}"
            raise ValueError(msg)


@dataclass(frozen=True)
class OntologyTuple:
    """A point in (phase x frequency x mode x register x dosage) space (#356).

    Represents one cell of the Cartesian product of the five classifying
    dimensions the user assigns to fragments. Used by the
    unexplored-ontology mining strategy to measure coverage and surface
    under-inhabited corners as essay seeds.

    Attributes:
        phase: Archetypal Wavelength phase (e.g. ``Phase.WITHDRAWAL``).
        frequency: APTITUDE frequency F1..F10.
        mode: Engagement mode (``Mode.INHABIT`` etc.).
        voice_register: Voice register; never ``None`` for a valid tuple.
        dosage: Medicine / toxic / ambiguous dosage classification.
    """

    phase: Phase
    frequency: Frequency
    mode: Mode
    voice_register: VoiceRegister
    dosage: Dosage

    def label(self) -> str:
        """Return ``"phase x colour x mode x register x dosage"`` for display.

        The frequency is named by its colour (``Beige``), never its ``F1``
        code: the label becomes the idea's title, the draft's title and its
        filename, all of which a person reads.
        """
        return (
            f"{self.phase.value} x {frequency_colour_name(self.frequency)} x "
            f"{self.mode.value} x {self.voice_register.value} x {self.dosage.value}"
        )


@dataclass(frozen=True)
class MiningSnapshot:
    """In-memory snapshot of the vault content the miner needs."""

    fragments: tuple[tuple[Fragment, str], ...] = ()
    liminal_fragments: tuple[tuple[Fragment, str, str], ...] = ()
    threads: tuple[Thread, ...] = ()
    eddies: tuple[Eddy, ...] = ()
    published_essays: tuple[tuple[str, PrivacyTier], ...] = ()
    synchronicities: tuple[tuple[str, str, float], ...] = field(default_factory=tuple)
    compiled_pages: CompiledPageIndex = field(default_factory=empty_index)


def _safe_post(md_file: Path) -> frontmatter.Post | None:
    """Load a frontmatter post, returning ``None`` on parse errors."""
    try:
        return frontmatter.load(str(md_file))
    except FRONTMATTER_LOAD_ERRORS:
        logger.debug("Skipping unreadable markdown: %s", md_file)
        return None


def _validate_fragment(post: frontmatter.Post, path: Path) -> Fragment | None:
    """Validate a fragment post and log invalid records."""
    metadata = post.metadata.copy()
    if metadata.get("type") != "fragment":
        return None
    try:
        return Fragment.model_validate(metadata)
    except ValidationError:
        logger.debug("Skipping invalid fragment frontmatter: %s", path)
        return None


def _load_fragments(
    root: Path,
    *,
    privacy_override: PrivacyTierOverride | None = None,
) -> list[tuple[Fragment, str]]:
    """Load every fragment under *root* as ``(fragment, body)`` tuples.

    ``privacy_override`` is forwarded to
    :func:`~creek.classify.privacy_filter.filter_fragments_by_tier`; the
    default policy excludes intimate fragments and replaces personal
    bodies with title-only summaries.

    Loaded through :func:`~creek.vault.reader.iter_vault_fragments`, the
    loader the tier survey walks (#1789). While this one walked on its own, a
    link planted under ``01-Fragments`` was skipped by the survey that decides
    where a prompt may go and read by the prompt itself.
    """
    pairs = [(fragment, body) for _, fragment, body, _ in iter_vault_fragments(root)]
    return list(filter_fragments_by_tier(pairs, override=privacy_override))


def _liminal_kind(md_file: Path, liminal_root: Path) -> str | None:
    """Return the immediate subfolder name (``Unnamed`` etc.), or ``None``.

    Returns ``None`` to signal "skip this file" — used for the
    ``synchronicities`` subfolder, whose records are reflection notes
    rather than fragments.
    """
    try:
        relative = md_file.relative_to(liminal_root)
    except ValueError:  # pragma: no cover - defensive
        return None
    kind = relative.parts[0] if relative.parts else ""
    if kind.lower() == "synchronicities":
        return None
    return kind


def _admitted_liminal_entry(
    md_file: Path,
    liminal_root: Path,
    ceiling: PrivacyTierOverride,
) -> tuple[Fragment, str, str] | None:
    """Return one admitted ``(fragment, body, kind)`` entry, or ``None`` to skip.

    The per-file half of :func:`_load_liminal_fragments` — see that function
    for why the tier is read off the raw frontmatter (#1079). ``None`` covers
    every reason a ``10-Liminal`` file contributes nothing: it is a
    Synchronicities reflection note, it does not parse, it is above the
    ceiling, or it is not a valid fragment.

    The ceiling is checked *before* validation deliberately. An above-ceiling
    note should not be parsed into a model at all, and ``_validate_fragment``
    logs the path of anything it rejects.

    Args:
        md_file: The candidate note.
        liminal_root: ``<vault>/10-Liminal``, used to derive *kind*.
        ceiling: The admission ceiling, already defaulted.

    Returns:
        The entry, with :func:`~creek.classify.privacy_filter.raw_privacy_tier`
        materialised onto the fragment, or ``None``.
    """
    kind = _liminal_kind(md_file, liminal_root)
    if kind is None:
        return None
    post = _safe_post(md_file)
    if post is None or not within_ceiling(post.metadata, ceiling):
        return None
    fragment = _validate_fragment(post, md_file)
    if fragment is None:
        return None
    declared = fragment.model_copy(
        update={"privacy_tier": raw_privacy_tier(post.metadata)},
    )
    return declared, post.content, kind


def _load_liminal_fragments(
    liminal_root: Path,
    *,
    privacy_override: PrivacyTierOverride | None = None,
) -> list[tuple[Fragment, str, str]]:
    """Return ``(fragment, body, kind)`` tuples for liminal fragments.

    *kind* is the immediate subfolder name under ``10-Liminal`` — typically
    ``"Unnamed"`` or ``"Compost"``. The Synchronicities subfolder is
    excluded because its records are reflection notes, not fragments.

    **The tier is read off the raw frontmatter, not off the validated model**
    (#1079). ``10-Liminal`` notes are the one corpus two tools admit
    independently: ``## Liminal Watch`` gates the same physical file through
    :func:`creek.generate.state._admitted_liminal_notes`, which reads
    :func:`~creek.classify.privacy_filter.within_ceiling` on the raw
    frontmatter, while this loader reached the same file through the model.
    A note with *no* ``privacy_tier`` key at all therefore came out
    ``intimate`` on one side (fail-closed, absent means unvouched-for) and
    ``unclassified`` on the other (the model's default, which ranks with
    ``personal`` per #876/#961) — so one ``10-Liminal/Unnamed`` note needed
    ``ceiling=intimate`` for its stem and only ``ceiling=open`` for its
    generated id, inside one rendered document. That is the "two tools that
    disagree about the same file" bug class
    :mod:`creek.classify.privacy_filter` names in its own module docstring.

    The divergence is closed by tightening this side up to the report's
    reader rather than by loosening the report's down to this one, so the
    change is a strict narrowing at every ceiling:

    * :func:`~creek.classify.privacy_filter.raw_privacy_tier` is materialised
      onto the loaded fragment, which is what makes every downstream reader —
      :func:`~creek.classify.privacy_filter.filter_fragments_by_tier` below,
      :func:`~creek.classify.privacy_filter.tier_of` in
      :meth:`creek.generate.state.StateReportGenerator._content_tier` — see
      one tier for one file instead of each re-deriving its own. It is a
      narrowing because a raw read never answers *below* the model's: a
      missing key escalates ``unclassified`` to ``intimate``, and an
      unrecognised value never reaches here at all (the model refuses to
      validate it, so :func:`_validate_fragment` has already dropped the
      note).
    * ``within_ceiling`` is applied as a hard rank cutoff *in addition to*
      the body-level filter below, because the two answer different
      questions: the filter *summarises* a personal body as
      ``[Personal-tier summary: <title>]`` rather than excluding the note, so
      at ``ceiling=open`` a personal liminal **title** entered the corpus
      while the report refused the same file outright.

    ``tests/test_liminal_tier_reader_agreement.py`` pins the two call sites
    against each other note by note, at every ceiling.

    Both readers also refuse a link that leaves ``10-Liminal`` (#1794). A
    fragment's ``id`` is unconstrained free text that reaches a draft prompt's
    ``## Ask`` block and ``State/latest.md`` verbatim, so a planted note could
    spell its own headings there.

    Args:
        liminal_root: ``<vault>/10-Liminal``.
        privacy_override: The admission ceiling. ``None`` means ``OPEN``,
            matching what it already meant to the body-level filter.

    Returns:
        The admitted ``(fragment, body, kind)`` tuples, each fragment
        carrying the tier its raw frontmatter declares.
    """
    ceiling = privacy_override or PrivacyTierOverride.OPEN
    collected = [
        entry
        for md_file in contained_markdown(liminal_root)
        if (entry := _admitted_liminal_entry(md_file, liminal_root, ceiling))
        is not None
    ]
    kind_by_id: dict[str, str] = {f.id: kind for f, _body, kind in collected}
    pairs = [(f, body) for f, body, _kind in collected]
    filtered = list(filter_fragments_by_tier(pairs, override=privacy_override))
    return [(f, body, kind_by_id[f.id]) for f, body in filtered]


_ModelT = TypeVar("_ModelT", Thread, Eddy)
_EnumT = TypeVar("_EnumT", bound=StrEnum)


def _load_typed(
    root: Path,
    *,
    type_tag: str,
    cls: type[_ModelT],
) -> list[_ModelT]:
    """Load validated model instances with the given ``type`` tag.

    A link that leaves *root* is refused (#1794): a thread or eddy carries no
    ``privacy_tier``, so nothing behind this walk could withhold its text.
    """
    collected: list[_ModelT] = []
    for md_file in contained_markdown(root):
        post = _safe_post(md_file)
        if post is None:
            continue
        metadata = dict(post.metadata)
        if metadata.get("type") != type_tag:
            continue
        try:
            model = cls.model_validate(metadata)
        except ValidationError:
            logger.debug("Skipping invalid %s frontmatter: %s", type_tag, md_file)
            continue
        collected.append(model)
    return collected


def _load_essays(root: Path) -> list[tuple[str, PrivacyTier]]:
    """Return each essay's title (falling back to filename) and raw tier.

    Deliberately the one loader here that does not skip a link leaving *root*
    (#1794). An essay title only ever *suppresses* a seed, by echoing a
    thread's (:meth:`IdeaMiner._unpublished`), so dropping the record would
    make the miner suggest more, not less. The title is never rendered. It is
    embedded, so an escaping essay is held at ``intimate`` whatever its own
    front matter claims: the comparison may still run, but the title goes
    nowhere an ``intimate`` note may not.
    """
    if not root.exists():
        return []
    resolved_root = root.resolve(strict=False)
    essays: list[tuple[str, PrivacyTier]] = []
    for md_file in sorted(root.rglob("*.md")):
        post = _safe_post(md_file)
        if post is None:
            continue
        title = post.metadata.get("title")
        tier = (
            PrivacyTier.INTIMATE
            if escaping_child(md_file, resolved_root)
            else raw_privacy_tier(post.metadata)
        )
        essays.append((str(title) if title else md_file.stem, tier))
    return essays


def _load_synchronicities(root: Path) -> list[tuple[str, str, float]]:
    """Return ``(fragment_a_id, fragment_b_id, similarity)`` tuples.

    A link that leaves *root* is refused (#1794), so a planted note cannot
    forge an edge between two real fragments.
    """
    pairs: list[tuple[str, str, float]] = []
    for md_file in contained_markdown(root):
        meta = read_header_meta(md_file)
        pair = recorded_pair(meta)
        similarity = meta.get("similarity")
        if pair is None or not isinstance(similarity, (int, float)):
            continue
        pairs.append((*pair, float(similarity)))
    return pairs


def _load_mining_snapshot(
    vault_path: Path,
    *,
    privacy_override: PrivacyTierOverride | None = None,
    bypass_compiled: bool = False,
) -> MiningSnapshot:
    """Scan *vault_path* for every record the miner needs.

    The privacy override flows through to fragment loaders so callers
    cannot accidentally bypass tier filtering by reading the snapshot
    directly. When ``bypass_compiled`` is ``True`` the compiled-page
    index is constructed in bypass mode — every lookup misses without
    reading the compiled-layer subdirectories.
    """
    fragments = _load_fragments(
        vault_path / _FRAGMENTS_SUBDIR,
        privacy_override=privacy_override,
    )
    liminal = _load_liminal_fragments(
        vault_path / _LIMINAL_SUBDIR,
        privacy_override=privacy_override,
    )
    threads = _load_typed(
        vault_path / _THREADS_SUBDIR,
        type_tag="thread",
        cls=Thread,
    )
    eddies = _load_typed(
        vault_path / _EDDIES_SUBDIR,
        type_tag="eddy",
        cls=Eddy,
    )
    essays = _load_essays(vault_path / _ESSAYS_SUBDIR)
    syncs = _load_synchronicities(vault_path / _SYNCHRONICITIES_SUBDIR)
    compiled = (
        empty_index(bypassed=True)
        if bypass_compiled
        else load_compiled_pages(
            vault_path,
        )
    )
    return MiningSnapshot(
        fragments=tuple(fragments),
        liminal_fragments=tuple(liminal),
        threads=tuple(threads),
        eddies=tuple(eddies),
        published_essays=tuple(essays),
        synchronicities=tuple(syncs),
        compiled_pages=compiled,
    )


class IdeaMiner:
    """Surface essay-worthy seeds from the vault's accumulated state."""

    def __init__(
        self,
        *,
        similarity: MiningSimilarity | None = None,
        min_thread_fragments: int = DEFAULT_MIN_THREAD_FRAGMENTS,
        min_chain_length: int = DEFAULT_MIN_CHAIN_LENGTH,
        similarity_resonance: float = DEFAULT_SIMILARITY_RESONANCE,
        privacy_override: PrivacyTierOverride | None = None,
        bypass_compiled: bool = False,
    ) -> None:
        """Initialise with optional threshold and similarity overrides.

        Args:
            similarity: The vault's embedding space and its calibrated
                threshold, or ``None``. ``None`` refuses any strategy that
                has texts to compare
                (:class:`~creek.generate.mining_similarity.MiningEmbeddingsUnavailableError`).
            min_thread_fragments: Threads with strictly more fragments
                than this become terminus candidates.
            min_chain_length: Minimum number of fragments in a resonance
                chain to surface as a seed.
            similarity_resonance: Minimum similarity for a resonance-chain
                edge.
            privacy_override: Optional ``--include-tier`` value. The
                default policy excludes intimate fragments and replaces
                personal bodies with title-only summaries.
            bypass_compiled: When ``True`` the miner skips the
                compiled-layer index entirely and reads fragments
                directly. Default ``False`` honours the FEAT-004
                compile-then-query discipline.
        """
        self._similarity = similarity
        self.min_thread_fragments = min_thread_fragments
        self.min_chain_length = min_chain_length
        self.similarity_resonance = similarity_resonance
        self.privacy_override = privacy_override
        self.bypass_compiled = bypass_compiled

    def _resolve_snapshot(
        self,
        vault_path: Path,
        snapshot: MiningSnapshot | None,
    ) -> MiningSnapshot:
        """Return *snapshot* if provided, otherwise load from *vault_path*."""
        if snapshot is not None:
            return snapshot
        return _load_mining_snapshot(
            vault_path,
            privacy_override=self.privacy_override,
            bypass_compiled=self.bypass_compiled,
        )

    # ---- Strategy: Thread terminus ----

    def mine_thread_terminus(
        self,
        vault_path: Path,
        *,
        snapshot: MiningSnapshot | None = None,
    ) -> list[IdeaSeed]:
        """Return seeds for active threads that have not become essays.

        A thread is a *terminus candidate* when:

        * Its status is :attr:`ThreadStatus.ACTIVE`.
        * Its ``fragment_count`` is strictly greater than
          :attr:`min_thread_fragments`.
        * No published essay title substantially overlaps with the
          thread title.

        When a compiled thread page exists, ``source_fragments`` is
        derived from its provenance rather than rescanned from raw
        fragments. Missing pages append a ``compile-needed`` entry to
        ``compile-gaps.jsonl``.
        """
        seeds, _diag = self._mine_thread_terminus_with_diagnostic(
            vault_path,
            snapshot=snapshot,
        )
        return seeds

    def _mine_thread_terminus_with_diagnostic(
        self,
        vault_path: Path,
        *,
        snapshot: MiningSnapshot | None = None,
    ) -> tuple[list[IdeaSeed], StrategyDiagnostic]:
        """Run :meth:`mine_thread_terminus` and emit a diagnostic record.

        ``threshold`` is reported in raw fragment-count units so the
        diagnostic reads naturally ("top thread has 15 fragments,
        threshold is 10") rather than as a normalised ratio.
        """
        snap = self._resolve_snapshot(vault_path, snapshot)
        active = [thread for thread in snap.threads if _is_active(thread)]
        candidates, unscored = self._unpublished(vault_path, snap, active)
        seeds = [
            self._seed_from_thread(
                thread,
                snap.fragments,
                snap.compiled_pages,
                vault_path,
            )
            for thread in candidates
            if thread.fragment_count > self.min_thread_fragments
        ]
        top_score = float(
            max((thread.fragment_count for thread in candidates), default=0),
        )
        diagnostic = StrategyDiagnostic(
            strategy=MiningStrategy.THREAD_TERMINUS,
            candidates_considered=len(candidates),
            candidates_kept=len(seeds),
            top_score=top_score,
            threshold=float(self.min_thread_fragments),
            fallback_reason=_unscored_reason(unscored)
            or (None if active else _NO_ACTIVE_THREADS),
        )
        _emit_diagnostic(diagnostic)
        return seeds, diagnostic

    def _unpublished(
        self,
        vault_path: Path,
        snap: MiningSnapshot,
        threads: list[Thread],
    ) -> tuple[list[Thread], int]:
        """Return the *threads* no published essay's title echoes.

        Echo is cosine similarity of the two titles' embeddings at the
        space's calibrated threshold. A thread whose title, or any essay
        whose title, the route may not see cannot be judged unpublished, so
        it is left out and counted.

        Args:
            vault_path: The vault root, to survey thread tiers.
            snap: The mining snapshot.
            threads: The active threads.

        Returns:
            The unpublished threads, and how many went unscored.

        Raises:
            MiningEmbeddingsUnavailableError: When there are threads and
                essays to compare and no embedder.
        """
        if not threads or not snap.published_essays:
            return threads, 0
        similarity = require(self._similarity)
        tiers = compiled_tiers(
            vault_path, snap.compiled_pages, thread_ids=[t.id for t in threads]
        )
        vectors = similarity.vectors(
            [(thread.title, tiers[thread.id]) for thread in threads]
            + list(snap.published_essays)
        )
        return _not_echoed(threads, vectors, similarity.threshold)

    def _seed_from_thread(
        self,
        thread: Thread,
        fragments: tuple[tuple[Fragment, str], ...],
        compiled: CompiledPageIndex,
        vault_path: Path,
    ) -> IdeaSeed:
        """Build an :class:`IdeaSeed` for a thread-terminus candidate.

        Source fragments are read from the compiled thread page's
        provenance when one exists; otherwise the miner falls back to
        scanning raw-fragment ``threads`` membership and records the
        gap so ``creek lint`` can surface it later. A fragment names its
        thread by title, as ``creek link`` writes it (#2467).
        """
        compiled_thread = compiled.thread(thread.id)
        if compiled_thread is not None:
            linked = compiled.fragment_ids_for(compiled_thread)
        else:
            linked = tuple(
                frag.id
                for frag, _body in fragments
                if thread.title in wikilink_targets(frag.threads)
            )
            if not compiled.bypassed:
                record_compile_gap(
                    vault_path,
                    compiled,
                    target_kind="thread",
                    target_id=thread.id,
                    surfaced_by="mine.thread_terminus",
                )
        description = (
            f"You keep coming back to '{thread.title}' — "
            f"{thread.fragment_count} times now — and it still hasn't become "
            "an essay. Something here wants to be argued out loud."
        )
        score = float(thread.fragment_count) / max(self.min_thread_fragments, 1)
        return IdeaSeed(
            strategy=MiningStrategy.THREAD_TERMINUS,
            title=thread.title,
            source_fragments=linked,
            threads=(thread.id,),
            eddies=(),
            # ``Thread`` keeps enum values, so a loaded thread's affinity is
            # bare strings; the seed declares ``Frequency`` members (#2240).
            frequency_affinity=tuple(
                Frequency(freq) for freq in thread.frequency_affinity
            ),
            brief_description=description,
            score=score,
        )

    # ---- Strategy: Unexplored ontology (#356) ----

    def mine_unexplored_ontology(
        self,
        vault_path: Path,
        *,
        limit: int = 0,
        snapshot: MiningSnapshot | None = None,
        require_corpus: bool = True,
    ) -> list[IdeaSeed]:
        """Return seeds for the rarest dimension tuples (#356).

        Tuples are points in (phase x frequency x mode x register x dosage)
        space. The strategy enumerates every fully-classified Cartesian point in
        dimension space, measures the user's coverage from existing
        fragments, then ranks by inverse coverage so the corners they
        have not yet inhabited surface first. The score is
        ``1 / (1 + count)``; empty cells score ``1.0`` and saturated
        cells trend toward ``0``.

        Args:
            vault_path: Root of the Obsidian vault.
            limit: Maximum number of seeds to surface. ``0`` (the default)
                returns :data:`DEFAULT_UNEXPLORED_LIMIT` seeds. Negative
                values clamp to zero, matching the rest of the public
                surface.
            snapshot: Optional pre-loaded snapshot to avoid re-scanning
                the vault between strategies.
            require_corpus: When ``True`` (the default), return an empty
                list if the vault contains zero fragments — surfacing
                "every combination is unexplored" against an empty
                corpus is uninformative. Tests may set ``False`` to
                exercise the empty-corpus rank-ordering directly.
        """
        snap = self._resolve_snapshot(vault_path, snapshot)
        if require_corpus and not snap.fragments:
            return []
        if limit < 0:
            # Honour the docstring "negative values clamp to zero":
            # ``limit == 0`` means "use the default", ``limit < 0``
            # means "no seeds, full stop" (a caller passing a negative
            # value almost certainly arrived there by arithmetic that
            # underflowed, and a silent fallback to the default would
            # hide the bug).
            return []
        coverage = _coverage_by_tuple(snap.fragments)
        effective_limit = DEFAULT_UNEXPLORED_LIMIT if limit == 0 else limit
        ranked = _rank_tuples_by_inverse_coverage(coverage, effective_limit)
        return list(itertools.starmap(_seed_from_ontology_tuple, ranked))

    # ---- Combined ----

    def mine_all(
        self,
        vault_path: Path,
        *,
        current_phase: Phase,
        snapshot: MiningSnapshot | None = None,
    ) -> list[IdeaSeed]:
        """Run every strategy and return a deduped list, best first.

        Ideas with the owner's notes behind them come before unwritten corners.

        Args:
            vault_path: Root of the Obsidian vault.
            current_phase: The current Archetypal Wavelength phase.
                :attr:`Phase.UNCLASSIFIED` stands for the one most of the last
                weeks' notes were sorted under; with none, the wavelength
                strategy is skipped.
            snapshot: Optional pre-loaded snapshot to avoid re-scanning
                the vault between strategies.
        """
        return list(
            self.mine_all_with_report(
                vault_path,
                current_phase=current_phase,
                snapshot=snapshot,
            ).seeds,
        )

    def mine_all_with_report(
        self,
        vault_path: Path,
        *,
        current_phase: Phase,
        snapshot: MiningSnapshot | None = None,
    ) -> MiningRunReport:
        """Run every strategy and return seeds plus per-strategy diagnostics.

        This is the observability surface the CLI uses to explain a
        zero-seed run (issue #340). Each :class:`StrategyDiagnostic` in
        the returned :class:`MiningRunReport` reports candidates
        considered, candidates kept, the top score the strategy saw,
        the threshold the score is measured against, and an optional
        fallback reason.

        Args:
            vault_path: Root of the Obsidian vault.
            current_phase: The current Archetypal Wavelength phase.
                :attr:`Phase.UNCLASSIFIED` stands for the one most of the last
                weeks' notes were sorted under; with none, the wavelength
                strategy is skipped.
            snapshot: Optional pre-loaded snapshot to avoid re-scanning
                the vault between strategies.
        """
        snap = self._resolve_snapshot(vault_path, snapshot)
        if str(current_phase) == Phase.UNCLASSIFIED.value:
            current_phase = _phase_lately(snap)
        thread_seeds, thread_diag = self._mine_thread_terminus_with_diagnostic(
            vault_path,
            snapshot=snap,
        )
        liminal_seeds, liminal_diag = self._mine_liminal_cross_eddy_with_diagnostic(
            vault_path,
            snapshot=snap,
        )
        wave_seeds, wave_diag = self._mine_wavelength_windows_with_diagnostic(
            vault_path,
            current_phase=current_phase,
            snapshot=snap,
        )
        chain_seeds, chain_diag = self._mine_resonance_chains_with_diagnostic(
            vault_path,
            snapshot=snap,
        )
        gap_seeds, gap_diag = self._mine_unexplored_ontology_with_diagnostic(
            vault_path,
            snapshot=snap,
        )
        combined = thread_seeds + liminal_seeds + wave_seeds + chain_seeds + gap_seeds
        return MiningRunReport(
            seeds=tuple(_dedupe_sorted_seeds(combined)),
            diagnostics=(
                thread_diag,
                liminal_diag,
                wave_diag,
                chain_diag,
                gap_diag,
            ),
        )

    def _mine_unexplored_ontology_with_diagnostic(
        self,
        vault_path: Path,
        *,
        snapshot: MiningSnapshot | None = None,
    ) -> tuple[list[IdeaSeed], StrategyDiagnostic]:
        """Run :meth:`mine_unexplored_ontology` and emit a diagnostic record.

        Reports the cartesian product size as ``candidates_considered``
        (one entry per (phase x frequency x mode x register x dosage)
        cell), the number of seeds returned as ``candidates_kept``, the
        highest inverse-coverage score as ``top_score``, and ``0.0`` as
        the threshold — every cell is reportable, so the floor is
        nominal rather than enforced.
        """
        seeds = self.mine_unexplored_ontology(vault_path, snapshot=snapshot)
        top_score = max((seed.score for seed in seeds), default=0.0)
        diagnostic = StrategyDiagnostic(
            strategy=MiningStrategy.UNEXPLORED_ONTOLOGY,
            candidates_considered=len(_enumerate_ontology_tuples()),
            candidates_kept=len(seeds),
            top_score=top_score,
            threshold=0.0,
            fallback_reason=None,
        )
        _emit_diagnostic(diagnostic)
        return seeds, diagnostic

    # ---- Strategy: Resonance chain ----

    def mine_resonance_chains(
        self,
        vault_path: Path,
        *,
        snapshot: MiningSnapshot | None = None,
    ) -> list[IdeaSeed]:
        """Return seeds from long cross-source chains of resonant fragments.

        Synchronicity records are treated as edges. Connected components
        of size ``>= min_chain_length`` whose fragments span at least two
        distinct source platforms qualify. Edges with similarity below
        :attr:`similarity_resonance` are ignored.
        """
        seeds, _diag = self._mine_resonance_chains_with_diagnostic(
            vault_path,
            snapshot=snapshot,
        )
        return seeds

    def _mine_resonance_chains_with_diagnostic(
        self,
        vault_path: Path,
        *,
        snapshot: MiningSnapshot | None = None,
    ) -> tuple[list[IdeaSeed], StrategyDiagnostic]:
        """Run :meth:`mine_resonance_chains` and emit a diagnostic record.

        Reports the largest connected component size as ``top_score``
        and the chain-length floor as ``threshold`` so the operator
        sees the gap in raw fragment counts. When no synchronicity
        records exist on disk, the diagnostic carries a fallback
        reason and a ``compile-needed`` entry is appended.
        """
        snap = self._resolve_snapshot(vault_path, snapshot)
        qualified_edges = [
            (a, b)
            for a, b, score in snap.synchronicities
            if score >= self.similarity_resonance
        ]
        components = _connected_components(qualified_edges)
        fragments_by_id = {frag.id: frag for frag, _body in snap.fragments}
        seeds = [
            seed
            for seed in (
                self._chain_seed(component, fragments_by_id) for component in components
            )
            if seed is not None
        ]
        largest_component = max((len(c) for c in components), default=0)
        top_score = float(largest_component)
        fallback_reason = self._resonance_fallback_reason(
            synchronicities=snap.synchronicities,
            seeds_kept=len(seeds),
            largest_component=largest_component,
            compiled=snap.compiled_pages,
            vault_path=vault_path,
        )
        diagnostic = StrategyDiagnostic(
            strategy=MiningStrategy.RESONANCE_CHAIN,
            candidates_considered=len(components),
            candidates_kept=len(seeds),
            top_score=top_score,
            threshold=float(self.min_chain_length),
            fallback_reason=fallback_reason,
        )
        _emit_diagnostic(diagnostic)
        return seeds, diagnostic

    def _resonance_fallback_reason(
        self,
        *,
        synchronicities: tuple[tuple[str, str, float], ...],
        seeds_kept: int,
        largest_component: int,
        compiled: CompiledPageIndex,
        vault_path: Path,
    ) -> str | None:
        """Return a fallback reason when no seeds surfaced.

        Three cases:

        - Synchronicities missing entirely → return ``_NO_SYNCHRONICITIES``
          and (unless bypass mode is set) append a ``compile-needed``
          entry to ``compile-gaps.jsonl`` so ``creek lint`` can surface
          the gap later.
        - Synchronicities exist but every connected component is shorter
          than ``min_chain_length`` → return ``_NO_QUALIFYING_CHAIN``
          named with the actual largest component size. Symmetric to
          the wavelength ``_NO_EXPLICIT_PRAXIS`` case.
        - At least one chain seed kept → return ``None``.
        """
        if not synchronicities:
            if not compiled.bypassed:
                record_compile_gap(
                    vault_path,
                    compiled,
                    target_kind="synchronicities",
                    target_id="10-Liminal/Synchronicities",
                    surfaced_by="mine.resonance_chain",
                )
            return _NO_SYNCHRONICITIES
        if seeds_kept == 0:
            return _NO_QUALIFYING_CHAIN.format(
                largest=largest_component,
                threshold=self.min_chain_length,
            )
        return None

    def _chain_seed(
        self,
        component: frozenset[str],
        fragments_by_id: dict[str, Fragment],
    ) -> IdeaSeed | None:
        """Return a chain seed for *component* when it qualifies."""
        if len(component) < self.min_chain_length:
            return None
        frags = [fragments_by_id[fid] for fid in component if fid in fragments_by_id]
        if len(frags) < self.min_chain_length:
            return None
        sources = {str(frag.source.platform) for frag in frags}
        if len(sources) < 2:
            return None

        sorted_ids = tuple(sorted(frag.id for frag in frags))
        frequencies = _union_frequencies(frags)
        first_title = next(
            (frag.title for frag in frags if frag.title), "Resonance chain"
        )
        description = (
            f"The same idea showed up {len(frags)} times, in {len(sources)} "
            "different places you write. What is it circling?"
        )
        return IdeaSeed(
            strategy=MiningStrategy.RESONANCE_CHAIN,
            title=f"Echo chain: {first_title}",
            source_fragments=sorted_ids,
            threads=(),
            eddies=(),
            frequency_affinity=frequencies,
            brief_description=description,
            score=float(len(frags)) / self.min_chain_length,
        )

    # ---- Strategy: Wavelength-phase window ----

    def mine_wavelength_windows(
        self,
        vault_path: Path,
        *,
        current_phase: Phase,
        snapshot: MiningSnapshot | None = None,
    ) -> list[IdeaSeed]:
        """Return seeds surfacing fragments that match the current phase.

        A fragment becomes a seed when its :attr:`wavelength.phase`
        matches *current_phase* and its :attr:`praxis_potential` is
        :attr:`PraxisPotential.EXPLICIT`. Unclassified phases yield no
        seeds.

        Compile-first routing: when a compiled ``06-Frequencies/{F}``
        page exists for the fragment's primary frequency, only its
        provenance fragments surface; fragments outside that
        provenance are deferred until the index is recompiled. Missing
        frequency indexes log a ``compile-needed`` entry.
        """
        seeds, _diag = self._mine_wavelength_windows_with_diagnostic(
            vault_path,
            current_phase=current_phase,
            snapshot=snapshot,
        )
        return seeds

    def _mine_wavelength_windows_with_diagnostic(
        self,
        vault_path: Path,
        *,
        current_phase: Phase,
        snapshot: MiningSnapshot | None = None,
    ) -> tuple[list[IdeaSeed], StrategyDiagnostic]:
        """Run :meth:`mine_wavelength_windows` and emit a diagnostic record.

        The wavelength strategy is a binary phase + praxis gate, so
        ``top_score`` is reported as the number of phase-matching
        fragments and ``threshold`` is the minimum needed (1) for any
        seed to surface — making the gap visible without lying about
        per-candidate similarity.
        """
        if str(current_phase) == Phase.UNCLASSIFIED.value:
            diag = StrategyDiagnostic(
                strategy=MiningStrategy.WAVELENGTH_WINDOW,
                candidates_considered=0,
                candidates_kept=0,
                top_score=0.0,
                threshold=1.0,
                fallback_reason=_UNCLASSIFIED_PHASE,
            )
            _emit_diagnostic(diag)
            return [], diag
        snap = self._resolve_snapshot(vault_path, snapshot)
        phase_matches = [
            frag
            for frag, _body in snap.fragments
            if _matches_phase(frag, current_phase)
        ]
        gaps_logged: set[str] = set()
        seeds = [
            self._seed_from_phase_match(frag, current_phase)
            for frag in phase_matches
            if str(frag.praxis_potential) == PraxisPotential.EXPLICIT.value
            and self._frequency_admits_fragment(
                frag,
                snap.compiled_pages,
                vault_path,
                gaps_logged,
            )
        ]
        if not phase_matches:
            reason: str | None = _NO_PHASE_MATCHES
        elif not seeds:
            reason = _NO_EXPLICIT_PRAXIS
        else:
            reason = None
        diagnostic = StrategyDiagnostic(
            strategy=MiningStrategy.WAVELENGTH_WINDOW,
            candidates_considered=len(phase_matches),
            candidates_kept=len(seeds),
            # Pre-threshold peak — matches the pattern used by the other
            # three strategies. ``len(seeds)`` here would conflate "no
            # phase matches at all" with "all dropped by the praxis gate".
            # The praxis-gate-drop case is surfaced explicitly via
            # ``fallback_reason`` above so the per-strategy CLI breakdown
            # can name the real failure mode without operators having to
            # guess from a raw count.
            top_score=float(len(phase_matches)),
            threshold=1.0,
            fallback_reason=reason,
        )
        _emit_diagnostic(diagnostic)
        return seeds, diagnostic

    def _frequency_admits_fragment(
        self,
        fragment: Fragment,
        compiled: CompiledPageIndex,
        vault_path: Path,
        gaps_logged: set[str],
    ) -> bool:
        """Return ``True`` when *fragment* survives compile-first routing.

        - Compiled frequency-index page exists → fragment must appear in
          its provenance.
        - Compiled frequency-index page missing → log a gap once per
          frequency and admit the fragment (fragments-as-fallback).
        - Bypass mode → admit unconditionally without logging.
        """
        primary = str(fragment.frequency.primary)
        compiled_freq = compiled.frequency_index(primary)
        if compiled_freq is not None:
            return fragment.id in compiled.fragment_ids_for(compiled_freq)
        if compiled.bypassed:
            return True
        if primary not in gaps_logged:
            gaps_logged.add(primary)
            record_compile_gap(
                vault_path,
                compiled,
                target_kind="frequency_index",
                target_id=primary,
                surfaced_by="mine.wavelength_window",
            )
        return True

    def _seed_from_phase_match(
        self,
        fragment: Fragment,
        phase: Phase,
    ) -> IdeaSeed:
        """Build an :class:`IdeaSeed` for a wavelength window match."""
        stretch = _plain_phase(phase)
        description = (
            f"You wrote {_quoted_title(fragment)} during a {stretch} stretch, "
            "and it names something to actually do. You're in that stretch "
            "again now — worth revisiting?"
        )
        return IdeaSeed(
            strategy=MiningStrategy.WAVELENGTH_WINDOW,
            title=fragment.title,
            source_fragments=(fragment.id,),
            threads=tuple(fragment.threads),
            eddies=tuple(fragment.eddies),
            frequency_affinity=_fragment_frequencies(fragment),
            brief_description=description,
            score=1.0,
        )

    # ---- Strategy: Liminal x Eddy ----

    def mine_liminal_cross_eddy(
        self,
        vault_path: Path,
        *,
        snapshot: MiningSnapshot | None = None,
    ) -> list[IdeaSeed]:
        """Return seeds pairing liminal fragments with resonant eddies.

        For every fragment under ``10-Liminal/{Unnamed,Compost}``, the
        most similar eddy at or above the embedding space's calibrated
        threshold becomes the anchor. The cosine compares the liminal fragment's
        title + body text against the *compiled* eddy page's body when
        one exists, falling back to the eddy's frontmatter description
        and recording a ``compile-needed`` entry per missing eddy.
        """
        seeds, _diag = self._mine_liminal_cross_eddy_with_diagnostic(
            vault_path,
            snapshot=snapshot,
        )
        return seeds

    def _mine_liminal_cross_eddy_with_diagnostic(
        self,
        vault_path: Path,
        *,
        snapshot: MiningSnapshot | None = None,
    ) -> tuple[list[IdeaSeed], StrategyDiagnostic]:
        """Run :meth:`mine_liminal_cross_eddy` and emit a diagnostic record."""
        snap = self._resolve_snapshot(vault_path, snapshot)
        matches, unscored = self._liminal_matches(vault_path, snap)
        threshold = self._similarity.threshold if self._similarity else 0.0
        seeds = list(
            itertools.starmap(
                self._seed_from_liminal,
                (match for match in matches if match[2] >= threshold),
            )
        )
        reason = _unscored_reason(unscored) or (
            None if snap.liminal_fragments else _NO_LIMINAL_FRAGMENTS
        )
        diagnostic = StrategyDiagnostic(
            strategy=MiningStrategy.LIMINAL_CROSS_EDDY,
            candidates_considered=len(snap.liminal_fragments),
            candidates_kept=len(seeds),
            top_score=max((score for _f, _e, score in matches), default=0.0),
            threshold=threshold,
            fallback_reason=reason,
        )
        _emit_diagnostic(diagnostic)
        return seeds, diagnostic

    def _liminal_matches(
        self,
        vault_path: Path,
        snap: MiningSnapshot,
    ) -> tuple[list[tuple[Fragment, Eddy, float]], int]:
        """Return each liminal fragment's most similar eddy, regardless of threshold.

        The diagnostic surfaces the best score even when it failed to clear
        the threshold. Every text goes to the embedder in one call; a
        fragment or eddy whose text the route may not see is counted, and a
        fragment is matched only against the eddies that were embedded.

        Args:
            vault_path: The vault root, for compile gaps and eddy tiers.
            snap: The mining snapshot.

        Returns:
            ``(fragment, eddy, cosine)`` per scored fragment, and how many
            fragments and eddies went unscored.

        Raises:
            MiningEmbeddingsUnavailableError: When there are liminal
                fragments and eddies to compare and no embedder.
        """
        if not snap.liminal_fragments or not snap.eddies:
            return [], 0
        similarity = require(self._similarity)
        gaps_logged: set[str] = set()
        eddy_texts = [
            self._eddy_compare_text(eddy, snap.compiled_pages, vault_path, gaps_logged)
            for eddy in snap.eddies
        ]
        tiers = compiled_tiers(
            vault_path, snap.compiled_pages, eddy_ids=[e.id for e in snap.eddies]
        )
        fragment_texts = [
            (f"{fragment.title}\n{body}", tier_of(fragment))
            for fragment, body, _kind in snap.liminal_fragments
        ]
        vectors = similarity.vectors(
            fragment_texts
            + [
                (text, tiers[e.id])
                for e, text in zip(snap.eddies, eddy_texts, strict=True)
            ]
        )
        count = len(fragment_texts)
        eddies = _embedded(snap.eddies, vectors[count:])
        fragments = _embedded(
            [fragment for fragment, _body, _kind in snap.liminal_fragments],
            vectors[:count],
        )
        matches = (
            [(fragment, *_nearest(vector, eddies)) for fragment, vector in fragments]
            if eddies
            else []
        )
        unscored = (count - len(matches)) + (len(snap.eddies) - len(eddies))
        return matches, unscored

    def _eddy_compare_text(
        self,
        eddy: Eddy,
        compiled: CompiledPageIndex,
        vault_path: Path,
        gaps_logged: set[str],
    ) -> str:
        """Return the comparison text for *eddy*, compile-first.

        Uses the compiled eddy page's body when available; otherwise
        falls back to the eddy's frontmatter description and logs a
        compile-gap entry.

        ``gaps_logged`` is a per-run accumulator of eddy IDs whose gap
        has already been recorded; it ensures one entry per missing
        eddy regardless of how many liminal fragments visit it,
        mirroring the wavelength-window dedup contract.
        """
        compiled_eddy = compiled.eddy(eddy.id)
        if compiled_eddy is not None:
            return f"{compiled_eddy.title}\n{compiled_eddy.body}"
        if not compiled.bypassed and eddy.id not in gaps_logged:
            gaps_logged.add(eddy.id)
            record_compile_gap(
                vault_path,
                compiled,
                target_kind="eddy",
                target_id=eddy.id,
                surfaced_by="mine.liminal_cross_eddy",
            )
        return f"{eddy.title}\n{eddy.description}"

    def _seed_from_liminal(
        self,
        fragment: Fragment,
        eddy: Eddy,
        score: float,
    ) -> IdeaSeed:
        """Build an :class:`IdeaSeed` for a liminal x eddy resonance."""
        description = (
            f"Something you couldn't name yet, {_quoted_title(fragment)}, "
            f"keeps brushing against '{eddy.title}'. What is it trying to "
            "say about that?"
        )
        title = f"Naming what orbits '{eddy.title}'"
        return IdeaSeed(
            strategy=MiningStrategy.LIMINAL_CROSS_EDDY,
            title=title,
            source_fragments=(fragment.id,),
            threads=(),
            eddies=(eddy.id,),
            frequency_affinity=_fragment_frequencies(fragment),
            brief_description=description,
            score=score,
        )


_T = TypeVar("_T")


def _embedded(
    items: Sequence[_T], vectors: Sequence[Vector | None]
) -> list[tuple[_T, Vector]]:
    """Pair each of *items* with its vector, leaving out those not embedded."""
    return [
        (item, vector)
        for item, vector in zip(items, vectors, strict=True)
        if vector is not None
    ]


def _not_echoed(
    threads: list[Thread], vectors: Sequence[Vector | None], threshold: float
) -> tuple[list[Thread], int]:
    """Return the *threads* whose title echoes no essay's, and how many went unscored.

    *vectors* holds the threads' title vectors, then every essay's. One essay
    the route refused leaves every thread unjudged: it could be the echo.
    """
    essays = vectors[len(threads) :]
    known = [vector for vector in essays if vector is not None]
    if len(known) < len(essays):
        return [], len(threads)
    scored = _embedded(threads, vectors[: len(threads)])
    kept = [
        thread for thread, vector in scored if not _echoes(vector, known, threshold)
    ]
    return kept, len(threads) - len(scored)


def _echoes(vector: Vector, essays: Sequence[Vector], threshold: float) -> bool:
    """Return whether *vector* is at least *threshold* similar to any essay's."""
    return any(cosine(vector, essay) >= threshold for essay in essays)


def _nearest(vector: Vector, eddies: list[tuple[Eddy, Vector]]) -> tuple[Eddy, float]:
    """Return the eddy most similar to *vector*, the first on a tie, and its cosine."""
    return max(
        ((eddy, cosine(vector, other)) for eddy, other in eddies),
        key=operator.itemgetter(1),
    )


def _unscored_reason(count: int) -> str | None:
    """Return the diagnostic reason for *count* unscored candidates, if any."""
    return UNSCORED_REASON.format(count=count) if count else None


def _emit_diagnostic(diagnostic: StrategyDiagnostic) -> None:
    """Log a one-line INFO record summarising one strategy's run.

    The shape (``[mine] <strategy>: ...``) is part of the operator
    contract — operators grep for it in pipeline logs to triage a
    zero-seed mining run (issue #340). Changing the prefix without
    updating downstream tooling will silently break that workflow.
    """
    reason = (
        f" reason={diagnostic.fallback_reason}" if diagnostic.fallback_reason else ""
    )
    logger.info(
        "[mine] %s: %d considered, %d kept (top_score=%.3f threshold=%.3f)%s",
        diagnostic.strategy.value,
        diagnostic.candidates_considered,
        diagnostic.candidates_kept,
        diagnostic.top_score,
        diagnostic.threshold,
        reason,
    )


def _dedupe_sorted_seeds(seeds: list[IdeaSeed]) -> list[IdeaSeed]:
    """Deduplicate *seeds* by identity, and put those with notes behind them first.

    Each strategy scores on a scale of its own, and a corner nobody has written
    from always scores the most there is. Sorted by score alone, ten of those
    filled the list, and ``creek draft`` began from nothing the owner had said
    (#2552). Within each half: score desc / strategy / title.
    """
    deduped: list[IdeaSeed] = []
    seen: set[IdeaSeed] = set()
    for seed in seeds:
        if seed in seen:
            continue
        seen.add(seed)
        deduped.append(seed)
    deduped.sort(
        key=lambda s: (
            s.strategy is MiningStrategy.UNEXPLORED_ONTOLOGY,
            -s.score,
            s.strategy.value,
            s.title,
        )
    )
    return deduped


def _fragment_frequencies(fragment: Fragment) -> tuple[Frequency, ...]:
    """Return primary frequency plus any unique secondaries, in order.

    ``use_enum_values=True`` means the attributes are raw strings; callers
    still receive :class:`Frequency` values for type safety.
    """
    primary = Frequency(fragment.frequency.primary)
    result: list[Frequency] = [primary]
    seen = {primary}
    for secondary in fragment.frequency.secondary:
        freq = Frequency(secondary)
        if freq in seen:
            continue
        seen.add(freq)
        result.append(freq)
    return tuple(result)


def _fragment_to_ontology_tuple(fragment: Fragment) -> OntologyTuple | None:
    """Return the fragment's full ontology position, or ``None`` if any axis is unset.

    Fragments missing a dimension (``UNCLASSIFIED`` phase / frequency /
    mode / dosage or absent voice register) do not contribute to coverage:
    counting them would falsely inflate the rarest-corner signal with
    fragments that are themselves under-classified.
    """
    register = fragment.voice.voice_register
    if register is None:
        return None
    try:
        phase = Phase(fragment.wavelength.phase)
        frequency = Frequency(fragment.frequency.primary)
        mode = Mode(fragment.wavelength.mode)
        dosage = Dosage(fragment.wavelength.dosage)
        voice = VoiceRegister(register)
    except ValueError:
        return None
    unclassified = {
        phase == Phase.UNCLASSIFIED,
        frequency == Frequency.UNCLASSIFIED,
        mode == Mode.UNCLASSIFIED,
        dosage == Dosage.UNCLASSIFIED,
    }
    if True in unclassified:
        return None
    return OntologyTuple(
        phase=phase,
        frequency=frequency,
        mode=mode,
        voice_register=voice,
        dosage=dosage,
    )


def _coverage_by_tuple(
    fragments: tuple[tuple[Fragment, str], ...],
) -> dict[OntologyTuple, int]:
    """Return a count of how many fragments occupy each ontology tuple.

    Only fully-classified fragments contribute. Tuples with zero
    coverage are absent from the returned mapping; the caller materialises
    them by enumerating the full Cartesian product.
    """
    counts: dict[OntologyTuple, int] = {}
    for fragment, _body in fragments:
        position = _fragment_to_ontology_tuple(fragment)
        if position is None:
            continue
        counts[position] = counts.get(position, 0) + 1
    return counts


def _classified_values(enum_cls: type[_EnumT], unclassified: _EnumT) -> list[_EnumT]:
    """Return every enum member except the ``UNCLASSIFIED`` sentinel."""
    return [value for value in enum_cls if value is not unclassified]


def _enumerate_ontology_tuples() -> list[OntologyTuple]:
    """Return every fully-classified point in the dimension Cartesian product.

    ``UNCLASSIFIED`` values are excluded from every dimension so seeds
    represent meaningful corners. The order is deterministic — the
    enum-iteration order is the source — so equal-score ranks are stable
    across runs.
    """
    product = itertools.product(
        _classified_values(Phase, Phase.UNCLASSIFIED),
        _classified_values(Frequency, Frequency.UNCLASSIFIED),
        _classified_values(Mode, Mode.UNCLASSIFIED),
        VoiceRegister,
        _classified_values(Dosage, Dosage.UNCLASSIFIED),
    )
    return list(itertools.starmap(_build_ontology_tuple, product))


def _build_ontology_tuple(
    phase: Phase,
    frequency: Frequency,
    mode: Mode,
    register: VoiceRegister,
    dosage: Dosage,
) -> OntologyTuple:
    """Return an :class:`OntologyTuple` for the five dimensional positions."""
    return OntologyTuple(
        phase=phase,
        frequency=frequency,
        mode=mode,
        voice_register=register,
        dosage=dosage,
    )


def _rank_tuples_by_inverse_coverage(
    coverage: dict[OntologyTuple, int],
    limit: int,
) -> list[tuple[OntologyTuple, int]]:
    """Return the *limit* rarest tuples as ``(position, count)`` pairs.

    Empty cells (count zero) rank highest. Ties resolve deterministically, by
    :func:`_spread_out`: neighbours in enumeration order differ in one respect
    only, so ten in a row were ten versions of the same corner.
    """
    ranked: list[tuple[OntologyTuple, int]] = [
        (position, coverage.get(position, 0))
        for position in _spread_out(_enumerate_ontology_tuples())
    ]
    ranked.sort(key=operator.itemgetter(1))
    return ranked[:limit]


def _spread_out(positions: list[OntologyTuple]) -> list[OntologyTuple]:
    """Return *positions* reordered so that neighbours have little in common.

    Args:
        positions: Every position, in enumeration order.

    Returns:
        The same positions, visited in steps of the golden section.
    """
    total = len(positions)
    step = next(
        candidate
        for candidate in range(max(1, round(total * _GOLDEN_SECTION)), total + 2)
        if math.gcd(candidate, total) == 1
    )
    return [positions[index * step % total] for index in range(total)]


def _phase_lately(snapshot: MiningSnapshot) -> Phase:
    """Return the phase most of the last weeks' notes were sorted under.

    Args:
        snapshot: The notes the caller may read.

    Returns:
        The phase, or :attr:`Phase.UNCLASSIFIED` when nothing lately has one.
    """
    today = datetime.now(tz=UTC).date()
    since = today - timedelta(days=DEFAULT_CURRENT_PHASE_WINDOW_DAYS - 1)
    notes = [fragment for fragment, _body in snapshot.fragments]
    return Phase(WavelengthTracker().analyze_period(notes, since, today).dominant_phase)


def _seed_from_ontology_tuple(position: OntologyTuple, count: int) -> IdeaSeed:
    """Build an :class:`IdeaSeed` for an under-explored ontology tuple."""
    label = position.label()
    if count == 0:
        coverage_clause = "never written from"
    else:
        pieces = "piece" if count == 1 else "pieces"
        coverage_clause = f"barely written from ({count} {pieces})"
    description = (
        f"A corner of your voice you've {coverage_clause}: "
        f"{CANONICAL_FREQUENCY_NAMES[position.frequency]} material, in your "
        f"{position.voice_register.value} register, taken from the "
        f"{position.mode.value} stance, during a {_plain_phase(position.phase)} "
        f"stretch, on the {position.dosage.value} side. What would the essay "
        "you haven't written here sound like?"
    )
    return IdeaSeed(
        strategy=MiningStrategy.UNEXPLORED_ONTOLOGY,
        title=f"Unexplored: {label}",
        source_fragments=(),
        threads=(),
        eddies=(),
        frequency_affinity=(position.frequency,),
        brief_description=description,
        score=1.0 / (1 + count),
    )


def _plain_phase(phase: Phase) -> str:
    """Return the phase name as a reader would say it (``bottoming out``)."""
    return phase.value.replace("_", " ")


def _quoted_title(fragment: Fragment) -> str:
    """Return the fragment's title in quotes, or a plain stand-in when it has none.

    Seed descriptions are read by the vault owner (state page, CrawDad),
    so they name the piece the way its author would — by title — and
    never by the raw fragment id.
    """
    return f"'{fragment.title}'" if fragment.title else "an untitled piece"


def _connected_components(edges: list[tuple[str, str]]) -> list[frozenset[str]]:
    """Return connected components of the undirected graph defined by *edges*."""
    adjacency: dict[str, set[str]] = {}
    for a, b in edges:
        adjacency.setdefault(a, set()).add(b)
        adjacency.setdefault(b, set()).add(a)

    seen: set[str] = set()
    components: list[frozenset[str]] = []
    for node in adjacency:
        if node in seen:
            continue
        stack = [node]
        cluster: set[str] = set()
        while stack:
            current = stack.pop()
            if current in cluster:
                continue
            cluster.add(current)
            stack.extend(adjacency[current] - cluster)
        seen |= cluster
        components.append(frozenset(cluster))
    return components


def _union_frequencies(fragments: list[Fragment]) -> tuple[Frequency, ...]:
    """Return the ordered union of primary frequencies in *fragments*."""
    seen: list[Frequency] = []
    seen_set: set[Frequency] = set()
    for fragment in fragments:
        freq = Frequency(fragment.frequency.primary)
        if freq in seen_set:
            continue
        seen_set.add(freq)
        seen.append(freq)
    return tuple(seen)


def _matches_phase(fragment: Fragment, phase: Phase) -> bool:
    """Return ``True`` when the fragment's wavelength phase equals *phase*."""
    return str(fragment.wavelength.phase) == phase.value


def _is_active(thread: Thread) -> bool:
    """Return ``True`` when *thread* has ``ACTIVE`` status.

    ``use_enum_values=True`` on the model means ``thread.status`` is the
    raw string value after validation, so we compare against
    :attr:`ThreadStatus.ACTIVE`'s value.
    """
    return str(thread.status) == ThreadStatus.ACTIVE.value


_PHASE_AWARE_STRATEGIES: dict[str, frozenset[MiningStrategy]] = {
    # Down phases prefer compost / synchronicity seeds; surfacing a
    # "draft your next essay" prompt during Bottoming Out misreads the
    # season. The ontology treats these phases as receptive.
    Phase.BOTTOMING_OUT.value: frozenset(
        {MiningStrategy.LIMINAL_CROSS_EDDY, MiningStrategy.RESONANCE_CHAIN},
    ),
    Phase.DIMINISHING.value: frozenset(
        {MiningStrategy.LIMINAL_CROSS_EDDY, MiningStrategy.RESONANCE_CHAIN},
    ),
    Phase.WITHDRAWAL.value: frozenset(
        {MiningStrategy.LIMINAL_CROSS_EDDY, MiningStrategy.RESONANCE_CHAIN},
    ),
    # Up phases prefer drafting / mining prompts that act on momentum.
    Phase.RISING.value: frozenset(
        {MiningStrategy.THREAD_TERMINUS, MiningStrategy.WAVELENGTH_WINDOW},
    ),
    Phase.PEAKING.value: frozenset(
        {MiningStrategy.THREAD_TERMINUS, MiningStrategy.WAVELENGTH_WINDOW},
    ),
    # Restoration is transitional; surface all four to mirror that.
    Phase.RESTORATION.value: frozenset(
        {
            MiningStrategy.LIMINAL_CROSS_EDDY,
            MiningStrategy.RESONANCE_CHAIN,
            MiningStrategy.THREAD_TERMINUS,
            MiningStrategy.WAVELENGTH_WINDOW,
        },
    ),
}
"""Which mining strategies surface for each phase (FEAT-007 pre-decided).

Bottoming Out / Diminishing / Withdrawal lean compost; Rising / Peaking
lean drafting; Restoration mixes both. Unclassified passes all four
through (handled in :func:`phase_filtered_seeds`).
"""

DEFAULT_PHASE_FILTERED_SEEDS: int = 5
"""Default cap on phase-filtered seeds (FEAT-007: 4-5 suggested questions)."""


def phase_filtered_seeds(
    vault_path: Path,
    phase: Phase | str,
    *,
    n: int = DEFAULT_PHASE_FILTERED_SEEDS,
    miner: IdeaMiner | None = None,
    snapshot: MiningSnapshot | None = None,
) -> list[IdeaSeed]:
    """Return up to *n* :class:`IdeaSeed` objects filtered for *phase*.

    The miner runs every strategy via :meth:`IdeaMiner.mine_all`, then
    keeps only the strategies appropriate for *phase* (see
    :data:`_PHASE_AWARE_STRATEGIES`). Unrecognised phases — including
    :attr:`Phase.UNCLASSIFIED` — fall through with no strategy filter:
    every seed competes on score.

    Args:
        vault_path: Root of the Obsidian vault.
        phase: Current wavelength phase. Accepts :class:`Phase` members
            or their string values for ergonomics from callers that
            already hold the raw string from frontmatter.
        n: Maximum number of seeds to return. Negative values clamp to
            zero.
        miner: Optional pre-configured :class:`IdeaMiner`. Defaults to
            a fresh instance with library defaults.
        snapshot: Optional pre-loaded :class:`MiningSnapshot`, forwarded
            verbatim to :meth:`IdeaMiner.mine_all`, which already accepts
            one. ``None`` (the default) leaves the miner to load its own, so
            no existing caller's behaviour changes.

            ``creek state`` supplies a snapshot it has narrowed to the
            threads and eddies its tier ceiling admitted (#969). That
            narrowing cannot be made here, or in
            :func:`_load_mining_snapshot`: :class:`~creek.models.Thread` and
            :class:`~creek.models.Eddy` carry no ``privacy_tier`` field, so a
            raw-frontmatter gate on ``02-Threads`` / ``03-Eddies`` would have
            no evidence to read and would fail closed on *every* thread and
            eddy — silently deleting the thread-terminus and liminal-cross-
            eddy strategies for every ``creek mine`` caller below
            ``ceiling=intimate``. A caller that can derive those tiers
            passes the result in; this module keeps its own behaviour.

    Returns:
        Up to *n* seeds ordered by descending score, then strategy, then
        title — matching :meth:`IdeaMiner.mine_all`'s ordering.
    """
    phase_value = phase.value if isinstance(phase, Phase) else str(phase)
    if n <= 0:
        return []
    try:
        current_phase = Phase(phase_value)
    except ValueError:
        current_phase = Phase.UNCLASSIFIED
    active_miner = miner if miner is not None else IdeaMiner()
    all_seeds = active_miner.mine_all(
        vault_path,
        current_phase=current_phase,
        snapshot=snapshot,
    )
    allowed = _PHASE_AWARE_STRATEGIES.get(phase_value)
    filtered = (
        all_seeds
        if allowed is None
        else [seed for seed in all_seeds if seed.strategy in allowed]
    )
    return filtered[:n]
