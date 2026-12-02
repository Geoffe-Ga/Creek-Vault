"""Tests for creek.generate.lexicon — glossary generation.

Covers :class:`LexiconGenerator` implementing Section 11.3 of the Creek
Ontology: build a living glossary at ``07-Voice/Lexicon/`` containing
coined terms, recurring metaphors with contexts, distinctive phrases,
and terms borrowed from specific traditions.

Since #2161 the coinages, metaphors and borrowings are the model's (a
deterministic fake here). The tests of the tradition glossaries, of coinage
by absence from a reference word list and its occurrence threshold, and of
keyword metaphor rehydration were deleted with those stand-ins (epic #2155);
the phrase counts and every rendering test stay.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.generate.lexicon import (
    BorrowedTermEntry,
    CoinedTermEntry,
    DistinctivePhraseEntry,
    Lexicon,
    LexiconContext,
    LexiconGenerator,
    MetaphorInventory,
    generate_lexicon,
)
from creek.generate.voice import Exemplar
from creek.generate.voice_judge import (
    BorrowedTerm,
    Coinage,
    MetaphorFamily,
    Usage,
    VoiceExtraction,
    VoiceJudgmentRefusedError,
)
from creek.models import (
    Authorship,
    Confidence,
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    Mode,
    Phase,
    PrivacyTier,
    SourcePlatform,
    VoiceClassification,
    VoiceRegister,
    WavelengthClassification,
)
from tests.generate.voice_model import EMPTY_EXTRACTION, FakeVoiceModel, voice_judge

if TYPE_CHECKING:
    from pathlib import Path


# ---- Helpers ----


def _make_fragment(
    frag_id: str,
    title: str = "Untitled",
    author: Authorship = Authorship.SELF,
) -> Fragment:
    """Build a minimal valid fragment for lexicon tests.

    No ``voice_weight`` is passed, so the model default of ``1.0`` applies
    and a non-self *author* has to be refused on authorship alone (#1213).
    """
    return Fragment(
        id=frag_id,
        title=title,
        source=FragmentSource(platform=SourcePlatform.JOURNAL, author=author),
        created=datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC),
        ingested=datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC),
        frequency=FrequencyClassification(primary=Frequency.F5),
        wavelength=WavelengthClassification(
            phase=Phase.RISING,
            mode=Mode.EXPRESS,
        ),
        voice=VoiceClassification(
            voice_register=VoiceRegister.CONFESSIONAL,
            confidence=Confidence.SETTLED,
        ),
        privacy_tier=PrivacyTier.PERSONAL,
    )


def _exemplar(frag_id: str, body: str) -> Exemplar:
    """Build an Exemplar with a default fragment and the given body."""
    return Exemplar(fragment=_make_fragment(frag_id), body=body)


def _seed_exemplar_file(
    vault: Path,
    frag_id: str,
    body: str,
    author: Authorship = Authorship.SELF,
) -> None:
    """Write a qualifying voice-exemplar fragment file under the vault."""
    fragments_dir = vault / "01-Fragments" / "Journal"
    fragments_dir.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(
        content=body,
        **_make_fragment(frag_id, author=author).model_dump(mode="json"),
    )
    (fragments_dir / f"{frag_id}.md").write_text(
        frontmatter.dumps(post),
        encoding="utf-8",
    )


def _borrowed_dharma(notes: list[str]) -> dict[str, object]:
    """Name ``dharma`` as borrowed wherever a note's first sentence carries it."""
    quotes = [
        {"note": index, "sentence": note.split("; ")[0]}
        for index, note in enumerate(notes, start=1)
        if "dharma" in note.split("; ")[0]
    ]
    return {
        **EMPTY_EXTRACTION,
        "borrowed_terms": [
            {"term": "Dharma", "tradition": "Buddhist", "quotes": quotes},
        ],
    }


def test_generate_lexicon_writes_populated_glossary(tmp_path: Path) -> None:
    """generate_lexicon collects exemplars, asks the model, writes the glossary."""
    _seed_exemplar_file(
        tmp_path,
        "ex-1",
        "The dharma teaches that the river flows toward the sea; the river flows on.",
    )
    _seed_exemplar_file(
        tmp_path,
        "ex-2",
        "With karma in mind, the river flows again and the river flows still.",
    )
    model = FakeVoiceModel(extract=_borrowed_dharma)

    lexicon, paths = generate_lexicon(tmp_path, judge=voice_judge(model))

    assert lexicon is not None
    glossary = tmp_path / "07-Voice" / "Lexicon" / "glossary.md"
    assert glossary == paths[0]
    text = glossary.read_text(encoding="utf-8")
    assert "# Voice Lexicon" in text
    assert "### dharma (buddhist)" in text
    assert "[[ex-1]] — The dharma teaches that the river flows toward the sea" in text
    assert "`the river flows`" in text
    assert len(model.extraction_prompts) == 1


@pytest.mark.parametrize(
    "author",
    [Authorship.AI, Authorship.OTHER, Authorship.COLLABORATIVE],
)
def test_generate_lexicon_excludes_non_self_authors(
    tmp_path: Path,
    author: Authorship,
) -> None:
    """A borrowed fragment never reaches the model or the glossary (#1213)."""
    _seed_exemplar_file(
        tmp_path,
        "lex-mine",
        "The dharma teaches that the river flows toward the sea; the river flows on.",
    )
    _seed_exemplar_file(
        tmp_path,
        "lex-borrowed",
        "Their dharma was a zarquon of borrowed prose that nobody here ever wrote.",
        author=author,
    )
    model = FakeVoiceModel(extract=_borrowed_dharma)

    lexicon, _paths = generate_lexicon(tmp_path, judge=voice_judge(model))

    assert lexicon is not None
    text = (tmp_path / "07-Voice" / "Lexicon" / "glossary.md").read_text(
        encoding="utf-8",
    )
    assert "dharma" in text
    assert "zarquon" not in text.lower()
    assert "lex-borrowed" not in text
    assert not any("zarquon" in prompt for prompt in model.prompts)


def test_generate_lexicon_empty_vault_returns_none(tmp_path: Path) -> None:
    """A vault with no qualifying exemplars yields (None, []) and asks nothing."""
    (tmp_path / "01-Fragments").mkdir(parents=True)

    lexicon, paths = generate_lexicon(tmp_path)

    assert lexicon is None
    assert paths == []
    assert not (tmp_path / "07-Voice" / "Lexicon").exists()


def test_generate_lexicon_with_no_model_refuses_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """No glossary is guessed without a model (#2161)."""
    _seed_exemplar_file(tmp_path, "ex-1", "The dharma teaches. The river flows.")

    with pytest.raises(VoiceJudgmentRefusedError) as caught:
        generate_lexicon(tmp_path)

    assert caught.value.unavailable
    assert not (tmp_path / "07-Voice" / "Lexicon").exists()


def test_generate_lexicon_with_a_failed_call_refuses_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """A failed call is a refusal too, never a partial glossary."""
    _seed_exemplar_file(tmp_path, "ex-1", "The dharma teaches. The river flows.")
    model = FakeVoiceModel(error=RuntimeError("down"))

    with pytest.raises(VoiceJudgmentRefusedError) as caught:
        generate_lexicon(tmp_path, judge=voice_judge(model))

    assert not caught.value.unavailable
    assert not (tmp_path / "07-Voice" / "Lexicon").exists()


# ---- build_lexicon ----


_USAGE = Usage(fragment_id="frag-001", sentence="The creek flows downstream.")


class TestBuildLexicon:
    """build_lexicon maps the model's findings and counts phrases."""

    def test_maps_every_finding_with_its_contexts(self) -> None:
        """Coinages, metaphors and borrowings come straight from the extraction."""
        extraction = VoiceExtraction(
            metaphor_families=(
                MetaphorFamily(
                    domain="water", expressions=("creek",), usages=(_USAGE,)
                ),
            ),
            coinages=(
                Coinage(term="a", gloss="first", usages=(_USAGE,)),
                Coinage(term="b", gloss="second", usages=(_USAGE, _USAGE)),
            ),
            borrowed_terms=(
                BorrowedTerm(term="zazen", tradition="zen", usages=(_USAGE,)),
                BorrowedTerm(term="anima", tradition="jungian", usages=(_USAGE,)),
            ),
        )

        lexicon = LexiconGenerator().build_lexicon([], extraction)

        assert [(c.term, c.gloss, c.count) for c in lexicon.coined_terms] == [
            ("b", "second", 2),
            ("a", "first", 1),
        ]
        context = LexiconContext(fragment_id="frag-001", sentence=_USAGE.sentence)
        assert lexicon.coined_terms[1].contexts == (context,)
        assert lexicon.metaphors == (
            MetaphorInventory(domain="water", keywords=("creek",), usages=(context,)),
        )
        assert [b.tradition for b in lexicon.borrowed_terms] == ["jungian", "zen"]
        assert lexicon.distinctive_phrases == ()

    def test_repeated_phrases_are_counted(self) -> None:
        """An n-gram the corpus repeats is recorded with its count."""
        exemplars = [
            _exemplar("a", "The creek of thought runs. The creek of thought rests."),
            _exemplar("b", "Nothing repeats here."),
        ]

        lexicon = LexiconGenerator().build_lexicon(exemplars, VoiceExtraction())

        phrases = {e.phrase: e.count for e in lexicon.distinctive_phrases}
        assert phrases["creek of thought"] == 2
        assert "nothing repeats" not in phrases

    def test_phrase_threshold_and_cap_apply(self) -> None:
        """min_phrase_occurrences and top_phrases bound the phrase list."""
        exemplars = [_exemplar("a", "one two one two one two three four three four")]

        lexicon = LexiconGenerator(
            min_phrase_occurrences=3, top_phrases=1, ngram_range=(2, 2)
        ).build_lexicon(exemplars, VoiceExtraction())

        assert lexicon.distinctive_phrases == (
            DistinctivePhraseEntry(phrase="one two", count=3),
        )


class TestWriteLexicon:
    """Persistence of the glossary to 07-Voice/Lexicon/glossary.md."""

    def _sample_lexicon(self) -> Lexicon:
        return Lexicon(
            coined_terms=(
                CoinedTermEntry(
                    term="polygnosticism",
                    gloss="holding many knowings at once",
                    count=5,
                    contexts=(
                        LexiconContext(
                            fragment_id="frag-001",
                            sentence="Polygnosticism is a stance.",
                        ),
                    ),
                ),
            ),
            metaphors=(
                MetaphorInventory(
                    domain="water",
                    keywords=("creek", "flow"),
                    usages=(
                        LexiconContext(
                            fragment_id="frag-002",
                            sentence="The creek flows downstream.",
                        ),
                    ),
                ),
            ),
            distinctive_phrases=(
                DistinctivePhraseEntry(phrase="creek of thought", count=4),
            ),
            borrowed_terms=(
                BorrowedTermEntry(
                    term="dharma",
                    tradition="buddhist",
                    count=2,
                    contexts=(
                        LexiconContext(
                            fragment_id="frag-003",
                            sentence="The dharma asks for presence.",
                        ),
                    ),
                ),
            ),
        )

    def test_writes_file_at_expected_path(self, tmp_path: Path) -> None:
        """Glossary is written to 07-Voice/Lexicon/glossary.md."""
        gen = LexiconGenerator()
        target = gen.write_lexicon(self._sample_lexicon(), tmp_path)
        assert target == tmp_path / "07-Voice" / "Lexicon" / "glossary.md"
        assert target.is_file()

    def test_glossary_is_stamped_model_derived(self, tmp_path: Path) -> None:
        """The reset (#2163) tells a model's glossary by ``derived_by: model``."""
        target = LexiconGenerator().write_lexicon(self._sample_lexicon(), tmp_path)
        assert frontmatter.load(str(target))["derived_by"] == "model"

    def test_glossary_contains_all_sections(self, tmp_path: Path) -> None:
        """Output markdown includes the four required sections."""
        gen = LexiconGenerator()
        target = gen.write_lexicon(self._sample_lexicon(), tmp_path)
        text = target.read_text(encoding="utf-8")
        for heading in (
            "## Coined Terms",
            "## Metaphor Families",
            "## Distinctive Phrases",
            "## Borrowed Terms",
        ):
            assert heading in text

    def test_glossary_entries_render_term_and_link(self, tmp_path: Path) -> None:
        """Each coined term entry embeds the term and a fragment link."""
        gen = LexiconGenerator()
        target = gen.write_lexicon(self._sample_lexicon(), tmp_path)
        text = target.read_text(encoding="utf-8")
        assert "polygnosticism" in text
        assert "- **Gloss:** holding many knowings at once" in text
        assert "[[frag-001]]" in text
        assert "dharma" in text
        assert "buddhist" in text.lower()

    def test_glossary_has_lexicon_frontmatter(self, tmp_path: Path) -> None:
        """The output file has ``type: lexicon`` frontmatter."""
        gen = LexiconGenerator()
        target = gen.write_lexicon(self._sample_lexicon(), tmp_path)
        post = frontmatter.load(str(target))
        assert post.metadata.get("type") == "lexicon"


# ---- Metaphor index ----


class TestValidation:
    """Constructor guards against invalid configuration."""

    def test_rejects_non_positive_phrase_threshold(self) -> None:
        """min_phrase_occurrences < 1 raises ValueError."""
        with pytest.raises(ValueError, match="min_phrase_occurrences"):
            LexiconGenerator(min_phrase_occurrences=0)

    def test_rejects_non_positive_top_phrases(self) -> None:
        """top_phrases < 1 raises ValueError."""
        with pytest.raises(ValueError, match="top_phrases"):
            LexiconGenerator(top_phrases=0)

    def test_rejects_inverted_ngram_range(self) -> None:
        """ngram_range with min > max raises ValueError."""
        with pytest.raises(ValueError, match="ngram_range"):
            LexiconGenerator(ngram_range=(5, 2))


class TestEmptyLexiconRendering:
    """Empty-state sections render human-readable placeholders."""

    def test_glossary_with_empty_lexicon_has_placeholders(
        self,
        tmp_path: Path,
    ) -> None:
        """All four sections render a placeholder when empty."""
        gen = LexiconGenerator()
        empty = Lexicon(
            coined_terms=(),
            metaphors=(),
            distinctive_phrases=(),
            borrowed_terms=(),
        )
        target = gen.write_lexicon(empty, tmp_path)
        text = target.read_text(encoding="utf-8")
        assert "_No coined terms found._" in text
        assert "_No metaphor families found._" in text
        assert "_No distinctive phrases detected._" in text
        assert "_No borrowed terms found._" in text

    def test_empty_metaphor_inventory_renders_placeholder(
        self,
        tmp_path: Path,
    ) -> None:
        """A metaphor domain with no usages renders a placeholder note."""
        gen = LexiconGenerator()
        lexicon = Lexicon(
            coined_terms=(),
            metaphors=(
                MetaphorInventory(
                    domain="void",
                    keywords=(),
                    usages=(),
                ),
            ),
            distinctive_phrases=(),
            borrowed_terms=(),
        )
        paths = gen.write_metaphor_index(lexicon, tmp_path)
        text = paths[0].read_text(encoding="utf-8")
        assert "_No recorded usages._" in text
        assert "_none_" in text


class TestWriteMetaphorIndex:
    """Per-domain metaphor notes under 07-Voice/Lexicon/Metaphors/."""

    def _multi_domain_lexicon(self) -> Lexicon:
        return Lexicon(
            coined_terms=(),
            metaphors=(
                MetaphorInventory(
                    domain="water",
                    keywords=("creek", "flow"),
                    usages=(
                        LexiconContext(
                            fragment_id="frag-001",
                            sentence="The creek flows.",
                        ),
                    ),
                ),
                MetaphorInventory(
                    domain="fire",
                    keywords=("spark",),
                    usages=(
                        LexiconContext(
                            fragment_id="frag-002",
                            sentence="A spark kindles.",
                        ),
                    ),
                ),
            ),
            distinctive_phrases=(),
            borrowed_terms=(),
        )

    def test_writes_one_note_per_domain(self, tmp_path: Path) -> None:
        """Every MetaphorInventory produces its own note file."""
        gen = LexiconGenerator()
        paths = gen.write_metaphor_index(self._multi_domain_lexicon(), tmp_path)
        names = {p.name for p in paths}
        assert "water.md" in names
        assert "fire.md" in names

    def test_metaphor_note_contains_keywords_and_usages(
        self,
        tmp_path: Path,
    ) -> None:
        """A metaphor note lists expressions and linked example sentences."""
        gen = LexiconGenerator()
        paths = gen.write_metaphor_index(self._multi_domain_lexicon(), tmp_path)
        water = next(p for p in paths if p.name == "water.md")
        text = water.read_text(encoding="utf-8")
        assert "creek" in text
        assert "[[frag-001]]" in text
        assert "The creek flows." in text


def test_metaphor_notes_are_stamped_model_derived(tmp_path: Path) -> None:
    """Every metaphor-family note carries ``derived_by: model`` (#2163)."""
    lexicon = TestWriteMetaphorIndex()._multi_domain_lexicon()
    paths = LexiconGenerator().write_metaphor_index(lexicon, tmp_path)
    assert paths
    assert all(frontmatter.load(str(p))["derived_by"] == "model" for p in paths)
