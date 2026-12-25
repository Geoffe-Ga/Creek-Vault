"""Deterministic cluster labels for the linker: placeholders and uniqueness.

Both detectors (:mod:`creek.link.eddies` and :mod:`creek.link.threads`)
need the same things once they have a set of member fragments: a
placeholder title, a one-line description, and a guarantee that a title
does not collide with another cluster from the same run. This module is
the single home for that logic, and for the small text helpers the two
detectors previously carried in duplicate.

Why it exists as its own module
-------------------------------

Cluster *names* are a semantic judgment, and since #2159 (epic #2155) only a
model makes them: :mod:`creek.link.cluster_names` asks one, within the
privacy-tier ceiling. Nothing here scores words. What stays is deterministic:

*A structural placeholder.* :func:`structural_label` names a cluster from
where its members came from (the dominant channel, conversation or
interlocutor, falling back to the platform) and the date span they cover. It
is the title a page carries, beside a ``needs-name`` tag, until a model names
it; it is never presented as a topic.

*Uniqueness.* :func:`disambiguate` separates titles that would otherwise
collide, because the eddy assigner interpolates a title straight into a
``[[...]]`` wiki-link; two clusters sharing a name means every member
fragment links to whichever page resolves first.

The small text helpers (:func:`tokenize`, :func:`content_words`,
:data:`STOPWORDS`) stay for the author desk's lexical checks, which import
them from here.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING

from creek.time import effective_authored_date
from creek.vault.links import link_safe_name

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from datetime import date

    from creek.models import Fragment

MIN_TITLE_WORD_LEN = 3

_UNKNOWN_SOURCE = "Unsourced"
_UNTITLED = "Untitled"

_WORD_RE = re.compile(r"[a-z]+")
_WHITESPACE_RE = re.compile(r"\s+")

# Month names are spelled out rather than taken from ``strftime("%b")``
# so the label is identical under every locale.
_MONTH_ABBR = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "did",
        "do",
        "does",
        "doing",
        "don",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "herself",
        "him",
        "himself",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "just",
        "me",
        "more",
        "most",
        "my",
        "myself",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "ours",
        "ourselves",
        "out",
        "over",
        "own",
        "s",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "t",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "themselves",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "you",
        "your",
        "yours",
        "yourself",
        "yourselves",
    },
)


# ---- Text helpers ----


def tokenize(text: str) -> list[str]:
    """Tokenise *text* into lowercase alphabetic words.

    Args:
        text: Input string to tokenise.

    Returns:
        A list of lowercase word tokens (no punctuation, no digits).
    """
    return _WORD_RE.findall(text.lower())


def content_words(text: str) -> list[str]:
    """Extract content words from *text* (no stopwords, length-filtered).

    Args:
        text: Input string.

    Returns:
        A list of lowercase content words suitable for title heuristics.
    """
    return [
        w for w in tokenize(text) if w not in STOPWORDS and len(w) >= MIN_TITLE_WORD_LEN
    ]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length vectors.

    Args:
        a: First vector.
        b: Second vector.

    Returns:
        Cosine similarity in ``[-1.0, 1.0]``; ``0.0`` if either vector
        has zero norm.
    """
    import numpy as np  # lazy: numpy lives in the [embeddings] extra

    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if 0.0 in (na, nb):
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


def _collapse(text: str) -> str:
    """Collapse all whitespace runs in *text* to single spaces and strip.

    Args:
        text: Input string, possibly carrying newlines or double spaces.

    Returns:
        A single-line, single-spaced, stripped string.
    """
    return _WHITESPACE_RE.sub(" ", text).strip()


def wiki_safe(text: str) -> str:
    """Make *text* safe to interpolate into an Obsidian ``[[wiki-link]]``.

    A character that would end the link, turn the rest into an alias or
    address a heading, or that no file can have in its name, is replaced with
    a space rather than deleted, keeping word boundaries intact
    (:func:`creek.vault.links.link_safe_name`).

    Args:
        text: Candidate link target.

    Returns:
        A single-line string a page can be saved under and linked by.
    """
    return link_safe_name(text)


# ---- Structural labels ----


def _source_identity(fragment: Fragment) -> str:
    """Return the most specific source identity available for *fragment*.

    Args:
        fragment: The fragment to describe.

    Returns:
        The channel, else the conversation id, else the interlocutor,
        else the platform name in title case. Never empty.
    """
    src = fragment.source
    for candidate in (src.channel, src.conversation_id, src.interlocutor):
        if candidate and candidate.strip():
            return candidate.strip()
    return str(src.platform).replace("_", " ").title()


def _dominant_source(cluster: Sequence[Fragment]) -> str:
    """Return the source identity shared by most of *cluster*.

    Args:
        cluster: Member fragments (may be empty).

    Returns:
        The most common source identity, ties broken alphabetically for
        determinism; a placeholder when the cluster is empty.
    """
    counts = Counter(_source_identity(f) for f in cluster)
    if not counts:
        return _UNKNOWN_SOURCE
    best = max(counts.values())
    return min(name for name, seen in counts.items() if seen == best)


def _month_of(day: date) -> str:
    """Return the locale-independent three-letter month name for *day*.

    Args:
        day: The date to name.

    Returns:
        A month abbreviation such as ``"Mar"``.
    """
    return _MONTH_ABBR[day.month - 1]


def _date_span(cluster: Sequence[Fragment]) -> str:
    """Describe the period *cluster* covers, at month granularity.

    Buckets on :func:`creek.time.effective_authored_date` so the span
    reflects when the content was authored rather than when Creek
    happened to ingest it.

    Args:
        cluster: Member fragments (may be empty).

    Returns:
        ``"Mar 2023"`` for a single month, ``"Mar-Aug 2023"`` within one
        year, ``"Mar 2023-Aug 2024"`` across years, and ``""`` for an
        empty cluster.
    """
    if not cluster:
        return ""
    dates = [effective_authored_date(f) for f in cluster]
    first, last = min(dates), max(dates)
    if (first.year, first.month) == (last.year, last.month):
        return f"{_month_of(first)} {first.year}"
    if first.year == last.year:
        return f"{_month_of(first)}-{_month_of(last)} {last.year}"
    return f"{_month_of(first)} {first.year}-{_month_of(last)} {last.year}"


def structural_label(cluster: Sequence[Fragment]) -> str:
    """Name *cluster* from its structure: the placeholder before a model names it.

    No word in a member's title or body is read. The label is the dominant
    source identity plus the date span, e.g. ``"Aspiring Drag Queens, Mar
    2023"``: a factual description of where and when, which a page carries
    beside the ``needs-name`` tag until a model names it (#2159). It also
    names a clustering domain in the splitter's discard warnings.

    Args:
        cluster: Member fragments (may be empty).

    Returns:
        A non-empty, wiki-link-safe label.
    """
    source = _dominant_source(cluster)
    span = _date_span(cluster)
    label = f"{source}, {span}" if span else source
    return wiki_safe(label) or _UNTITLED


# ---- Descriptions and uniqueness ----


def cluster_description(cluster: Sequence[Fragment]) -> str:
    """Return a one-line, never-empty description of *cluster*.

    Generated eddy and thread pages historically shipped
    ``description: ''`` because neither detector ever supplied one. The
    line here carries what an operator needs to triage a page without
    opening it, all of it counted rather than judged: how many fragments,
    where they came from, and when. The "recurring terms" tail it used to
    carry was TF-IDF over titles and is gone with it (#2159).

    Args:
        cluster: Member fragments (may be empty).

    Returns:
        A single-line, non-empty sentence safe to serialise as a YAML
        frontmatter scalar.
    """
    count = len(cluster)
    noun = "fragment" if count == 1 else "fragments"
    head = f"{count} {noun} from {_dominant_source(cluster)}"
    span = _date_span(cluster)
    if span:
        head = f"{head}, {span}"
    return _collapse(f"{head}.")


def disambiguate(titles: Sequence[str], taken: Iterable[str] = ()) -> list[str]:
    """Make *titles* unique within one detection run, preserving order.

    The first claimant of a title keeps it bare; every later collision
    gains a ``" (n)"`` suffix, incrementing until the result is free —
    so a title that already looks like a suffixed one cannot be
    duplicated. The suffix survives
    :func:`creek.vault.writer._sanitize_title`, which strips punctuation
    but keeps the digit, so the generated page filenames stay distinct
    too.

    This matters because the eddy assigner writes ``[[<title>]]`` onto
    every member fragment: two clusters sharing a title would send both
    memberships to whichever page Obsidian resolved first.

    Args:
        titles: Candidate titles, in emission order.
        taken: Titles other pages have. Compared without regard to case, as
            Obsidian and most file systems compare names.

    Returns:
        A list of the same length, in the same order, with no duplicates.
    """
    seen = {title.casefold() for title in taken}
    result: list[str] = []
    for title in titles:
        candidate = title
        suffix = 2
        while candidate.casefold() in seen:
            candidate = f"{title} ({suffix})"
            suffix += 1
        seen.add(candidate.casefold())
        result.append(candidate)
    return result
