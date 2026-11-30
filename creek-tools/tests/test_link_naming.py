"""Tests for :mod:`creek.link.naming` — placeholders, descriptions, uniqueness.

Cluster names are a model's since #2159 (tested in
``tests/test_link_cluster_names.py``); the TF-IDF title scoring this file
used to pin is deleted, and with it ``TestDocumentFrequency``,
``TestDistinctiveTerms``, ``TestClusterTitle`` and the "recurring terms"
description test. What stays here is deterministic:

1. The *structural* placeholder — dominant source plus date span — that a
   page carries, tagged ``needs-name``, until a model names it.
2. A never-empty description of counts, source and span.
3. Title uniqueness within one detection run, because the eddy assigner
   writes ``[[<title>]]`` wiki-links and colliding titles collapse them.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from creek.link.naming import (
    STOPWORDS,
    cluster_description,
    content_words,
    cosine,
    disambiguate,
    structural_label,
    tokenize,
    wiki_safe,
)
from creek.models import Fragment, FragmentSource, SourcePlatform


def _frag(
    fid: str,
    title: str,
    *,
    platform: SourcePlatform = SourcePlatform.DISCORD,
    channel: str | None = None,
    conversation_id: str | None = None,
    interlocutor: str | None = None,
    authored_at: datetime | None = None,
) -> Fragment:
    """Build a Fragment with the source metadata the namer reads.

    ``authored_at`` is set explicitly (rather than mirrored through
    ``ingested``) because :func:`creek.time.effective_authored_date`
    prefers it, and every date-span assertion here cares about the
    source-side date rather than construction-time wall-clock.
    """
    return Fragment(
        id=fid,
        title=title,
        source=FragmentSource(
            platform=platform,
            channel=channel,
            conversation_id=conversation_id,
            interlocutor=interlocutor,
        ),
        authored_at=authored_at or datetime(2023, 3, 15, 12, 0, 0),
    )


# ---- Shared text helpers (canonical home for the linker's duplicates) ----


class TestTextHelpers:
    """The tokenising helpers hoisted out of the two detector modules."""

    def test_tokenize_lowercases_and_drops_punctuation_and_digits(self) -> None:
        """Tokenising keeps alphabetic runs only, lowercased."""
        assert tokenize("Garden, Journal! 2023 -- Monday") == [
            "garden",
            "journal",
            "monday",
        ]

    def test_content_words_drops_stopwords_and_short_words(self) -> None:
        """Stopwords and words under three characters are not content."""
        assert content_words("The art of a Garden in Spring") == [
            "art",
            "garden",
            "spring",
        ]

    def test_stopwords_does_not_contain_messages(self) -> None:
        """'messages' is a real word — the stoplist is not the fix here.

        Pinning this keeps a future reader from "fixing" the mega-cluster
        title by bolting platform nouns onto the stoplist, which would
        paper over the missing IDF and break the moment a vault used a
        different filename.
        """
        assert "messages" not in STOPWORDS

    def test_cosine_of_orthogonal_and_identical_vectors(self) -> None:
        """Cosine returns 1.0 for identical and 0.0 for orthogonal vectors."""
        assert cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
        assert cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)

    def test_cosine_of_zero_norm_vector_is_zero(self) -> None:
        """A zero vector has no direction — similarity is 0.0, not NaN."""
        assert cosine([0.0, 0.0], [1.0, 0.0]) == 0.0


# ---- Document frequency ----


class TestStructuralLabel:
    """Labels built from source metadata plus date span."""

    def test_uses_dominant_channel_and_date_span(self) -> None:
        """A Discord cluster names itself after its channel and month."""
        cluster = [
            _frag(
                f"d-{i}",
                "messages",
                channel="Aspiring Drag Queens",
                authored_at=datetime(2023, 3, 4 + i),
            )
            for i in range(5)
        ]

        label = structural_label(cluster)

        assert "Aspiring Drag Queens" in label
        assert "Mar 2023" in label

    def test_dominant_channel_wins_over_a_minority_channel(self) -> None:
        """The label names the channel most members came from."""
        cluster = [
            _frag(f"maj-{i}", "messages", channel="Aspiring Drag Queens")
            for i in range(5)
        ]
        cluster.append(_frag("min-0", "messages", channel="Side Chat"))

        assert "Aspiring Drag Queens" in structural_label(cluster)
        assert "Side Chat" not in structural_label(cluster)

    def test_falls_back_to_conversation_id_then_interlocutor(self) -> None:
        """Without a channel, other source identity fields are used."""
        by_conversation = [
            _frag("c-0", "messages", conversation_id="conv-alpha"),
        ]
        by_interlocutor = [
            _frag("i-0", "messages", interlocutor="Dana"),
        ]

        assert "conv-alpha" in structural_label(by_conversation)
        assert "Dana" in structural_label(by_interlocutor)

    def test_label_is_non_empty_when_every_member_lacks_a_channel(self) -> None:
        """Platform plus date span still names the cluster.

        The boundary the demo vault would hit if channel were ever
        unpopulated: there must be no path to an empty label.
        """
        cluster = [
            _frag(
                f"p-{i}",
                "messages",
                platform=SourcePlatform.EMAIL,
                authored_at=datetime(2021, 7, 2 + i),
            )
            for i in range(4)
        ]

        label = structural_label(cluster)

        assert label
        assert "Email" in label
        assert "Jul 2021" in label

    def test_blank_channel_string_is_ignored(self) -> None:
        """A whitespace-only channel is not an identity — fall through."""
        cluster = [_frag("b-0", "messages", channel="   ")]

        assert "Discord" in structural_label(cluster)

    def test_single_member_cluster_produces_a_single_month_span(self) -> None:
        """Exactly one member: the span is that one month, not a range."""
        cluster = [
            _frag(
                "solo",
                "messages",
                channel="Aspiring Drag Queens",
                authored_at=datetime(2023, 3, 15),
            ),
        ]

        assert structural_label(cluster) == "Aspiring Drag Queens, Mar 2023"

    def test_span_within_one_year_shows_both_months_once(self) -> None:
        """A same-year range collapses to one trailing year."""
        cluster = [
            _frag(
                "s-0", "messages", channel="Studio", authored_at=datetime(2023, 3, 1)
            ),
            _frag(
                "s-1", "messages", channel="Studio", authored_at=datetime(2023, 8, 1)
            ),
        ]

        assert structural_label(cluster) == "Studio, Mar-Aug 2023"

    def test_span_across_years_shows_both_years(self) -> None:
        """A cross-year range names both endpoints in full."""
        cluster = [
            _frag(
                "y-0", "messages", channel="Studio", authored_at=datetime(2023, 3, 1)
            ),
            _frag(
                "y-1", "messages", channel="Studio", authored_at=datetime(2024, 8, 1)
            ),
        ]

        assert structural_label(cluster) == "Studio, Mar 2023-Aug 2024"

    def test_empty_cluster_still_returns_a_non_empty_label(self) -> None:
        """The never-empty contract has no exceptions, not even for []."""
        assert structural_label([])


# ---- Titles ----


class TestWikiSafe:
    """A placeholder or model name must not break a ``[[...]]`` link."""

    def test_wiki_link_hostile_characters_become_spaces(self) -> None:
        """Brackets, pipes, hashes and carets are replaced, words kept apart."""
        assert wiki_safe("Chat [dev]|main#top^x") == "Chat dev main top x"

    def test_placeholder_from_a_hostile_channel_is_link_safe(self) -> None:
        """The structural label reads operator-controlled source metadata."""
        label = structural_label([_frag("w-0", "x", channel="Chat [dev]|main")])

        assert not set(label) & set("[]|#^")
        assert "Chat dev main" in label


# ---- Descriptions ----


class TestClusterDescription:
    """One-line, always-populated cluster descriptions."""

    def test_description_is_never_empty(self) -> None:
        """The defect: 212 of 214 linker pages shipped ``description: ''``."""
        cluster = [_frag("d-0", "the and of")]

        assert cluster_description(cluster).strip()

    def test_description_names_count_source_and_span(self) -> None:
        """The line carries the facts an operator needs to triage a page."""
        cluster = [
            _frag(
                f"n-{i}",
                "messages",
                channel="Aspiring Drag Queens",
                authored_at=datetime(2023, 3, 4 + i),
            )
            for i in range(12)
        ]
        description = cluster_description(cluster)

        assert "12 fragments" in description
        assert "Aspiring Drag Queens" in description
        assert "Mar 2023" in description

    def test_description_names_no_title_word(self) -> None:
        """The TF-IDF "recurring terms" tail is gone (#2159)."""
        cluster = [_frag(f"t-{i}", "garden harvest") for i in range(3)]

        description = cluster_description(cluster)

        assert "garden" not in description
        assert description == "3 fragments from Discord, Mar 2023."

    def test_single_member_description_uses_the_singular(self) -> None:
        """Exactly one member reads as '1 fragment', not '1 fragments'."""
        cluster = [_frag("s-0", "messages", channel="Studio")]

        assert "1 fragment " in cluster_description(cluster)

    def test_description_is_a_single_line(self) -> None:
        """A frontmatter scalar must not carry embedded newlines."""
        cluster = [_frag("l-0", "messages", channel="Studio\nInjected")]

        assert "\n" not in cluster_description(cluster)

    def test_empty_cluster_description_is_still_non_empty(self) -> None:
        """The never-empty contract holds for the degenerate input too."""
        assert cluster_description([]).strip()


# ---- Within-run uniqueness ----


class TestDisambiguate:
    """Titles must be unique within one detection run."""

    def test_titles_are_unique_within_one_detection_run(self) -> None:
        """Colliding titles are separated, so wiki-links stay unambiguous.

        ``assign_fragments_to_eddies`` writes ``[[<title>]]`` on every
        member fragment. Two eddies sharing a title means thousands of
        fragments linking to whichever page Obsidian resolves first.
        """
        titles = ["Garden Harvest", "Garden Harvest", "Recital Notes"]

        result = disambiguate(titles)

        assert len(set(result)) == len(result)
        assert result[0] == "Garden Harvest"

    def test_order_and_first_occurrence_are_preserved(self) -> None:
        """The first claimant keeps the bare title; later ones are suffixed."""
        assert disambiguate(["A", "B", "A", "A"]) == ["A", "B", "A (2)", "A (3)"]

    def test_a_generated_suffix_never_collides_with_a_real_title(self) -> None:
        """A pre-existing 'A (2)' does not get silently duplicated."""
        result = disambiguate(["A", "A (2)", "A"])

        assert len(set(result)) == 3
        assert result == ["A", "A (2)", "A (3)"]

    def test_empty_input_returns_empty_list(self) -> None:
        """Nothing in, nothing out."""
        assert disambiguate([]) == []

    def test_disambiguated_titles_survive_filename_sanitisation(self) -> None:
        """The suffix must still differ after the writer strips punctuation.

        ``creek.vault.writer._sanitize_title`` drops every non-word,
        non-space, non-hyphen character, so a suffix made only of
        punctuation would collapse back into a collision on disk.
        """
        from creek.vault.writer import _sanitize_title

        result = disambiguate(["Garden Harvest"] * 3)

        assert len({_sanitize_title(t) for t in result}) == 3
