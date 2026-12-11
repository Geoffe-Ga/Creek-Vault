"""Tests for the one definition of a fragment's embedding text and hash (#2206).

:mod:`creek.embedding_text` is where the text Creek embeds for a fragment,
and the hash that says whether a cached vector is still fresh, are defined.
These tests pin the two recipes, the body excerpt's whitespace and cut rules,
the hash, and that the module stays importable from every layer: it pulls in
nothing from ``creek.link``, ``creek.vault`` or an optional dependency.
"""

from __future__ import annotations

import ast
import hashlib
import tracemalloc
from pathlib import Path
from typing import Final

import pytest

from creek import embedding_text as embedding_text_module
from creek.embedding_text import (
    EMBEDDING_BODY_MAX_CHARS,
    EmbeddingRecipe,
    body_excerpt,
    embedding_hash,
    embedding_text,
)

_LIMIT: Final[int] = EMBEDDING_BODY_MAX_CHARS
"""Shorthand for the excerpt's character limit in the table below."""

_WORD: Final[str] = "abcd"
"""A four-letter word: ``_WORD + " "`` is five characters, which divides 1,000."""


def test_the_body_limit_is_one_thousand_characters() -> None:
    """The excerpt limit is the spec's number, counted in characters."""
    assert EMBEDDING_BODY_MAX_CHARS == 1000


def test_title_recipe_returns_the_title_byte_for_byte() -> None:
    """``TITLE`` is today's text: the title, untouched, whatever the body."""
    title = "  messages \t"

    text = embedding_text(
        title, "**ana**: the river was high today", EmbeddingRecipe.TITLE
    )

    assert text == title


def test_title_and_body_recipe_joins_title_and_collapsed_excerpt() -> None:
    """The title, a blank line, then the body with its whitespace collapsed."""
    text = embedding_text(
        "messages",
        "**ana**: the  river\nwas high today",
        EmbeddingRecipe.TITLE_AND_BODY,
    )

    assert text == "messages\n\n**ana**: the river was high today"


@pytest.mark.parametrize("body", ["", "   \n", "\t\r\n \N{NO-BREAK SPACE}"])
def test_an_empty_body_gives_the_same_text_under_both_recipes(body: str) -> None:
    """With nothing to excerpt, ``TITLE_AND_BODY`` is the title alone."""
    title = "An empty note"

    with_body = embedding_text(title, body, EmbeddingRecipe.TITLE_AND_BODY)

    assert with_body == title
    assert with_body == embedding_text(title, body, EmbeddingRecipe.TITLE)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param("short body", "short body", id="shorter-than-the-limit"),
        pytest.param("x" * _LIMIT, "x" * _LIMIT, id="exactly-at-the-limit"),
        pytest.param(
            (_WORD + " ") * (_LIMIT // 5),
            ((_WORD + " ") * (_LIMIT // 5)).rstrip(),
            id="collapses-to-under-the-limit",
        ),
        pytest.param(
            "y" * (_LIMIT - 1) + " tail",
            "y" * (_LIMIT - 1),
            id="limit-falls-just-after-a-space",
        ),
        pytest.param(
            "z" * _LIMIT + " tail",
            "z" * _LIMIT,
            id="limit-falls-on-a-space",
        ),
        pytest.param(
            "head " + "w" * _LIMIT,
            "head",
            id="cut-inside-a-word",
        ),
        pytest.param("n" * (_LIMIT + 50), "n" * _LIMIT, id="no-spaces-at-all"),
        pytest.param(
            "é" * (_LIMIT + 1),
            "é" * _LIMIT,
            id="multi-byte-counted-in-characters",
        ),
        pytest.param(
            "  lead\n\n\ttrail  ",
            "lead trail",
            id="ends-stripped-and-runs-collapsed",
        ),
    ],
)
def test_body_excerpt(body: str, expected: str) -> None:
    """The excerpt collapses whitespace, then cuts at the limit on a word boundary."""
    excerpt = body_excerpt(body)

    assert excerpt == expected
    assert len(excerpt) <= EMBEDDING_BODY_MAX_CHARS


def test_a_long_body_is_cut_back_to_the_last_whole_word() -> None:
    """A word the limit would split is dropped whole, not kept as a stub."""
    words = _LIMIT // len(_WORD + " ")
    # "x " shifts every word by two, so the limit lands mid-way through the last.
    body = "x " + (_WORD + " ") * words + "overflowing words"

    excerpt = body_excerpt(body)

    assert excerpt == ("x " + (_WORD + " ") * (words - 1)).rstrip()


def test_the_excerpt_counts_characters_not_bytes() -> None:
    """A thousand two-byte characters fill the limit; their bytes do not."""
    excerpt = body_excerpt("é" * (_LIMIT + 1))

    assert len(excerpt) == _LIMIT
    assert len(excerpt.encode("utf-8")) == 2 * _LIMIT


def _collapse_whole_body(body: str) -> str:
    """The excerpt as first written: collapse every word, then cut (reference)."""
    collapsed = " ".join(body.split())
    if len(collapsed) <= _LIMIT or collapsed[_LIMIT] == " ":
        return collapsed[:_LIMIT]
    head = collapsed[:_LIMIT]
    boundary = head.rfind(" ")
    return head if boundary < 0 else head[:boundary]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("a " * (_LIMIT // 2), id="exactly-the-limit-of-one-letter-words"),
        pytest.param("a " * (_LIMIT // 2 + 1), id="one-word-past-the-limit"),
        pytest.param("a " * (_LIMIT // 2 + 2), id="two-words-past-the-limit"),
        pytest.param("a" + " b" * _LIMIT, id="limit-lands-on-a-space"),
        pytest.param("kiln " * 8_000, id="forty-kilobytes-of-words"),
        pytest.param("\u2003a\x1cb\u3000" * 600, id="unicode-whitespace"),
        pytest.param("x" * 3 * _LIMIT + " tail", id="one-word-longer-than-the-limit"),
    ],
)
def test_the_excerpt_equals_collapsing_the_whole_body(body: str) -> None:
    """Collapsing only the words the excerpt can reach changes no excerpt."""
    assert body_excerpt(body) == _collapse_whole_body(body)


def test_a_long_body_is_not_split_into_every_word() -> None:
    """A 40 KB body costs about its own size, not a string object per word.

    Splitting the whole body built one object per word (about 0.5 MB for
    8,000 words), which pushed the link pass's peak past its bound on
    Python 3.11 (#2206).
    """
    body = "kiln " * 8_000
    tracemalloc.start()
    try:
        body_excerpt(body)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 3 * len(body)


def test_embedding_hash_is_sha256_of_the_utf8_text() -> None:
    """The freshness hash is today's: SHA-256 hex of the UTF-8 encoding."""
    text = "Rivière\n\nhigh water"

    assert embedding_hash(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_embedding_hash_separates_the_two_recipes() -> None:
    """Same title, different bodies: one ``TITLE`` hash, two body-aware hashes."""
    title = "messages"
    first, second = "the river was high", "the bridge was out"

    by_title = {
        embedding_hash(embedding_text(title, body, EmbeddingRecipe.TITLE))
        for body in (first, second)
    }
    by_body = {
        embedding_hash(embedding_text(title, body, EmbeddingRecipe.TITLE_AND_BODY))
        for body in (first, second)
    }

    assert len(by_title) == 1
    assert len(by_body) == 2
    assert by_title.isdisjoint(by_body)


def test_the_module_imports_no_stage_and_no_optional_dependency() -> None:
    """Importable from the vault package and the link stage alike, with base deps."""
    source = Path(embedding_text_module.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)

    assert imported <= {"__future__", "enum", "hashlib", "typing"}
