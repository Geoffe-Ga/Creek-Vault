"""Tests for creek.generate.voice — voice pattern extraction.

Covers the ``VoicePatternExtractor`` class implementing the measured half
of Section 11.1 of the Creek Ontology: sentence structure, paragraph
structure, transitions, recurring phrases and punctuation habits.

The keyword metaphor families, the regex rhetorical-move counts, the TF-IDF
"distinctive words" and coinage-by-absence-from-a-word-list were deleted in
#2161 (epic #2155) and their tests with them: those judgments are the
model's now, tested in ``tests/test_voice_judge.py``.
"""

from __future__ import annotations

import dataclasses

import pytest

from creek.generate.voice import (
    ParagraphMetrics,
    PunctuationHabits,
    SentenceMetrics,
    VoicePatternExtractor,
    VoicePatterns,
)

# ---- Fixtures ----


@pytest.fixture()
def extractor() -> VoicePatternExtractor:
    """Create a default VoicePatternExtractor."""
    return VoicePatternExtractor()


@pytest.fixture()
def sample_texts() -> list[str]:
    """Known voice sample texts for deterministic testing."""
    return [
        (
            "The pattern emerges clearly when we examine the data. "
            "Short sentences work. "
            "But longer sentences, those that wind through multiple "
            "clauses and subordinate ideas, reveal the underlying "
            "complexity of the analysis.\n\n"
            "This is probably not the most elegant way to put it, "
            "but the creek of thought flows where it will. "
            "The current carries meaning downstream. "
            "Each eddy pools around a central insight.\n\n"
            "As I mentioned earlier, the paradox is this: simplicity "
            "requires complexity. And yet, the reverse is also true."
        ),
        (
            "Is this what illumination feels like? "
            "The bright glow of understanding... "
            "I'm not sure if I'm overthinking this, "
            "but the spark ignites something deeper -- "
            "a flame that burns through pretense.\n\n"
            "Going back to the original question, "
            "we find (perhaps unsurprisingly) that the answer "
            "was hiding in plain sight!"
        ),
    ]


# ---- extract_patterns (integration) ----


class TestExtractPatterns:
    """Top-level extract_patterns returns a complete VoicePatterns."""

    def test_returns_voice_patterns_type(
        self,
        extractor: VoicePatternExtractor,
        sample_texts: list[str],
    ) -> None:
        """extract_patterns must return a VoicePatterns instance."""
        result = extractor.extract_patterns(sample_texts)
        assert isinstance(result, VoicePatterns)

    def test_all_fields_populated(
        self,
        extractor: VoicePatternExtractor,
        sample_texts: list[str],
    ) -> None:
        """Every field of VoicePatterns must be set."""
        result = extractor.extract_patterns(sample_texts)
        assert isinstance(result.sentence_metrics, SentenceMetrics)
        assert isinstance(result.paragraph_metrics, ParagraphMetrics)
        assert isinstance(result.transitions, tuple)
        assert isinstance(result.punctuation, PunctuationHabits)
        assert isinstance(result.recurring_phrases, tuple)

    def test_patterns_hold_measurements_only(self) -> None:
        """No judged field survives on the measured patterns (#2161)."""
        names = {field.name for field in dataclasses.fields(VoicePatterns)}
        assert names == {
            "sentence_metrics",
            "paragraph_metrics",
            "transitions",
            "punctuation",
            "recurring_phrases",
            "citation_density",
        }

    def test_empty_input_returns_zeroed_patterns(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Empty text list produces zeroed-out metrics."""
        result = extractor.extract_patterns([])
        assert result.sentence_metrics.total_sentences == 0
        assert result.sentence_metrics.average_length == 0.0
        assert result.paragraph_metrics.average_sentences_per_paragraph == 0.0


# ---- Sentence metrics ----


class TestSentenceMetrics:
    """Sentence structure: length, distribution, fragments, questions."""

    def test_average_sentence_length(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Average length is the mean word count across all sentences."""
        texts = ["I run. I walk quickly. I eat my food every single day."]
        result = extractor.extract_patterns(texts)
        # 3 sentences: 2 words, 3 words, 7 words => avg 4.0
        assert result.sentence_metrics.average_length == pytest.approx(4.0)

    def test_sentence_length_distribution(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Short (<10), medium (10-25), and long (>25) counts are correct."""
        texts = [
            "Short. "
            "This is a medium length sentence with exactly enough words here now. "
            "This is a very long sentence that deliberately contains more than "
            "twenty five words so that it can be classified as a long sentence "
            "in the distribution bucket."
        ]
        result = extractor.extract_patterns(texts)
        assert result.sentence_metrics.short_count >= 1
        assert result.sentence_metrics.long_count >= 1

    def test_question_frequency(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Question frequency is the fraction of sentences ending with '?'."""
        texts = ["Is this a question? Yes it is. Another question? No."]
        result = extractor.extract_patterns(texts)
        # 4 sentences, 2 questions => 0.5
        assert result.sentence_metrics.question_frequency == pytest.approx(0.5)

    def test_fragment_detection(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Very short sentences (1-3 words) are counted as fragments."""
        texts = ["Indeed. The analysis reveals deep patterns. Yes. Absolutely."]
        result = extractor.extract_patterns(texts)
        # "Indeed.", "Yes.", "Absolutely." are fragments (1 word each)
        assert result.sentence_metrics.fragment_count >= 3

    def test_total_sentences_counted(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Total sentence count is accurate."""
        texts = ["One. Two. Three."]
        result = extractor.extract_patterns(texts)
        assert result.sentence_metrics.total_sentences == 3


# ---- Paragraph metrics ----


class TestParagraphMetrics:
    """Paragraph structure: average sentences per paragraph."""

    def test_average_sentences_per_paragraph(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Average sentences per paragraph is computed correctly."""
        texts = ["First sentence. Second sentence.\n\nThird sentence."]
        result = extractor.extract_patterns(texts)
        # 2 paragraphs: [2 sentences, 1 sentence] => avg 1.5
        avg = result.paragraph_metrics.average_sentences_per_paragraph
        assert avg == pytest.approx(1.5)

    def test_single_paragraph(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """A single paragraph with multiple sentences works correctly."""
        texts = ["First. Second. Third."]
        result = extractor.extract_patterns(texts)
        avg = result.paragraph_metrics.average_sentences_per_paragraph
        assert avg == pytest.approx(3.0)


# ---- Transition patterns ----


class TestTransitionPatterns:
    """Transition words and phrases detected in text."""

    def test_detects_common_transitions(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Common transition words like 'however' and 'therefore' are found."""
        texts = [
            "The data is clear. However, there are caveats. "
            "Therefore, we must be careful. Moreover, the sample is small."
        ]
        result = extractor.extract_patterns(texts)
        transition_words = {t[0] for t in result.transitions}
        assert "however" in transition_words
        assert "therefore" in transition_words

    def test_transitions_sorted_by_count(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Transitions are sorted by descending count."""
        texts = ["However, this. However, that. However, again. Therefore, once."]
        result = extractor.extract_patterns(texts)
        if len(result.transitions) >= 2:
            assert result.transitions[0][1] >= result.transitions[1][1]


# ---- Recurring phrases ----


class TestRecurringPhrases:
    """Word pairs the texts repeat: a count, not a judgment."""

    def test_recurring_phrases_detected(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Phrases appearing multiple times across texts are captured."""
        texts = [
            "The creek of thought flows here. The creek of thought returns.",
            "Once more the creek of thought appears in writing.",
        ]
        result = extractor.extract_patterns(texts)
        assert result.recurring_phrases[:3] == ("the creek", "creek of", "of thought")

    def test_a_pair_seen_once_is_not_recurring(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """One occurrence is below the threshold."""
        result = extractor.extract_patterns(["The cat sat on the mat."])
        assert result.recurring_phrases == ()


# ---- Punctuation habits ----


class TestPunctuationHabits:
    """Em-dash, ellipsis, parenthetical, and exclamation mark frequency."""

    def test_em_dash_detection(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Em-dashes (-- or unicode) are counted per 1000 words."""
        # 10 words + 1 em-dash = frequency of 100.0 per 1000 words
        texts = ["This is a sentence -- with an em-dash in the middle here."]
        result = extractor.extract_patterns(texts)
        assert result.punctuation.em_dash_frequency > 0.0

    def test_ellipsis_detection(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Ellipses (... or unicode) are counted per 1000 words."""
        texts = ["The thought trails off... and then returns."]
        result = extractor.extract_patterns(texts)
        assert result.punctuation.ellipsis_frequency > 0.0

    def test_parenthetical_detection(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Parenthetical asides are counted per 1000 words."""
        texts = ["The answer (perhaps unsurprisingly) was obvious."]
        result = extractor.extract_patterns(texts)
        assert result.punctuation.parenthetical_frequency > 0.0

    def test_exclamation_detection(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Exclamation marks are counted per 1000 words."""
        texts = ["What a revelation! Amazing! The data confirms it."]
        result = extractor.extract_patterns(texts)
        assert result.punctuation.exclamation_frequency > 0.0

    def test_no_punctuation_returns_zero(
        self,
        extractor: VoicePatternExtractor,
    ) -> None:
        """Plain text without special punctuation returns zero frequencies."""
        texts = ["The cat sat on the mat."]
        result = extractor.extract_patterns(texts)
        assert result.punctuation.em_dash_frequency == 0.0
        assert result.punctuation.ellipsis_frequency == 0.0
        assert result.punctuation.parenthetical_frequency == 0.0
        assert result.punctuation.exclamation_frequency == 0.0


# ---- Integration with sample texts ----


class TestIntegrationWithSamples:
    """End-to-end tests using the sample voice texts."""

    def test_sample_texts_have_punctuation_variety(
        self,
        extractor: VoicePatternExtractor,
        sample_texts: list[str],
    ) -> None:
        """The sample texts use em-dashes, ellipsis, parentheticals, etc."""
        result = extractor.extract_patterns(sample_texts)
        assert result.punctuation.em_dash_frequency > 0.0
        assert result.punctuation.ellipsis_frequency > 0.0

    def test_sample_texts_sentence_count(
        self,
        extractor: VoicePatternExtractor,
        sample_texts: list[str],
    ) -> None:
        """The sample texts have a reasonable sentence count."""
        result = extractor.extract_patterns(sample_texts)
        assert result.sentence_metrics.total_sentences > 0
        assert result.sentence_metrics.average_length > 0.0
