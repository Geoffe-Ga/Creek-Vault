"""The first words of a note, which the pages written about it quote."""

from __future__ import annotations

import pytest

from creek.opening_words import cut_on_a_word, opening_words, plain_lines


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "# Seeds\n\nI saved seed.\n\nThe jar is labelled.",
            "I saved seed. The jar is labelled.",
        ),
        ("# Only a heading", "Only a heading"),
        ("![[scan.png]]\n\nThe lantern hung low.", "The lantern hung low."),
        ("See [[2026-12-20-Seeds|Seeds]] and [[Compost]].", "See Seeds and Compost."),
        ("- [ ] **water** the bed", "water the bed"),
        ("![[scan.png]]\n\n", ""),
    ],
)
def test_the_words_of_a_note(body: str, expected: str) -> None:
    """Headings, embeds, link brackets and marks are not a note's words."""
    assert opening_words(body, 280) == expected


def test_a_long_note_ends_on_a_word() -> None:
    """The limit counts the closing mark, and never cuts a word in two."""
    words = opening_words("one two three four", 10)

    assert words == "one two…"
    assert len(words) <= 10


def test_a_cut_without_a_space_is_hard() -> None:
    """One long word is cut where it has to be."""
    assert cut_on_a_word("aaaaaaaaaa", 4) == "aaaa"


def test_plain_lines_collapse_their_spaces() -> None:
    """Each line of words comes back once, empty ones left out."""
    assert plain_lines("> a   b\n\n* c") == ["a b", "c"]
