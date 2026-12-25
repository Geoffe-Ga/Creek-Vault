"""Lexicon generation — coined terms, metaphors, phrases, borrowings.

Implements Section 11.3 of the Creek Ontology: build a living glossary
under ``07-Voice/Lexicon/`` containing four cross-linked inventories:

* **Coined terms**, **recurring metaphors** and **borrowed terms** are the
  model's judgment (#2161, epic #2155): :meth:`VoiceJudge.extract
  <creek.generate.voice_judge.VoiceJudge.extract>` reads the voice corpus and
  names them, each with sentences it quotes from the writer's own notes, and
  every quotation is checked verbatim against the note it cites. The
  tradition glossaries, coinage-by-absence-from-a-word-list and keyword
  metaphor families that used to stand in for that judgment are deleted.
* **Distinctive phrases** stay a count: n-grams (2- to 4-word windows by
  default) the corpus repeats at least
  :attr:`LexiconGenerator.min_phrase_occurrences` times.

With no model the lexicon refuses: nothing is written, and the surface says
so (:class:`~creek.generate.voice_judge.VoiceJudgmentRefusedError`).
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import frontmatter

from creek.classify.privacy_filter import PrivacyTierOverride
from creek.derivation import DERIVED_BY_KEY, DERIVED_BY_MODEL
from creek.generate.note_links import open_note_links
from creek.generate.voice_judge import VoiceJudgmentRefusedError

if TYPE_CHECKING:
    from pathlib import Path

    from creek.generate.voice import Exemplar
    from creek.generate.voice_judge import Usage, VoiceExtraction, VoiceJudge

# ---------------------------------------------------------------------------
# Module constants
# ---------------------------------------------------------------------------


_LEXICON_SUBPATH: tuple[str, str] = ("07-Voice", "Lexicon")
"""Vault subpath where the glossary and metaphor notes are persisted."""

_METAPHORS_SUBDIR: str = "Metaphors"
"""Subdirectory under ``07-Voice/Lexicon/`` for per-domain metaphor notes."""

_GLOSSARY_FILENAME: str = "glossary.md"
"""Filename for the master glossary note."""

_DEFAULT_MIN_PHRASE_OCCURRENCES: int = 2
"""Minimum occurrences for an n-gram to count as a distinctive phrase."""

_DEFAULT_TOP_PHRASES: int = 20
"""Upper bound on the number of distinctive phrases returned."""

_DEFAULT_NGRAM_RANGE: tuple[int, int] = (2, 4)
"""Inclusive ``(min_n, max_n)`` window for distinctive-phrase extraction."""

_WORD_RE: re.Pattern[str] = re.compile(r"[a-zA-Z]+")
"""Alphabetic token extractor; discards digits and symbols."""


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LexiconContext:
    """A single usage of a lexicon term, linked back to its fragment.

    Attributes:
        fragment_id: Identifier of the fragment where the usage occurs.
        sentence: The sentence the model quoted, verbatim from the fragment.
    """

    fragment_id: str
    sentence: str


@dataclass(frozen=True)
class CoinedTermEntry:
    """A word or phrase the model judged the writer's own coinage.

    Attributes:
        term: The coined term, lowercased.
        gloss: What the writer means by it, as the model read it.
        count: How many verified usages were found.
        contexts: The verified usages.
    """

    term: str
    gloss: str
    count: int
    contexts: tuple[LexiconContext, ...]


@dataclass(frozen=True)
class MetaphorInventory:
    """A metaphor family the model found, with fragment-linked usages.

    Attributes:
        domain: Metaphor domain slug (``"water"``, ``"craft"``, ...).
        keywords: The figurative expressions the model named.
        usages: Verified usages with fragment id and sentence.
    """

    domain: str
    keywords: tuple[str, ...]
    usages: tuple[LexiconContext, ...]


@dataclass(frozen=True)
class DistinctivePhraseEntry:
    """An n-gram the corpus repeats.

    Attributes:
        phrase: Lowercased whitespace-joined n-gram.
        count: Occurrences across all exemplars.
    """

    phrase: str
    count: int


@dataclass(frozen=True)
class BorrowedTermEntry:
    """A term the model judged borrowed from a named tradition.

    Attributes:
        term: The borrowed term, lowercased.
        tradition: The tradition the model named.
        count: How many verified usages were found.
        contexts: The verified usages, preserving the surrounding prose so
            the voice's particular spin is visible.
    """

    term: str
    tradition: str
    count: int
    contexts: tuple[LexiconContext, ...]


@dataclass(frozen=True)
class Lexicon:
    """The complete generated glossary for a voice.

    Attributes:
        coined_terms: Coinages with glosses and contexts.
        metaphors: Metaphor inventories, one per domain.
        distinctive_phrases: Recurring n-grams with counts.
        borrowed_terms: Terms borrowed from named traditions.
    """

    coined_terms: tuple[CoinedTermEntry, ...]
    metaphors: tuple[MetaphorInventory, ...]
    distinctive_phrases: tuple[DistinctivePhraseEntry, ...]
    borrowed_terms: tuple[BorrowedTermEntry, ...]


# ---------------------------------------------------------------------------
# Analysis helpers
# ---------------------------------------------------------------------------


def _tokenize_words(text: str) -> list[str]:
    """Return lowercase alphabetic tokens from *text*."""
    return [m.group(0).lower() for m in _WORD_RE.finditer(text)]


def _contexts(usages: tuple[Usage, ...]) -> tuple[LexiconContext, ...]:
    """Return the model's verified usages as lexicon contexts."""
    return tuple(
        LexiconContext(fragment_id=usage.fragment_id, sentence=usage.sentence)
        for usage in usages
    )


def _extract_ngrams(tokens: list[str], n: int) -> list[str]:
    """Return whitespace-joined ``n``-grams from *tokens*."""
    if n <= 0 or len(tokens) < n:
        return []
    return [" ".join(tokens[i : i + n]) for i in range(len(tokens) - n + 1)]


def _count_phrases(
    exemplars: list[Exemplar],
    ngram_range: tuple[int, int],
) -> Counter[str]:
    """Count all ``min_n``- through ``max_n``-word n-grams across exemplars."""
    min_n, max_n = ngram_range
    counts: Counter[str] = Counter()
    for exemplar in exemplars:
        tokens = _tokenize_words(exemplar.body)
        for n in range(min_n, max_n + 1):
            counts.update(_extract_ngrams(tokens, n))
    return counts


# ---------------------------------------------------------------------------
# Markdown rendering helpers
# ---------------------------------------------------------------------------


def _render_context_line(context: LexiconContext) -> str:
    """Render a bullet line linking back to the fragment."""
    return f"- [[{context.fragment_id}]] — {context.sentence}"


def _render_coined_terms(entries: tuple[CoinedTermEntry, ...]) -> list[str]:
    """Render the ``## Coined Terms`` section."""
    lines: list[str] = ["## Coined Terms", ""]
    if not entries:
        lines.extend(("_No coined terms found._", ""))
        return lines
    for entry in entries:
        lines.extend(
            (
                f"### {entry.term}",
                "",
                f"- **Gloss:** {entry.gloss}",
                f"- **Usage count:** {entry.count}",
                "- **Contexts:**",
            )
        )
        lines.extend(f"  {_render_context_line(c)}" for c in entry.contexts)
        lines.append("")
    return lines


def _render_metaphors(inventories: tuple[MetaphorInventory, ...]) -> list[str]:
    """Render the ``## Metaphor Families`` section."""
    lines: list[str] = ["## Metaphor Families", ""]
    if not inventories:
        lines.extend(("_No metaphor families found._", ""))
        return lines
    for inv in inventories:
        lines.extend(
            (
                f"### {inv.domain.title()}",
                "",
                f"- **Expressions:** {', '.join(inv.keywords)}",
                "- **Usages:**",
            )
        )
        lines.extend(f"  {_render_context_line(u)}" for u in inv.usages)
        lines.append("")
    return lines


def _render_phrases(entries: tuple[DistinctivePhraseEntry, ...]) -> list[str]:
    """Render the ``## Distinctive Phrases`` section."""
    lines: list[str] = ["## Distinctive Phrases", ""]
    if not entries:
        lines.extend(("_No distinctive phrases detected._", ""))
        return lines
    lines.extend(f"- `{entry.phrase}` ({entry.count})" for entry in entries)
    lines.append("")
    return lines


def _render_borrowed_terms(entries: tuple[BorrowedTermEntry, ...]) -> list[str]:
    """Render the ``## Borrowed Terms`` section."""
    lines: list[str] = ["## Borrowed Terms", ""]
    if not entries:
        lines.extend(("_No borrowed terms found._", ""))
        return lines
    for entry in entries:
        lines.extend(
            (
                f"### {entry.term} ({entry.tradition})",
                "",
                f"- **Tradition:** {entry.tradition}",
                f"- **Usage count:** {entry.count}",
                "- **Contexts:**",
            )
        )
        lines.extend(f"  {_render_context_line(c)}" for c in entry.contexts)
        lines.append("")
    return lines


def _render_metaphor_note(inv: MetaphorInventory) -> str:
    """Render a per-domain metaphor note body."""
    lines: list[str] = [
        f"# Metaphor Family: {inv.domain.title()}",
        "",
        f"**Expressions:** {', '.join(inv.keywords) if inv.keywords else '_none_'}",
        "",
        "## Usages",
        "",
    ]
    if not inv.usages:
        lines.append("_No recorded usages._")
    else:
        lines.extend(_render_context_line(u) for u in inv.usages)
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _validate_positive(name: str, value: int) -> None:
    """Raise ValueError if *value* is below 1."""
    if value < 1:
        msg = f"{name} must be >= 1, got {value}"
        raise ValueError(msg)


def _validate_ngram_range(ngram_range: tuple[int, int]) -> None:
    """Raise ValueError if ``(min_n, max_n)`` violates 1 ≤ min ≤ max."""
    min_n, max_n = ngram_range
    if min_n < 1 or max_n < 1 or min_n > max_n:
        msg = f"ngram_range must satisfy 1 <= min_n <= max_n, got {ngram_range}"
        raise ValueError(msg)


# ---------------------------------------------------------------------------
# LexiconGenerator
# ---------------------------------------------------------------------------


class LexiconGenerator:
    """Build and persist the Creek voice lexicon.

    Combines the model's :class:`~creek.generate.voice_judge.VoiceExtraction`
    with phrase counts over the exemplar bodies to produce a :class:`Lexicon`,
    and writes the glossary plus per-domain metaphor notes under
    ``07-Voice/Lexicon/``.

    Attributes:
        min_phrase_occurrences: Minimum occurrences for an n-gram to be
            recorded as a distinctive phrase.
        top_phrases: Upper bound on phrases returned.
        ngram_range: Inclusive ``(min_n, max_n)`` window used for
            distinctive-phrase extraction.
    """

    def __init__(
        self,
        *,
        min_phrase_occurrences: int = _DEFAULT_MIN_PHRASE_OCCURRENCES,
        top_phrases: int = _DEFAULT_TOP_PHRASES,
        ngram_range: tuple[int, int] = _DEFAULT_NGRAM_RANGE,
    ) -> None:
        """Initialise the generator.

        Args:
            min_phrase_occurrences: Phrase occurrence threshold
                (must be ≥ 1).
            top_phrases: Cap on distinctive phrases returned
                (must be ≥ 1).
            ngram_range: ``(min_n, max_n)`` inclusive window for
                n-gram extraction; both bounds must be ≥ 1 and
                ``min_n ≤ max_n``.

        Raises:
            ValueError: If any numeric parameter is below its minimum
                or if ``min_n`` exceeds ``max_n``.
        """
        _validate_positive("min_phrase_occurrences", min_phrase_occurrences)
        _validate_positive("top_phrases", top_phrases)
        _validate_ngram_range(ngram_range)
        self.min_phrase_occurrences = min_phrase_occurrences
        self.top_phrases = top_phrases
        self.ngram_range = ngram_range

    def build_lexicon(
        self,
        exemplars: list[Exemplar],
        extraction: VoiceExtraction,
    ) -> Lexicon:
        """Produce a :class:`Lexicon` from the model's findings and the corpus.

        Args:
            exemplars: Fragment + body pairs, for the phrase counts.
            extraction: What the model found in those bodies.

        Returns:
            A populated :class:`Lexicon`.
        """
        coined = (
            CoinedTermEntry(
                term=coinage.term,
                gloss=coinage.gloss,
                count=len(coinage.usages),
                contexts=_contexts(coinage.usages),
            )
            for coinage in extraction.coinages
        )
        borrowed = (
            BorrowedTermEntry(
                term=term.term,
                tradition=term.tradition,
                count=len(term.usages),
                contexts=_contexts(term.usages),
            )
            for term in extraction.borrowed_terms
        )
        return Lexicon(
            coined_terms=tuple(sorted(coined, key=lambda e: (-e.count, e.term))),
            metaphors=tuple(
                MetaphorInventory(
                    domain=family.domain,
                    keywords=family.expressions,
                    usages=_contexts(family.usages),
                )
                for family in extraction.metaphor_families
            ),
            distinctive_phrases=self._build_phrases(exemplars),
            borrowed_terms=tuple(
                sorted(borrowed, key=lambda e: (e.tradition, -e.count, e.term))
            ),
        )

    def write_lexicon(self, lexicon: Lexicon, vault_path: Path) -> Path:
        """Write *lexicon* to ``07-Voice/Lexicon/glossary.md``.

        Args:
            lexicon: The lexicon to persist.
            vault_path: Root of the Obsidian vault.

        Returns:
            Absolute path of the written glossary file.
        """
        target_dir = vault_path.joinpath(*_LEXICON_SUBPATH)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / _GLOSSARY_FILENAME
        body = self._render_glossary_body(lexicon)
        post = frontmatter.Post(
            content=body,
            type="lexicon",
            coined_term_count=len(lexicon.coined_terms),
            metaphor_domain_count=len(lexicon.metaphors),
            distinctive_phrase_count=len(lexicon.distinctive_phrases),
            borrowed_term_count=len(lexicon.borrowed_terms),
            generated_date=datetime.now(tz=UTC).isoformat(),
            tags=["voice", "lexicon"],
        )
        post.metadata[DERIVED_BY_KEY] = DERIVED_BY_MODEL
        post.content = open_note_links(post.content, vault_path, keep_ids=True)
        target.write_text(frontmatter.dumps(post), encoding="utf-8")
        return target

    def write_metaphor_index(
        self,
        lexicon: Lexicon,
        vault_path: Path,
    ) -> list[Path]:
        """Write one detailed note per metaphor domain.

        Notes are written to ``07-Voice/Lexicon/Metaphors/<domain>.md``. The
        domain is a model's text, which
        :func:`~creek.generate.voice_judge.domain_slug` has already reduced
        to letters, digits and hyphens, so it names a file in this folder
        and nowhere else.

        Args:
            lexicon: The lexicon whose metaphor inventories to persist.
            vault_path: Root of the Obsidian vault.

        Returns:
            List of absolute paths written, in input order.
        """
        target_dir = vault_path.joinpath(*_LEXICON_SUBPATH, _METAPHORS_SUBDIR)
        target_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for inv in lexicon.metaphors:
            target = target_dir / f"{inv.domain}.md"
            body = open_note_links(
                _render_metaphor_note(inv), vault_path, keep_ids=True
            )
            post = frontmatter.Post(
                content=body,
                type="metaphor-family",
                domain=inv.domain,
                keyword_count=len(inv.keywords),
                usage_count=len(inv.usages),
                tags=["voice", "lexicon", "metaphor", inv.domain],
            )
            post.metadata[DERIVED_BY_KEY] = DERIVED_BY_MODEL
            target.write_text(frontmatter.dumps(post), encoding="utf-8")
            written.append(target)
        return written

    # ---- Private helpers ----

    def _build_phrases(
        self,
        exemplars: list[Exemplar],
    ) -> tuple[DistinctivePhraseEntry, ...]:
        """Count recurring n-grams, filtered by threshold and top-n."""
        if not exemplars:
            return ()
        counts = _count_phrases(exemplars, self.ngram_range)
        filtered = [
            DistinctivePhraseEntry(phrase=phrase, count=count)
            for phrase, count in counts.most_common()
            if count >= self.min_phrase_occurrences
        ]
        return tuple(filtered[: self.top_phrases])

    @staticmethod
    def _render_glossary_body(lexicon: Lexicon) -> str:
        """Render the full glossary markdown body."""
        lines: list[str] = ["# Voice Lexicon", ""]
        lines.extend(_render_coined_terms(lexicon.coined_terms))
        lines.extend(_render_metaphors(lexicon.metaphors))
        lines.extend(_render_phrases(lexicon.distinctive_phrases))
        lines.extend(_render_borrowed_terms(lexicon.borrowed_terms))
        return "\n".join(lines)


def generate_lexicon(
    vault_path: Path,
    *,
    override: PrivacyTierOverride = PrivacyTierOverride.ALL,
    judge: VoiceJudge | None = None,
) -> tuple[Lexicon | None, list[Path]]:
    """Collect the voice corpus, have the model read it, and persist the lexicon.

    Reuses :meth:`creek.generate.voice.VoiceExemplarCollector.collect_all_exemplars`
    (the same eligibility gate the voice-profile report uses) so the lexicon and
    voice reports draw on one exemplar source of truth, asks *judge* for the
    coinages, metaphor families and borrowed terms (#2161), builds a
    :class:`Lexicon`, and writes the glossary plus the per-domain metaphor
    index under ``07-Voice/Lexicon/``.

    Args:
        vault_path: Root of the Obsidian vault.
        override: Tier ceiling for the corpus walk (#968), forwarded to the
            collector. Defaults to
            :attr:`~creek.classify.privacy_filter.PrivacyTierOverride.ALL`,
            meaning "no ceiling declared" — a genuine no-op for callers that
            predate #968. The default is safe because both production surfaces
            state an override explicitly, which
            ``tests/test_mcp_report_tier_ceiling.py``'s
            ``test_production_report_callers_always_state_an_override``
            enforces structurally. This matters more here than elsewhere:
            every entry records a whole sentence verbatim, so an admitted body
            lands in ``glossary.md`` byte for byte, and each body is sent to a
            model route that :meth:`~creek.link.cluster_names.NamingRoute.admits`
            it.
        judge: The model, or ``None`` for none.

    Note:
        There is deliberately **no** ``audience_weighting`` parameter here, and
        the collector below is deliberately built without one, even though
        #1313 threaded that config into every other exemplar-path caller. Every
        artifact this function writes is provably invariant to the weighting:
        :meth:`VoiceExemplarCollector.collect_all_exemplars` performs no
        ranking and no capping — it returns the whole eligible corpus — and
        nothing here reads a weighted metric. The invariance tripwire
        ``test_lexicon_output_is_invariant_to_the_audience_weighting`` in
        ``tests/test_voice_audience_weighting_wiring.py`` goes red the day the
        lexicon starts consuming one.

    Returns:
        ``(lexicon, written_paths)``. When the vault has no qualifying
        exemplars, returns ``(None, [])`` and writes nothing — the caller
        renders a friendly "no exemplars" message.

    Raises:
        VoiceJudgmentRefusedError: When there is no model, no route may see
            the corpus, or a call failed. Nothing is written.
        RequestKeyRejectedError: When the writer's relayed key was refused.
    """
    from creek.generate.voice import VoiceExemplarCollector

    exemplars = VoiceExemplarCollector(override=override).collect_all_exemplars(
        vault_path,
    )
    if not exemplars:
        return None, []
    if judge is None:
        raise VoiceJudgmentRefusedError(unavailable=True)
    extraction = judge.extract(exemplars)
    generator = LexiconGenerator()
    lexicon = generator.build_lexicon(exemplars, extraction)
    glossary_path = generator.write_lexicon(lexicon, vault_path)
    metaphor_paths = generator.write_metaphor_index(lexicon, vault_path)
    return lexicon, [glossary_path, *metaphor_paths]


__all__ = [
    "BorrowedTermEntry",
    "CoinedTermEntry",
    "DistinctivePhraseEntry",
    "Lexicon",
    "LexiconContext",
    "LexiconGenerator",
    "MetaphorInventory",
    "generate_lexicon",
]
