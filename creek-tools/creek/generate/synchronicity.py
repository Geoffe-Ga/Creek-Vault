"""Synchronicity detection — flag surprising cross-source resonances.

Section 10.3 of the Creek Ontology describes *synchronicities* as
meaningful coincidences: fragments from very different sources and times
that arrive at near-identical meaning.  The linking pass already surfaces
resonance pairs via cosine similarity; this module filters those
resonances against three criteria, asks a model which of the survivors are
meaningful coincidences, and writes a reflection note to
``10-Liminal/Synchronicities/`` for each it names.

The three criteria select candidates; none is a stand-in for judgment: the
similarity is the embedding model's, and the other two are facts about the
source and the dates.

1. Semantic similarity strictly greater than 0.9.
2. The two fragments come from *different* source platforms.
3. Their authored timestamps are separated by more than 30 days
   (FEAT-031: routed through :func:`creek.time.effective_authored_at`
   so a multi-year corpus ingested in one batch still surfaces
   cross-year pairs).

The regex status-phrase and proper-noun "same project" filter that used to
be a fourth criterion is deleted (#2160, epic #2155): it guessed at meaning
with keywords, and it is not coming back. For a while cosine above 0.9 was
the only filter left, with nothing to stop the report filling the folder.
Since #2238 the decision is a model's:
:meth:`creek.generate.liminal_judge.LiminalJudge.coincidences`, on the
decisions and paradox reports' routes, per-tier admission (the raw tier, so
a fragment with none counts as personal) and strict-JSON verdicts. With no model,
no route that may see a candidate, or an unusable answer the report refuses
and writes nothing; it never falls back to the threshold alone.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import frontmatter

from creek.classify.privacy_filter import (
    PrivacyTierOverride,
    raw_privacy_tier,
    within_ceiling,
)
from creek.generate.liminal_judge import LiminalJudgmentRefusedError, Passage
from creek.generate.note_links import open_note_links
from creek.link.embeddings import Resonance
from creek.models import Synchronicity
from creek.time import effective_authored_at
from creek.vault.links import link_safe_name, read_header_meta

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from creek.config import EmbeddingsConfig
    from creek.generate.liminal_judge import LiminalJudge, Verdict
    from creek.link.embeddings import TextEmbedder
    from creek.models import Fragment, FragmentLevel

logger = logging.getLogger(__name__)

DEFAULT_SIMILARITY_THRESHOLD: float = 0.9
"""Cosine similarity must exceed this value to qualify as a synchronicity."""

DEFAULT_MIN_TIME_GAP_DAYS: int = 30
"""Fragments must be separated by more than this many days."""

_REFLECTION_PROMPT = (
    "These fragments emerged independently but echo each other. "
    "What pattern is trying to surface?"
)


_SYNCHRONICITY_SUBPATH: tuple[str, str] = ("10-Liminal", "Synchronicities")
"""Vault-relative home of the reflection notes this module writes.

Named once so the scaffold drift guard can derive it instead of
re-typing it (#1025)."""

_LEGACY_TUPLE_ARITY: int = 3
"""Pre-FEAT-024 resonance tuple shape: (id_a, id_b, similarity)."""

_PAIR_SIZE: int = 2
"""A synchronicity links exactly two fragments (its idempotency key)."""


_PURGED_ID: str = "purged"
"""What a purge leaves where an erased fragment's id stood, brackets stripped."""


def recorded_pair(meta: Mapping[str, object]) -> tuple[str, str] | None:
    """Return the two fragment ids a synchronicity note records, or ``None``.

    The one reading of that pair for ``creek mine`` and ``creek state``. Both
    used to ask for ``fragment_a_id`` and ``fragment_b_id``, which
    :meth:`SynchronicityDetector.create_synchronicity_note` never writes, so
    neither saw a note the report had made (#1438). It writes
    ``fragments: [a, b]``; brackets around them, which it wrote before #2455,
    and the older keys are still honoured.

    Args:
        meta: The note's front matter.

    Returns:
        The pair, brackets stripped, or ``None`` when the note names no two
        different fragments, or names one that has been purged.
    """
    listed = meta.get("fragments")
    named = (
        listed
        if isinstance(listed, list) and len(listed) == _PAIR_SIZE
        else [meta.get("fragment_a_id"), meta.get("fragment_b_id")]
    )
    ids = [item.strip("[] ") for item in named if isinstance(item, str)]
    if len(set(ids) - {"", _PURGED_ID}) != _PAIR_SIZE:
        return None
    first, second = ids
    return first, second


def _normalise_resonance(
    resonance: Resonance | tuple[str, str, float],
) -> tuple[str, str, float, FragmentLevel, FragmentLevel] | None:
    """Unpack either resonance flavour into a uniform 5-tuple.

    Accepting both the canonical :class:`Resonance` model and the
    pre-FEAT-024 ``(id_a, id_b, similarity)`` tuple keeps existing
    callers (and historical fixtures in test suites) working through
    the transition. Any other shape is logged and returned as ``None``
    so the detection loop can skip it without raising.

    Args:
        resonance: A :class:`Resonance` or a legacy 3-tuple.

    Returns:
        ``(fragment_a_id, fragment_b_id, similarity, from_level,
        to_level)`` for recognised shapes; ``None`` otherwise.
    """
    if isinstance(resonance, Resonance):
        # ``model_config`` is set to ``use_enum_values=False`` by default,
        # so the level fields are already plain ``FragmentLevel`` strings.
        return (
            resonance.fragment_a_id,
            resonance.fragment_b_id,
            resonance.similarity,
            resonance.from_level,
            resonance.to_level,
        )
    if isinstance(resonance, tuple) and len(resonance) == _LEGACY_TUPLE_ARITY:
        frag_a_id, frag_b_id, similarity = resonance
        return (frag_a_id, frag_b_id, similarity, "document", "document")
    logger.warning(
        "Unrecognised resonance shape %r; skipping. Pass a Resonance or "
        "a (id_a, id_b, similarity) tuple.",
        type(resonance).__name__,
    )
    return None


SYNCHRONICITY_EMBEDDINGS_UNAVAILABLE_REASON: str = (
    "no embeddings cached; run `creek link --method embeddings` first"
)
"""Why a synchronicity report refused for want of vectors. Fixed text."""


class SynchronicityEmbeddingsUnavailableError(RuntimeError):
    """No fragment has a cached embedding, so no pair was compared (#2633)."""

    def __init__(self) -> None:
        """Carry the fixed reason."""
        super().__init__(SYNCHRONICITY_EMBEDDINGS_UNAVAILABLE_REASON)


class SynchronicityDetector:
    """Filter resonances down to meaningful cross-source synchronicities.

    Attributes:
        similarity_threshold: Minimum cosine similarity (strictly greater
            than) required.  Defaults to :data:`DEFAULT_SIMILARITY_THRESHOLD`.
        min_time_gap_days: Minimum number of days between the two
            fragments' creation timestamps (strictly greater than).
            Defaults to :data:`DEFAULT_MIN_TIME_GAP_DAYS`.
    """

    def __init__(
        self,
        similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
        min_time_gap_days: int = DEFAULT_MIN_TIME_GAP_DAYS,
    ) -> None:
        """Initialise the detector with optional threshold overrides.

        Args:
            similarity_threshold: Minimum cosine similarity (exclusive).
            min_time_gap_days: Minimum creation-time gap in days (exclusive).
        """
        self.similarity_threshold = similarity_threshold
        self.min_time_gap_days = min_time_gap_days

    def detect_synchronicities(
        self,
        resonances: list[Resonance] | list[tuple[str, str, float]],
        fragments: dict[str, Fragment],
    ) -> list[Synchronicity]:
        """Filter *resonances* into :class:`Synchronicity` records.

        FEAT-024 ranks cross-level pairs (``level_a != level_b``) ahead
        of same-level pairs in the returned list — when a sentence-level
        child resonates with an exchange-level fragment from a different
        source, that asymmetry is itself a signal worth surfacing
        deliberately rather than burying among same-level matches.

        Args:
            resonances: :class:`Resonance` records (canonical) or the
                legacy ``(fragment_id_a, fragment_id_b, similarity)``
                tuple form, both emitted by
                :class:`~creek.link.embeddings.EmbeddingLinker` across
                FEAT-024's transition. Tuples carry no level metadata,
                so synchronicities derived from them keep the default
                ``"document"`` levels.
            fragments: Mapping of fragment ID to :class:`Fragment` used
                to inspect metadata.  Resonances referencing unknown IDs
                are silently skipped.

        Returns:
            A list of :class:`Synchronicity` objects, one per qualifying
            resonance, sorted with cross-level pairs first (highest
            similarity within each group).
        """
        results: list[Synchronicity] = []
        for resonance in resonances:
            normalised = _normalise_resonance(resonance)
            if normalised is None:
                continue
            frag_a_id, frag_b_id, similarity, from_level, to_level = normalised
            frag_a = fragments.get(frag_a_id)
            frag_b = fragments.get(frag_b_id)
            if frag_a is None or frag_b is None:
                continue
            sync = self._evaluate_pair(
                frag_a,
                frag_b,
                similarity,
                from_level=from_level,
                to_level=to_level,
            )
            if sync is not None:
                results.append(sync)
        # Cross-level pairs (level_a != level_b) sort first; within each
        # group, highest similarity wins. The boolean sort key works
        # because Python sorts ``False`` before ``True``.
        results.sort(key=lambda s: (s.level_a == s.level_b, -s.similarity))
        return results

    def _evaluate_pair(
        self,
        frag_a: Fragment,
        frag_b: Fragment,
        similarity: float,
        *,
        from_level: FragmentLevel,
        to_level: FragmentLevel,
    ) -> Synchronicity | None:
        """Return a :class:`Synchronicity` if the pair passes every criterion.

        Args:
            frag_a: First fragment in the resonance pair.
            frag_b: Second fragment in the resonance pair.
            similarity: Cosine similarity score for the pair.
            from_level: Structural level recorded on the resonance for
                ``frag_a`` (defaults to ``"document"`` for legacy tuples).
            to_level: Structural level recorded on the resonance for
                ``frag_b``.

        Returns:
            A :class:`Synchronicity` record, or ``None`` if any criterion
            fails.
        """
        if similarity <= self.similarity_threshold:
            return None
        if frag_a.source.platform == frag_b.source.platform:
            return None

        earlier, later, level_earlier, level_later = self._chronological_pair(
            frag_a,
            frag_b,
            from_level=from_level,
            to_level=to_level,
        )
        # FEAT-031: gap is measured against the authored-date
        # precedence so cross-year synchronicities survive batch
        # ingestion (which would otherwise collapse ``created`` to a
        # single wall-clock moment and reduce the gap to zero).
        gap_days = (effective_authored_at(later) - effective_authored_at(earlier)).days
        if gap_days <= self.min_time_gap_days:
            return None

        return Synchronicity(
            fragment_a_id=earlier.id,
            fragment_b_id=later.id,
            similarity=similarity,
            time_gap_days=gap_days,
            source_a=earlier.source.platform,
            source_b=later.source.platform,
            level_a=level_earlier,
            level_b=level_later,
        )

    @staticmethod
    def _chronological_pair(
        frag_a: Fragment,
        frag_b: Fragment,
        *,
        from_level: FragmentLevel,
        to_level: FragmentLevel,
    ) -> tuple[Fragment, Fragment, FragmentLevel, FragmentLevel]:
        """Return the pair ordered ``(earlier, later, lvl_earlier, lvl_later)``.

        Ordering by creation time matches what the synchronicity record
        promises (``fragment_a_id`` is always the earlier of the two);
        the levels follow the same flip so callers can attribute each
        level to the right endpoint without re-checking timestamps.

        Args:
            frag_a: First fragment in the resonance pair.
            frag_b: Second fragment in the resonance pair.
            from_level: Resonance-recorded level of ``frag_a``.
            to_level: Resonance-recorded level of ``frag_b``.

        Returns:
            ``(earlier, later, level_earlier, level_later)``.
        """
        # FEAT-031: order by the authored-date precedence so the
        # "earlier" fragment is the one actually authored first, even
        # when both share an ingest-time ``created`` wall-clock.
        if effective_authored_at(frag_a) <= effective_authored_at(frag_b):
            return frag_a, frag_b, from_level, to_level
        return frag_b, frag_a, to_level, from_level

    def create_synchronicity_note(
        self,
        sync: Synchronicity,
        fragments: dict[str, Fragment],
        vault_path: Path,
    ) -> Path:
        """Write a synchronicity reflection note to the vault.

        The note lives at ``{vault_path}/10-Liminal/Synchronicities/`` and
        carries YAML frontmatter describing the pair plus a body with
        fragment excerpts, the similarity score, the time gap, and the
        reflection prompt from Section 10.3 of the ontology.

        Args:
            sync: The synchronicity to serialise.
            fragments: Mapping that must contain both referenced fragments.
            vault_path: Root of the Obsidian vault.

        Returns:
            Path to the written markdown file.

        Raises:
            KeyError: If either referenced fragment is missing from
                *fragments*.
        """
        frag_a = fragments[sync.fragment_a_id]
        frag_b = fragments[sync.fragment_b_id]

        target_dir = vault_path.joinpath(*_SYNCHRONICITY_SUBPATH)
        target_dir.mkdir(parents=True, exist_ok=True)
        note_path = target_dir / f"{sync.id}.md"

        body = open_note_links(self._render_body(sync, frag_a, frag_b), vault_path)

        post = frontmatter.Post(
            content=body,
            type="synchronicity",
            id=sync.id,
            fragments=[frag_a.id, frag_b.id],
            similarity=round(sync.similarity, 4),
            time_gap_days=sync.time_gap_days,
            sources=[str(sync.source_a), str(sync.source_b)],
            meaning=sync.meaning,
            judged_by=sync.judged_by,
            tags=sync.tags.copy(),
        )
        note_path.write_text(frontmatter.dumps(post), encoding="utf-8")
        return note_path

    @staticmethod
    def _render_body(
        sync: Synchronicity,
        frag_a: Fragment,
        frag_b: Fragment,
    ) -> str:
        """Render the markdown body for a synchronicity note.

        Args:
            sync: The synchronicity being documented.
            frag_a: Earlier fragment in the pair.
            frag_b: Later fragment in the pair.

        Returns:
            A markdown string with fragment excerpts, numeric details,
            the reflection prompt, and the ``#synchronicity`` tag.
        """
        # FEAT-031: render the authored-date precedence so the body
        # answers "when was this written?" rather than "when did Creek
        # see it?".
        date_a = effective_authored_at(frag_a).date().isoformat()
        date_b = effective_authored_at(frag_b).date().isoformat()
        lines = [
            "## Fragment excerpts",
            "",
            f"- **{frag_a.source.platform}** ({date_a}): "
            f"[[{frag_a.id}|{link_safe_name(frag_a.title)}]]",
            f"- **{frag_b.source.platform}** ({date_b}): "
            f"[[{frag_b.id}|{link_safe_name(frag_b.title)}]]",
            "",
            "## Details",
            "",
            f"- Similarity: {sync.similarity:.4f}",
            f"- Time gap: {sync.time_gap_days} days",
            "",
            "## What they share",
            "",
            sync.meaning or "A model judged these a meaningful coincidence.",
            "",
            "## Reflection prompt",
            "",
            _REFLECTION_PROMPT,
            "",
            "#synchronicity",
        ]
        return "\n".join(lines)


def generate_synchronicities(
    vault_path: Path,
    embeddings_config: EmbeddingsConfig,
    *,
    judge: LiminalJudge | None = None,
    override: PrivacyTierOverride = PrivacyTierOverride.ALL,
    embedder: TextEmbedder | None = None,
) -> list[Path]:
    """Write a note for each close cross-source pair a model calls a coincidence.

    The runnable wiring for ``creek report --type synchronicity`` (#711): loads
    the vault's fragments and their cached embeddings, computes resonance pairs
    via :class:`~creek.link.embeddings.EmbeddingLinker`, keeps the pairs
    :class:`SynchronicityDetector` qualifies, and asks *judge* which of them are
    meaningful coincidences (#2238). One note per coincidence is written into
    ``10-Liminal/Synchronicities/``, carrying the model's one-sentence meaning.

    **Either recipe during a refill (#2312).** The cache is read with no
    freshness check, so while the link pass replaces title vectors with
    title-and-body ones the pairs are drawn from a mix of both. They share one
    vector space, so the mix costs quality and nothing else, and the pass
    leaves a single recipe once it has caught up.

    **Idempotent**: a fragment pair already captured by an existing note is
    neither sent again nor rewritten — necessary because
    :attr:`Synchronicity.id` is a fresh ``uuid`` per record, so the filename
    alone is not stable across runs. A pair the model declined is not
    recorded, so a later run asks again.

    Args:
        vault_path: Root of the Obsidian vault.
        embeddings_config: Embeddings config (model + cache) used to load the
            per-vault vector cache.
        judge: The model, or ``None`` for none.
        override: The caller's tier ceiling (#2241). A fragment takes part
            only when :func:`~creek.classify.privacy_filter.within_ceiling`
            admits its raw front matter, and only an admitted fragment's
            cached vector is paired, so an above-ceiling fragment is never
            shown to *judge* nor recorded in a note.
        embedder: The route whose cached vectors are read (#2633), or ``None``
            for the local model's. It names a vector space here; nothing is
            embedded on it.

    Returns:
        Paths of the synchronicity notes written this run (empty when none).

    Raises:
        SynchronicityEmbeddingsUnavailableError: When there are two or more
            fragments and none has a cached vector: nothing was compared, and
            an empty result would read as "no coincidence".
        LiminalJudgmentRefusedError: When candidates await judgment and there
            is no model, no route may see one, or a call failed or came back
            unusable. Nothing is written.
    """
    from creek.link.embeddings import EmbeddingLinker, embeddings_cache_path

    passages = _admitted_passages(vault_path, override)
    fragments = {fid: passage.fragment for fid, passage in passages.items()}
    linker = EmbeddingLinker(embeddings_config, embedder=embedder)
    cache = linker.load_cache(embeddings_cache_path(vault_path))
    # Only an admitted fragment's vector is paired (#2241).
    embeddings = {
        fid: cached.vector for fid, cached in cache.items() if fid in fragments
    }
    if len(fragments) >= _PAIR_SIZE and not embeddings:
        raise SynchronicityEmbeddingsUnavailableError
    resonances = linker.find_resonances(embeddings, fragments)
    detector = SynchronicityDetector()
    already = _existing_synchronicity_pairs(vault_path)
    candidates = [
        sync
        for sync in detector.detect_synchronicities(resonances, fragments)
        if frozenset({sync.fragment_a_id, sync.fragment_b_id}) not in already
    ]
    written: list[Path] = []
    for sync in _judged(candidates, passages, judge):
        pair = frozenset({sync.fragment_a_id, sync.fragment_b_id})
        if pair in already:
            continue
        written.append(detector.create_synchronicity_note(sync, fragments, vault_path))
        already.add(pair)
    return written


def _admitted_passages(
    vault_path: Path, override: PrivacyTierOverride
) -> dict[str, Passage]:
    """Load each fragment *override* admits, carrying its raw tier.

    The model reader defaults a missing ``privacy_tier:`` to ``unclassified``;
    each passage here may reach a model, so it carries the tier
    :func:`~creek.classify.privacy_filter.raw_privacy_tier` reads:
    ``personal`` for a fragment that names none (ADR-0021).

    Args:
        vault_path: Root of the Obsidian vault.
        override: The caller's tier ceiling (#2241).

    Returns:
        Fragment id to passage, for the admitted fragments only.
    """
    from creek.vault.reader import iter_vault_fragments

    return {
        fragment.id: Passage(
            fragment=fragment.model_copy(
                update={"privacy_tier": raw_privacy_tier(raw)},
            ),
            body=body,
        )
        for _path, fragment, body, raw in iter_vault_fragments(
            vault_path / "01-Fragments",
        )
        if within_ceiling(raw, override)
    }


def _judged(
    candidates: list[Synchronicity],
    passages: dict[str, Passage],
    judge: LiminalJudge | None,
) -> list[Synchronicity]:
    """Return the *candidates* the model calls meaningful coincidences.

    Args:
        candidates: The pairs the detector qualified, not yet recorded.
        passages: Fragment id to its passage (raw tier, body).
        judge: The model, or ``None``.

    Returns:
        Each coincidence, carrying the model's meaning and name, in
        candidate order.

    Raises:
        LiminalJudgmentRefusedError: When there are candidates and no model,
            or the judgment was refused.
    """
    if not candidates:
        return []
    if judge is None:
        raise LiminalJudgmentRefusedError(unavailable=True)
    by_pair = {(sync.fragment_a_id, sync.fragment_b_id): sync for sync in candidates}
    verdicts = judge.coincidences(
        [
            (passages[sync.fragment_a_id], passages[sync.fragment_b_id])
            for sync in candidates
        ]
    )
    return [_with_verdict(by_pair, verdict) for verdict in verdicts]


def _with_verdict(
    by_pair: dict[tuple[str, str], Synchronicity], verdict: Verdict
) -> Synchronicity:
    """Return the candidate *verdict* names, carrying the model's meaning.

    Args:
        by_pair: Candidates keyed by their ``(earlier, later)`` ids.
        verdict: One of the model's yeses.

    Returns:
        The synchronicity, with :attr:`Synchronicity.meaning` and
        :attr:`Synchronicity.judged_by` set.
    """
    sync = by_pair[(verdict.fragment_ids[0], verdict.fragment_ids[1])]
    return sync.model_copy(
        update={"meaning": verdict.reason, "judged_by": verdict.model}
    )


def _existing_synchronicity_pairs(vault_path: Path) -> set[frozenset[str]]:
    """Return the fragment pairs already captured by synchronicity notes.

    Reads each note's ``fragments: ["[[a]]", "[[b]]"]`` frontmatter so a re-run
    can skip pairs already written — the idempotency key, since the note's
    ``sync-<uuid>`` filename is not stable across runs. That key has to hold
    over an operator-editable folder: Obsidian, a text editor and ``creek
    save`` all write into ``10-Liminal/Synchronicities/``, so this scan meets
    YAML nobody validated on most runs.

    The header-only reader yields an empty mapping for an unreadable file,
    malformed YAML, a header past its size caps, or a header that is not a
    mapping. Such a note therefore costs itself its dedup entry and nothing
    else — the run still writes the notes the vault has earned.

    :func:`creek.vault.links.read_header_meta` is used **instead of**
    ``frontmatter.load*`` because that API ends in ``Post(content, handler,
    **metadata)``: a non-string YAML key (``2024-01-01:``) makes the splat
    raise ``TypeError: keywords must be strings``, past any ``(OSError,
    ValueError, yaml.YAMLError)`` guard. The crash is **structurally
    impossible rather than caught**, which is why a genuine ``TypeError``
    out of the extraction loop below still propagates (#1416).

    Three consequences are deliberate. The header must open with ``---`` on
    line 1, where ``frontmatter.loads`` tolerated leading whitespace; the
    200-line / 64KB header caps apply; and a note carrying a stray non-string
    key is **tolerated rather than rejected**. Rejecting it — the other
    obvious reading of #1416 — would discard a pair this folder really does
    record, and the scan would then re-write a duplicate note for it on every
    subsequent run.

    Args:
        vault_path: Root of the Obsidian vault.

    Returns:
        One frozen pair per note recording a two-element ``fragments`` list;
        notes recording none contribute nothing.
    """
    pairs: set[frozenset[str]] = set()
    sync_dir = vault_path.joinpath(*_SYNCHRONICITY_SUBPATH)
    if not sync_dir.is_dir():
        return pairs
    for note in sync_dir.glob("*.md"):
        raw = read_header_meta(note).get("fragments")
        if not isinstance(raw, list) or len(raw) < _PAIR_SIZE:
            continue
        ids = [re.sub(r"[\[\]]", "", str(item)).strip() for item in raw[:_PAIR_SIZE]]
        pairs.add(frozenset(ids))
    return pairs
