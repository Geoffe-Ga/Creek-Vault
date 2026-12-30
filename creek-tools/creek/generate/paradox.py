"""Paradox Preservation — contradictions a model found, never resolved.

Implements Section 10.2 of the Creek Ontology: when contradictory stances
across fragments from the same person are found, the system does *not*
resolve the contradiction. A note is written to ``10-Liminal/Paradoxes/``
that links both fragments, states the tension in neutral language, and
offers a reflection prompt.

Since #2160 (epic #2155) the finding is a model's: candidate pairs are the
fragments whose cached embeddings lie close together, and a model reads each
pair and says whether they contradict, in its own one neutral sentence. The
four rules that used to stand in for that judgment (opposite phase, opposite
confidence on a shared thread, medicine-versus-toxic dosage, a title
contradiction keyword) are deleted. With no cached vectors, or no model, the
report refuses (:class:`ParadoxEmbeddingsUnavailableError`,
:class:`~creek.generate.liminal_judge.LiminalJudgmentRefusedError`).

Each paradox links exactly two fragments and records the more sensitive of
their two tiers as its own ``privacy_tier`` (#1506).
"""

from __future__ import annotations

import itertools
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING

import frontmatter

from creek._fsio import atomic_write_text
from creek.classify.privacy_filter import (
    PrivacyTierOverride,
    raw_privacy_tier,
    within_ceiling,
)
from creek.generate.decisions import soften_directives
from creek.generate.liminal_judge import LiminalJudgmentRefusedError, Passage
from creek.generate.note_links import open_note_links
from creek.link.neighbours import cosine_neighbours
from creek.models import PrivacyTier
from creek.opening_words import cut_on_a_word, opening_words
from creek.own_words import is_owners_own
from creek.vault.links import read_header_meta

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from creek.config import EmbeddingsConfig
    from creek.generate.liminal_judge import LiminalJudge
    from creek.link.embeddings import TextEmbedder
    from creek.models import Fragment

logger = logging.getLogger(__name__)


REFLECTION_PROMPT: str = (
    "These fragments hold tension with each other. "
    "What truth lives in the space between them?"
)
"""The reflection prompt appended to every paradox note.

Invites integration by sitting with the tension rather than resolving it.
"""


_DEFAULT_SIMILARITY_THRESHOLD: float = 0.7
"""Minimum cosine similarity for two fragments to be judged as a pair."""


_FALLBACK_TENSION: str = "These pieces of your writing pull in different directions."
"""What a note says when the model judged a contradiction but named none."""


_TIERS_BY_RANK: tuple[str, ...] = (
    PrivacyTier.OPEN.value,
    PrivacyTier.UNCLASSIFIED.value,
    PrivacyTier.PERSONAL.value,
    PrivacyTier.INTIMATE.value,
)
"""Tiers from least to most sensitive; ``unclassified`` ranks below ``personal``."""

_TIER_RANK: dict[str, int] = {tier: rank for rank, tier in enumerate(_TIERS_BY_RANK)}
"""Each tier's sensitivity rank."""

_INTIMATE_RANK: int = _TIER_RANK[PrivacyTier.INTIMATE.value]
"""The rank an unrecognised tier takes: fail closed."""


_EXCERPT_MAX_CHARS: int = 280
"""Maximum excerpt length written into a paradox note."""


_FILENAME_SANITIZER = re.compile(r"[^\w\-]+")


_PARADOX_SUBPATH: tuple[str, str] = ("10-Liminal", "Paradoxes")
"""Vault-relative folder paradox notes are written to and read back from."""


_REDACTED_LINE: str = "[Tier-redacted: kept with the intimate stub]"
"""What an ``intimate`` note says where an excerpt or the tension would stand."""


_PAIR_SIZE: int = 2
"""Fragments per paradox — the arity both the filename and the pair key use."""


_WIKILINK_BRACKETS = re.compile(r"[\[\]]")
"""Strips ``[[…]]`` from a frontmatter fragment reference.

:meth:`ParadoxDetector.create_paradox_note` writes bare ids, but the sibling
Synchronicity notes write wikilinks and an operator may normalise a paradox
note by hand. Stripping costs nothing and makes the pair key tolerant of both,
exactly as ``synchronicity._existing_synchronicity_pairs`` is.
"""


_DUPLICATE_SAMPLE: int = 3
"""How many redundant note paths the pre-#1320 advisory names before stopping."""


_DUPLICATE_WARNING_TEMPLATE: str = (
    "This vault holds {count} paradox notes recording only {pairs} distinct "
    "fragment pair(s). Before #1320 the note filename embedded the detection "
    "date, so every re-run on a new calendar day wrote a fresh copy of an "
    "unchanged paradox. This run wrote no further copy. The redundant notes "
    "are left exactly where they are: {sample}. Nothing is deleted "
    "automatically — open them in your vault and keep whichever one carries "
    "the reflection you wrote. Any [[wikilink]] pointing at one of them keeps "
    "resolving until you act."
)
"""Advisory for a vault still holding pre-#1320 per-calendar-day copies.

Names paths and nothing else. A paradox note's excerpts are fragment prose and
its tags can be intimate-derived, so neither belongs in a console line (#1404);
the filename is already on disk and already surfaced by the state report's
Liminal Watch, so naming it discloses nothing new.
"""


def _fragment_frequencies(fragment: Fragment) -> set[str]:
    """Collect all classified frequency codes from a fragment.

    Args:
        fragment: The fragment whose frequency set to extract.

    Returns:
        Set of frequency code strings (``"F1"``, ``"F2"``, ...), excluding
        ``unclassified``.
    """
    freqs: set[str] = set()
    primary = str(fragment.frequency.primary)
    if primary and primary != "unclassified":
        freqs.add(primary)
    for sec in fragment.frequency.secondary:
        sec_str = str(sec)
        if sec_str and sec_str != "unclassified":
            freqs.add(sec_str)
    return freqs


def _excerpt(passage: Passage) -> str:
    """Return a passage's first words, or its title when it has none.

    Args:
        passage: The passage to excerpt.

    Returns:
        A single-line excerpt string.
    """
    return opening_words(passage.body, _EXCERPT_MAX_CHARS) or cut_on_a_word(
        " ".join(passage.fragment.title.split()), _EXCERPT_MAX_CHARS
    )


def _sensitive_tier(a: Fragment, b: Fragment) -> str:
    """Return the more sensitive of two fragments' tiers (#1506).

    A tier nobody can read ranks ``intimate``, so the note never declares
    itself less sensitive than its sources. A fragment whose file names no tier
    arrives here as ``personal`` (:func:`_tier_from_front_matter`, ADR-0021).

    Args:
        a: First fragment.
        b: Second fragment.

    Returns:
        The tier value the paradox note carries.
    """
    ranks = [_TIER_RANK.get(str(f.privacy_tier), _INTIMATE_RANK) for f in (a, b)]
    return _TIERS_BY_RANK[max(ranks)]


class ParadoxEmbeddingsUnavailableError(RuntimeError):
    """No fragment has a cached embedding, so no candidate pair exists (#2160)."""


PARADOX_EMBEDDINGS_UNAVAILABLE_REASON: str = (
    "no embeddings cached; run `creek link --method embeddings` first"
)
"""Why a paradox report refused for want of vectors. Fixed text."""


@dataclass
class Paradox:
    """A contradiction a model found between two fragments.

    Attributes:
        fragment_ids: IDs of the two fragments the paradox links.
        tension: The model's own neutral one-sentence description.
        judged_by: The model identifier that judged it.
        privacy_tier: The more sensitive of the two fragments' tiers (#1506).
        frequencies: Frequency codes shared by the fragments, used as
            additional tags on the paradox note.
        excerpts: Short excerpts (one per fragment, matching
            :attr:`fragment_ids` order).
        detected_date: The date the paradox was recorded. A record, not an
            identity: the pair in :attr:`fragment_ids` is what
            :func:`generate_paradoxes` keys on (#1320).
        similarity: Cosine similarity of the pair's embeddings. Stored for
            diagnostics; never surfaced to the human.
    """

    fragment_ids: list[str]
    tension: str
    judged_by: str = ""
    privacy_tier: str = PrivacyTier.INTIMATE.value
    frequencies: list[str] = field(default_factory=list)
    excerpts: list[str] = field(default_factory=list)
    detected_date: date = field(default_factory=date.today)
    similarity: float = 0.0


class ParadoxDetector:
    """Find candidate pairs by embedding similarity; have a model judge them.

    Attributes:
        similarity_threshold: Minimum cosine similarity for two fragments to
            be shown to the model as a candidate pair.
    """

    def __init__(
        self,
        similarity_threshold: float = _DEFAULT_SIMILARITY_THRESHOLD,
    ) -> None:
        """Initialise the detector.

        Args:
            similarity_threshold: Minimum cosine similarity for a candidate.
        """
        self.similarity_threshold = similarity_threshold

    def candidate_pairs(
        self,
        passages: Sequence[Passage],
        embeddings: Mapping[str, list[float]],
        *,
        cross_level: bool = False,
    ) -> list[tuple[Passage, Passage, float]]:
        """Return the pairs whose embeddings lie within the threshold.

        Only embedded fragments participate. Pairs at different structural
        levels are skipped unless *cross_level* (FEAT-025): a paragraph that
        contradicts the section enclosing it is rhetorical structure.

        Args:
            passages: Fragments with their bodies.
            embeddings: Fragment id to vector.
            cross_level: Whether to keep cross-level pairs.

        Returns:
            ``(a, b, similarity)`` per candidate, ascending by index.
        """
        indexed = [p for p in passages if p.fragment.id in embeddings]
        if len(indexed) < _PAIR_SIZE:
            return []
        vectors = [embeddings[p.fragment.id] for p in indexed]
        pairs = _neighbour_pairs(
            indexed, vectors, cosine_neighbours(vectors, self.similarity_threshold)
        )
        return [pair for pair in pairs if cross_level or _same_level(pair[0], pair[1])]

    def detect_paradoxes(
        self,
        passages: Sequence[Passage],
        *,
        embeddings: Mapping[str, list[float]],
        judge: LiminalJudge,
        cross_level: bool = False,
    ) -> list[Paradox]:
        """Ask *judge* which candidate pairs contradict.

        Args:
            passages: Fragments with their bodies.
            embeddings: Fragment id to vector.
            judge: The model.
            cross_level: Whether to keep cross-level pairs (FEAT-025).

        Returns:
            One :class:`Paradox` per pair the model judged contradictory.

        Raises:
            LiminalJudgmentRefusedError: When no route may see a candidate,
                or a call failed or came back unusable.
        """
        return self.judge_pairs(
            self.candidate_pairs(passages, embeddings, cross_level=cross_level),
            judge,
        )

    @staticmethod
    def judge_pairs(
        candidates: Sequence[tuple[Passage, Passage, float]],
        judge: LiminalJudge,
    ) -> list[Paradox]:
        """Ask *judge* which of *candidates* contradict.

        Args:
            candidates: ``(a, b, similarity)`` pairs.
            judge: The model.

        Returns:
            One :class:`Paradox` per pair the model judged contradictory.

        Raises:
            LiminalJudgmentRefusedError: When no route may see a candidate,
                or a call failed or came back unusable.
        """
        by_pair = {
            (a.fragment.id, b.fragment.id): (a, b, similarity)
            for a, b, similarity in candidates
        }
        verdicts = judge.contradictions([(a, b) for a, b, _ in candidates])
        paradoxes: list[Paradox] = []
        for verdict in verdicts:
            first, second, similarity = by_pair[
                (verdict.fragment_ids[0], verdict.fragment_ids[1])
            ]
            a, b = first.fragment, second.fragment
            paradoxes.append(
                Paradox(
                    fragment_ids=[a.id, b.id],
                    tension=verdict.reason or _FALLBACK_TENSION,
                    judged_by=verdict.model,
                    privacy_tier=_sensitive_tier(a, b),
                    frequencies=sorted(
                        _fragment_frequencies(a) & _fragment_frequencies(b)
                    ),
                    excerpts=[_excerpt(first), _excerpt(second)],
                    similarity=similarity,
                )
            )
        return paradoxes

    def create_paradox_note(self, paradox: Paradox, vault_path: Path) -> Path:
        """Write a paradox to ``<vault>/10-Liminal/Paradoxes/`` as Markdown.

        The note carries ``type: paradox``, the linked fragment IDs, the
        overlapping frequencies, the detected date, the model that judged it
        and the pair's more sensitive ``privacy_tier`` (#1506); its body links
        each fragment with its excerpt, states the model's tension (through
        the Section 12.4 guard :func:`soften_directives`, as a decision's
        reason is, #2237) and the :data:`REFLECTION_PROMPT`.

        **An ``intimate`` pair's words are diverted (#1506).** The excerpts and
        the tension go to a stub of the same name in the gitignored
        ``10-Liminal/Compost/intimate-stubs/``, where ``creek save`` puts an
        intimate body, and the note keeps the links, the prompt and
        ``saved_from.intimate_body_pointer``. The stub is written first, so a
        failure leaves no note pointing at a stub that never existed.

        **This method clobbers.** The path embeds ``paradox.detected_date``,
        so it is stable for one :class:`Paradox` value only. Idempotency
        across runs belongs to :func:`generate_paradoxes` (#1320).

        Args:
            paradox: The paradox to record.
            vault_path: Path to the root of the Obsidian vault.

        Returns:
            The path to the written markdown note.
        """
        target_dir = vault_path.joinpath(*_PARADOX_SUBPATH)
        target_dir.mkdir(parents=True, exist_ok=True)
        tags = ["paradox", *(freq.lower() for freq in paradox.frequencies)]
        name = self._filename(paradox)
        redacted = paradox.privacy_tier == PrivacyTier.INTIMATE.value
        post = frontmatter.Post(
            content=self._render_body(paradox, redacted=redacted),
            type="paradox",
            fragments=paradox.fragment_ids.copy(),
            frequencies=paradox.frequencies.copy(),
            detected_date=paradox.detected_date.isoformat(),
            detection_method="model",
            judged_by=paradox.judged_by,
            privacy_tier=paradox.privacy_tier,
            tags=tags,
        )
        if redacted:
            pointer = self._write_stub(paradox, vault_path, name)
            post["saved_from"] = {"intimate_body_pointer": pointer}
        note_path = target_dir / name
        post.content = open_note_links(post.content, vault_path)
        note_path.write_text(frontmatter.dumps(post), encoding="utf-8")
        return note_path

    def _write_stub(self, paradox: Paradox, vault_path: Path, name: str) -> str:
        """Write an intimate paradox's full body to the gitignored stub folder.

        Args:
            paradox: The paradox to record.
            vault_path: Path to the root of the Obsidian vault.
            name: The note's filename, which the stub shares.

        Returns:
            The stub's vault-relative path, for the note to point at.
        """
        from creek.save._constants import INTIMATE_STUB_RELPATH

        relpath = INTIMATE_STUB_RELPATH / name
        stub = frontmatter.Post(
            content=self._render_body(paradox, redacted=False),
            type="intimate-stub",
            fragments=paradox.fragment_ids.copy(),
            privacy_tier=PrivacyTier.INTIMATE.value,
        )
        stub.content = open_note_links(stub.content, vault_path)
        (vault_path / relpath).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(vault_path / relpath, frontmatter.dumps(stub))
        return relpath.as_posix()

    @staticmethod
    def _render_body(paradox: Paradox, *, redacted: bool) -> str:
        """Render the Markdown body for a paradox note.

        Args:
            paradox: The paradox to record.
            redacted: Whether to leave out what is written from the fragments:
                the excerpts and the tension.

        Returns:
            The body.
        """
        tension = _REDACTED_LINE if redacted else soften_directives(paradox.tension)
        lines: list[str] = []
        for idx, (fid, excerpt) in enumerate(
            zip(paradox.fragment_ids, paradox.excerpts, strict=False),
            start=1,
        ):
            shown = _REDACTED_LINE if redacted else excerpt
            lines.extend((f"## Fragment {idx}: [[{fid}]]", "", f"> {shown}", ""))
        lines.extend(
            (
                "## Observed Tension",
                "",
                tension,
                "",
                "## Reflection Prompt",
                "",
                REFLECTION_PROMPT,
            )
        )
        return "\n".join(lines)

    @staticmethod
    def _filename(paradox: Paradox) -> str:
        """Build the filename for a paradox note.

        Deterministic per :class:`Paradox` *value*, not per paradox: the
        ``detected_date`` prefix means the same contradiction detected on two
        days yields two names. The prefix is the operator-facing label the
        state report's Liminal Watch renders; :func:`generate_paradoxes`
        supplies the cross-run identity instead (#1320).
        """
        iso = paradox.detected_date.isoformat()
        stem = "-".join(paradox.fragment_ids[:_PAIR_SIZE]) or "paradox"
        sanitized = _FILENAME_SANITIZER.sub("-", stem).strip("-")
        return f"{iso}-{sanitized}.md"


def _neighbour_pairs(
    indexed: list[Passage], vectors: list[list[float]], neighbours: list[list[int]]
) -> list[tuple[Passage, Passage, float]]:
    """Return each neighbour pair once, ``i < j``, with its similarity."""
    return [
        (indexed[i], indexed[j], _cosine(vectors[i], vectors[j]))
        for i, others in enumerate(neighbours)
        for j in others
        if j > i
    ]


def _same_level(a: Passage, b: Passage) -> bool:
    """Whether two passages sit at the same structural level (FEAT-025)."""
    return str(a.fragment.level) == str(b.fragment.level)


def _cosine(a: list[float], b: list[float]) -> float:
    """Return the cosine similarity of two equal-length vectors (0 when degenerate)."""
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def _recorded_pair(note: Path) -> frozenset[str] | None:
    """Return the fragment pair a paradox note records, or ``None``.

    ``None`` covers three cases that must all be non-fatal, because
    ``10-Liminal/Paradoxes/`` is an operator-editable folder with a second
    producer: the file is unreadable, its YAML is malformed, or it carries no
    two-element ``fragments:`` list. The header is read with
    :func:`~creek.vault.links.read_header_meta`, which is where "unreadable"
    and "malformed" become an empty mapping. That reader is also splat-free,
    which the previous ``frontmatter.loads`` was not: a note carrying a
    non-string frontmatter key raised ``TypeError`` straight through this
    guard and aborted the detector (#1475). Only the ``fragments:`` key is
    ever consulted, so nothing is lost by not parsing the body.

    A missing two-element list is the common case — a
    ``creek save --target paradox`` note records its provenance under
    ``saved_from.contributing_fragments``, so it must never be mistaken for a
    detector-recorded pair and suppress a real paradox.

    Header-only reading carries the same three deliberate consequences #1416
    accepted and documents in full at
    :func:`creek.generate.synchronicity._existing_synchronicity_pairs`: the
    ``---`` fence must open line 1, the 200-line / 64 KB header caps apply, and
    a note carrying a stray non-string key is tolerated rather than rejected.

    Args:
        note: Path to a candidate markdown note.

    Returns:
        The recorded fragment pair, or ``None`` when the note records none.
    """
    raw = read_header_meta(note).get("fragments")
    if not isinstance(raw, list) or len(raw) < _PAIR_SIZE:
        return None
    return frozenset(
        _WIKILINK_BRACKETS.sub("", str(item)).strip() for item in raw[:_PAIR_SIZE]
    )


def _paradox_notes_by_pair(vault_path: Path) -> dict[frozenset[str], list[Path]]:
    """Map every already-recorded fragment pair to the notes recording it.

    One pass over ``10-Liminal/Paradoxes/``, serving both jobs that need it:
    the idempotency key for this run, and the census of pre-#1320 duplicates.
    The pair — not the filename — is the identity, which is what makes the
    scan see a note written on any earlier date.

    Args:
        vault_path: Root of the Obsidian vault.

    Returns:
        Recorded pair to the notes recording it, in sorted filename order.
        Empty when the folder does not exist.
    """
    by_pair: dict[frozenset[str], list[Path]] = {}
    folder = vault_path.joinpath(*_PARADOX_SUBPATH)
    if not folder.is_dir():
        return by_pair
    for note in sorted(folder.glob("*.md")):
        pair = _recorded_pair(note)
        if pair is not None:
            by_pair.setdefault(pair, []).append(note)
    return by_pair


def _advisory_for(
    vault_path: Path,
    by_pair: dict[frozenset[str], list[Path]],
) -> str | None:
    """Render the pre-#1320 duplicate advisory from an already-read census.

    Args:
        vault_path: Root of the Obsidian vault, used to relativise paths.
        by_pair: Output of :func:`_paradox_notes_by_pair`.

    Returns:
        The advisory text, or ``None`` when no pair is recorded twice.
    """
    duplicated = {pair: notes for pair, notes in by_pair.items() if len(notes) > 1}
    if not duplicated:
        return None
    notes = sorted(itertools.chain.from_iterable(duplicated.values()))
    sample = ", ".join(
        str(note.relative_to(vault_path)) for note in notes[:_DUPLICATE_SAMPLE]
    )
    if len(notes) > _DUPLICATE_SAMPLE:
        sample = f"{sample}, …"
    return _DUPLICATE_WARNING_TEMPLATE.format(
        count=len(notes),
        pairs=len(duplicated),
        sample=sample,
    )


def recorded_paradox_pairs(vault_path: Path) -> list[tuple[str, str]]:
    """Return every fragment pair a paradox note on disk records, sorted.

    Header-only, through the same reader :func:`generate_paradoxes` keys its
    idempotency on, so the lint check and the report agree about what is
    recorded.

    Args:
        vault_path: Root of the Obsidian vault.

    Returns:
        One ``(id, id)`` pair per distinct recorded pair, each sorted.
    """
    ordered = (sorted(pair) for pair in _paradox_notes_by_pair(vault_path))
    return sorted((ids[0], ids[1]) for ids in ordered if len(ids) == _PAIR_SIZE)


def duplicate_paradox_warning(vault_path: Path) -> str | None:
    """Return the pre-#1320 duplicate-note advisory, or ``None`` (#1320).

    Before #1320 a paradox note's identity lived only in its date-stamped
    filename, so every run on a new calendar day wrote another copy of an
    unchanged paradox. Fixing the generator stops the growth; it cannot undo
    what is already on disk, and an operator who ran weekly for a year has ~52
    copies of every paradox — one of which may carry the reflection they wrote
    under :data:`REFLECTION_PROMPT`.

    **Detected, reported, and left alone**, the answer #1304, #1305 and #1329
    each gave the same shape of problem. Which copy to keep is a judgement
    about the operator's own writing, and a generator does not get to make it
    on a heuristic. The advisory is self-clearing: once the strays are gone,
    the scan finds one note per pair and the run goes quiet. It is silent on a
    fresh vault and on a vault that has only ever been generated once.

    This is the read-only entry point — ask a vault whether it is affected
    without writing to it. :func:`generate_paradoxes` renders the same advisory
    from the folder scan it has already done, rather than calling this and
    reading the folder a second time; both go through one formatter, so the
    two can not drift.

    Args:
        vault_path: Root of the Obsidian vault.

    Returns:
        The advisory text, or ``None`` when every pair is recorded once.
    """
    return _advisory_for(vault_path, _paradox_notes_by_pair(vault_path))


def generate_paradoxes(
    vault_path: Path,
    embeddings_config: EmbeddingsConfig,
    *,
    judge: LiminalJudge | None = None,
    cross_level: bool = False,
    on_warning: Callable[[str], None] | None = None,
    override: PrivacyTierOverride = PrivacyTierOverride.ALL,
    embedder: TextEmbedder | None = None,
) -> list[Path]:
    """Have a model judge close fragment pairs and write paradox notes (#711).

    The runnable wiring for ``creek report --type paradox``: loads the vault's
    fragments and their cached embeddings, takes the pairs whose vectors lie
    within :data:`_DEFAULT_SIMILARITY_THRESHOLD` as candidates, and asks
    *judge* which of them contradict (#2160). One note per contradiction is
    written into ``10-Liminal/Paradoxes/``. A pair already recorded is not
    sent again.

    **Either recipe during a refill (#2312).** The cache is read with no
    freshness check, so while the link pass replaces title vectors with
    title-and-body ones the pairs are drawn from a mix of both. They share one
    vector space, so the mix costs quality and nothing else, and the pass
    leaves a single recipe once it has caught up.

    **Idempotent**: a fragment pair already captured by an existing note is
    skipped, so re-running never duplicates and never rewrites — the key is
    the note's ``fragments:`` frontmatter, read back from the folder (#1320).
    Skipping rather than overwriting is also what preserves a reflection the
    operator wrote into an existing note.

    Only the owner's own words take part: a paradox says two things *they* hold
    to be true (#2554).

    Args:
        vault_path: Root of the Obsidian vault.
        embeddings_config: Embeddings config (model + cache) used to load the
            per-vault vector cache.
        judge: The model, or ``None`` for none.
        cross_level: FEAT-025's ``lint.paradox_cross_level``: whether pairs at
            different structural levels are candidates.
        on_warning: Called with each operator advisory at the moment it is
            detected — today only :func:`duplicate_paradox_warning`'s.
        override: The caller's tier ceiling (#2241). A fragment takes part
            only when :func:`~creek.classify.privacy_filter.within_ceiling`
            admits its raw front matter, so an above-ceiling body is never
            shown to *judge* nor recorded in a note. ``ALL``, the default, is
            what ``creek report`` without ``--include-tier`` runs under.
        embedder: The route whose cached vectors are read (#2633), or ``None``
            for the local model's. It names a vector space here; nothing is
            embedded on it.

    Returns:
        Paths of the paradox notes written this run. Empty when no pair was
        judged a contradiction *or* every one found is already recorded.

    Raises:
        ParadoxEmbeddingsUnavailableError: When the vault has fragments and
            none has a cached vector: there is no candidate to judge, and an
            empty result would read as "no paradox". Nothing is written.
        LiminalJudgmentRefusedError: When candidates await judgment and there
            is no model, no route may see one, or a call failed.
    """
    from creek.link.embeddings import EmbeddingLinker, embeddings_cache_path
    from creek.vault.reader import iter_vault_fragments

    passages = [
        Passage(fragment=_tier_from_front_matter(fragment, raw), body=body)
        for _path, fragment, body, raw in iter_vault_fragments(
            vault_path / "01-Fragments",
        )
        if within_ceiling(raw, override) and is_owners_own(fragment)
    ]
    cache = EmbeddingLinker(embeddings_config, embedder=embedder).load_cache(
        embeddings_cache_path(vault_path),
    )
    embeddings = {fid: cached.vector for fid, cached in cache.items()}
    _require_vectors(passages, embeddings)
    detector = ParadoxDetector()
    already = _paradox_notes_by_pair(vault_path)
    _warn(_advisory_for(vault_path, already), on_warning)
    candidates = [
        candidate
        for candidate in detector.candidate_pairs(
            passages, embeddings, cross_level=cross_level
        )
        if frozenset({candidate[0].fragment.id, candidate[1].fragment.id})
        not in already
    ]
    written: list[Path] = []
    for paradox in _judged(detector, candidates, judge):
        pair = frozenset(paradox.fragment_ids[:_PAIR_SIZE])
        if pair in already:
            continue
        note = detector.create_paradox_note(paradox, vault_path)
        written.append(note)
        already[pair] = [note]
    return written


def _judged(
    detector: ParadoxDetector,
    candidates: list[tuple[Passage, Passage, float]],
    judge: LiminalJudge | None,
) -> list[Paradox]:
    """Ask *judge* about *candidates*; refuse when there are some and no judge.

    Args:
        detector: The detector.
        candidates: The unrecorded candidate pairs.
        judge: The model, or ``None``.

    Returns:
        The model's paradoxes; empty when there was nothing to ask.

    Raises:
        LiminalJudgmentRefusedError: When there are candidates and no model,
            or the model refused.
    """
    if not candidates:
        return []
    if judge is None:
        raise LiminalJudgmentRefusedError(unavailable=True)
    return detector.judge_pairs(candidates, judge)


def _require_vectors(
    passages: Sequence[Passage], embeddings: Mapping[str, list[float]]
) -> None:
    """Refuse a vault with fragments to pair and no cached vector at all.

    Args:
        passages: The vault's fragments.
        embeddings: Fragment id to cached vector.

    Raises:
        ParadoxEmbeddingsUnavailableError: When there are two or more
            fragments and none has a vector.
    """
    if len(passages) >= _PAIR_SIZE and not any(
        p.fragment.id in embeddings for p in passages
    ):
        raise ParadoxEmbeddingsUnavailableError(PARADOX_EMBEDDINGS_UNAVAILABLE_REASON)


def _warn(advisory: str | None, on_warning: Callable[[str], None] | None) -> None:
    """Log an advisory and hand it to the caller in the same breath.

    The single way an advisory leaves this module. Logging without notifying
    *on_warning* is how it becomes invisible to an operator at a terminal, so
    the two are not separable here — the funnel is lifted verbatim from
    ``creek.ingest.pipeline.run_ingest``'s (#1329).

    Args:
        advisory: The advisory text, or ``None`` for nothing to report.
        on_warning: Optional consumer, typically the CLI's console printer.
    """
    if advisory is None:
        return
    logger.warning("%s", advisory)
    if on_warning is not None:
        on_warning(advisory)


def _tier_from_front_matter(fragment: Fragment, raw: Mapping[str, object]) -> Fragment:
    """Return *fragment* carrying the tier its raw front matter states.

    The model reader defaults a missing ``privacy_tier:`` to ``unclassified``,
    which hides that the file named none. Each body here may go to a model, so
    the route gate sees the tier
    :func:`~creek.classify.privacy_filter.raw_privacy_tier` reads, the same
    screen decisions applies (#1431): ``personal`` for a fragment that names
    none (ADR-0021). The note written for a pair then carries that tier too.

    Args:
        fragment: The fragment as the vault reader validated it.
        raw: Its raw front matter.

    Returns:
        The fragment with its tier taken from *raw*.
    """
    return fragment.model_copy(update={"privacy_tier": raw_privacy_tier(raw)})
