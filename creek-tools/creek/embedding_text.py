"""The one definition of the text Creek embeds for a fragment, and its hash (#2206).

A fragment's embedding used to be computed from its title alone, so the many
fragments a chat export files under one title (a channel-day, a conversation,
or every Discord fragment of an older ingest titled ``messages``) all embedded
to one vector (epic #2188). This module is where the embedding input is
defined, in two recipes:

* :attr:`EmbeddingRecipe.TITLE`: the title, byte for byte. What every hosted
  route embeds until the owner decides what may leave a vault (#2314).
* :attr:`EmbeddingRecipe.TITLE_AND_BODY`: the title, a blank line, then a
  bounded excerpt of the body (:func:`body_excerpt`). What the local route
  embeds (#2313): nothing leaves the vault on it.

and the freshness hash a cached vector is checked against
(:func:`embedding_hash`). :func:`fragment_text` is the one place a fragment's
title becomes embedding text (#2312): no other module hands a title to a text
builder, a hash or an embedder. Both the vault index (:mod:`creek.vault.index`),
which records each fragment's hash under both recipes, and the link stage
(:mod:`creek.link.embeddings`) call these functions; nothing else computes
either value.

The module imports nothing from ``creek.link`` or ``creek.vault`` and no
optional dependency, so every vault write can import it without pulling the
link stage in behind it. The excerpt is cut in characters, not tokens: the
managed image carries no tokenizer.
"""

from __future__ import annotations

import hashlib
from enum import StrEnum
from typing import Final, Protocol

EMBEDDING_BODY_MAX_CHARS: Final[int] = 1000
"""Most characters of the body an embedding input carries.

About 256 tokens of English, which is the local model's own window.
"""

_TITLE_BODY_SEPARATOR: Final[str] = "\n\n"
"""What joins the title to the body excerpt: one blank line."""

_WORD_SEPARATOR: Final[str] = " "
"""The single space every run of whitespace collapses to."""

_MOST_WORDS_NEEDED: Final[int] = EMBEDDING_BODY_MAX_CHARS // 2 + 1
"""The most leading words that can decide an excerpt.

Every word is at least one character and every word after the first brings a
separator, so this many words already collapse to more than
:data:`EMBEDDING_BODY_MAX_CHARS` characters: the character just past the limit
is fixed by them, and no later word can change the excerpt. Splitting off only
these keeps a long body from becoming one string object per word (#2206).
"""


class Titled(Protocol):
    """Anything carrying a fragment's title: a fragment, or one read from its file."""

    @property
    def title(self) -> str:
        """The fragment's title."""


class EmbeddingRecipe(StrEnum):
    """Which text of a fragment is embedded."""

    TITLE = "title"
    """The title alone, byte for byte."""

    TITLE_AND_BODY = "title_and_body"
    """The title, a blank line, and the body excerpt."""


def body_excerpt(body: str) -> str:
    """Return the bounded, whitespace-collapsed excerpt of *body* that is embedded.

    Every run of whitespace becomes one space and the ends are stripped. When
    the result is longer than :data:`EMBEDDING_BODY_MAX_CHARS` characters it
    is cut there, and when the cut falls inside a word it moves back to the
    last space; a body with no space before the limit is cut hard.

    Args:
        body: The fragment body, as the file holds it.

    Returns:
        At most :data:`EMBEDDING_BODY_MAX_CHARS` characters; empty for an
        empty or whitespace-only body.
    """
    words = body.split(None, _MOST_WORDS_NEEDED)
    collapsed = _WORD_SEPARATOR.join(words[:_MOST_WORDS_NEEDED])
    limit = EMBEDDING_BODY_MAX_CHARS
    if len(collapsed) <= limit or collapsed[limit] == _WORD_SEPARATOR:
        return collapsed[:limit]
    head = collapsed[:limit]
    boundary = head.rfind(_WORD_SEPARATOR)
    return head if boundary < 0 else head[:boundary]


def embedding_text(title: str, body: str, recipe: EmbeddingRecipe) -> str:
    """Return the exact text the embedding model encodes for one fragment.

    Args:
        title: The fragment title.
        body: The fragment body; ignored by :attr:`EmbeddingRecipe.TITLE`.
        recipe: Which text to build.

    Returns:
        The title under :attr:`EmbeddingRecipe.TITLE`. Under
        :attr:`EmbeddingRecipe.TITLE_AND_BODY`, the title, a blank line and
        :func:`body_excerpt`, or the title alone when the excerpt is empty,
        so such a fragment has the same text under both recipes.
    """
    if recipe is EmbeddingRecipe.TITLE:
        return title
    excerpt = body_excerpt(body)
    return f"{title}{_TITLE_BODY_SEPARATOR}{excerpt}" if excerpt else title


def embedding_hash(text: str) -> str:
    """Return the freshness hash of an embedding input.

    Args:
        text: The exact string the embedding consumes (or consumed).

    Returns:
        The lowercase SHA-256 hex digest of the UTF-8 encoding of *text*.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fragment_text(fragment: Titled, body: str, recipe: EmbeddingRecipe) -> str:
    """Return the text embedded for *fragment* under *recipe* (#2312).

    Args:
        fragment: The fragment, or anything carrying its title.
        body: The fragment body; ignored by :attr:`EmbeddingRecipe.TITLE`.
        recipe: Which text to build.

    Returns:
        :func:`embedding_text` of the fragment's title and *body*.
    """
    return embedding_text(fragment.title, body, recipe)


def fragment_embedding_text(fragment: Titled) -> str:
    """Return the :attr:`EmbeddingRecipe.TITLE` text of *fragment*: its title.

    The text a reader with no body in hand embeds, and the hash a title-recipe
    row holds.

    Args:
        fragment: The fragment, or anything carrying its title.

    Returns:
        The exact string passed to the embedder under the title recipe.
    """
    return fragment_text(fragment, "", EmbeddingRecipe.TITLE)
