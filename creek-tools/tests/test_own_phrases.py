"""Which phrases count as the writer's own (#2569)."""

from __future__ import annotations

import pytest

from creek.generate.lexicon import LexiconGenerator
from creek.generate.own_phrases import count_phrases, written_words
from creek.generate.voice import VoicePatternExtractor

POST = (
    "[![A lantern](https://cdn.example.com/a.png)](https://notes.example.com/p/1)\n\n"
    "The orchard gate stood open. Read [the first part](https://notes.example.com/p/2) "
    "or https://notes.example.com/p/3, and it\u2019s in the orchard gate post.\n"
)


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("See [the gate](https://notes.example.com/p/2).", "see the gate"),
        ('A [gate](https://example.com "Its title") here', "a gate here"),
        ("![a lantern](https://cdn.example.com/a.png) lit", "lit"),
        ("[![pic](https://a.example.com/x.png)](https://b.example.com) end", "end"),
        ("![[lantern.png]] lit", "lit"),
        ("[[frag-01|the gate]] and [[Orchard]]", "the gate and orchard"),
        ("Go to www.example.com/p?x=1 now", "go to now"),
        ("Go to notes.example.com now", "go to now"),
        ("Write me@example.com today", "write today"),
        ('<img src="a.png" width="3"> lit', "lit"),
        ("it\u2019s done, isn't it", "it's done isn't it"),
        ("Le caf\u00e9 du coin", "le caf\u00e9 du coin"),
        ("I came. Then I left.", "i came then i left"),
        ("if a < b and c > d", "if a b and c d"),
    ],
)
def test_words_are_what_a_reader_sees(text: str, words: str) -> None:
    """A link counts by its words, and an address by nothing."""
    assert " ".join(written_words(text)) == words


def test_a_phrase_of_small_words_is_nobodys_own() -> None:
    """Every writer says "in the" and "it's not"."""
    counts = count_phrases(
        ["in the gate, it's not, they've been, isn't it, shouldn't we, can't"], 2, 2
    )

    assert set(counts) == {"the gate", "gate it's"}


def test_a_profile_leans_on_no_address() -> None:
    """Four of five profiles named the writer's own web address."""
    found = VoicePatternExtractor().extract_patterns([POST, POST])

    assert "orchard gate" in found.recurring_phrases
    assert not [p for p in found.recurring_phrases if "http" in p or "example" in p]
    assert "in the" not in found.recurring_phrases


def test_the_glossary_lists_no_address() -> None:
    """Most of its distinctive phrases were pieces of one."""
    counted = count_phrases([POST, POST, POST], *LexiconGenerator().ngram_range)

    assert counted["orchard gate"] == 6
    assert not [p for p in counted if "http" in p or "example" in p or "png" in p]
