"""What an erasure leaves of the pages Creek wrote from a note (#2614).

The reference scrub takes a note's id and the links to it out of every page.
These pages also hold the note's own words, or a model's sentence about it:

* a **draft** saved before #2614 keeps its whole prompt, and so the text of
  every note it was written from. The prompt goes and the draft stays, since
  the owner may have worked on it;
* a voice **skill** loses the passages it quotes from the note;
* a **decision** is written from one note, and goes with it;
* a **compost note** about the note goes with it. One about a thread or a
  project goes with its last note, and until then loses the one erased;
* a **compiled page** loses each claim that cites the note, and goes when it
  has no other;
* a weekly or monthly **phase map** saved before #2615 names an intimate note
  by its title alone, which says nothing of whose it is, so all such titles go;
* a **register summary** loses the title beside an id already erased;
* the **compost report** keeps its links in a form the scrub can read;
* a ``creek lint`` or ``creek state`` **report** goes whole, whatever it names
  (#2631). It holds titles, file names and lines a model wrote, and records
  nowhere which notes they came from, so no line can be told from another.

A page is known by its ``type:``, wherever it was moved. One that an earlier
purge left with ``[purged]`` for an id is treated as that purge should have.

This module only decides. :class:`~creek.purge.engine.PurgeEngine` owns the
walk, the containment check, the dry run and the record of what was deleted.
"""

from __future__ import annotations

import re
from itertools import compress
from typing import TYPE_CHECKING, Final

import frontmatter

from creek.vault.reader import FRONTMATTER_LOAD_ERRORS

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

NOT_WALKED: Final[frozenset[str]] = frozenset({"00-Creek-Meta", "01-Fragments"})
"""Top-level folders that hold none of these pages: Creek's records, and notes."""

REPORT_FOLDERS: Final[tuple[str, ...]] = (
    "00-Creek-Meta/Processing-Log",
    "00-Creek-Meta/State",
)
"""Where ``creek lint`` and ``creek state`` write their reports."""

_REPORTS: Final[tuple[str, ...]] = (
    "00-Creek-Meta/Processing-Log/lint-*.md",
    "00-Creek-Meta/State/[0-9]*-W*.md",
    "00-Creek-Meta/State/latest*.md",
)
"""What the two commands call them, with room for what a sync tool adds."""

_PURGED: Final[str] = "purged"
"""``[purged]``, as :func:`_bare` returns what an earlier purge left for an id."""

_TOO_DEEP: Final[tuple[type[Exception], ...]] = (RecursionError, MemoryError)
"""What a hostile header can raise, beside what a malformed one does."""

_HEADER: Final[re.Pattern[str]] = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(?P<yaml>.*?)^---[ \t]*\r?$", re.DOTALL | re.MULTILINE
)
_TYPE: Final[re.Pattern[str]] = re.compile(
    r"^type:[ \t]*[\"']?(?P<type>[\w-]+)[\"']?[ \t]*\r?$", re.MULTILINE
)

_PROMPT: Final[re.Pattern[str]] = re.compile(
    r"^prompt:.*\n(?:[ \t].*\n|\r?\n)*", re.MULTILINE
)
"""A draft's ``prompt:`` and every line of its value, which YAML indents."""

_EXEMPLAR: Final[re.Pattern[str]] = re.compile(
    r"^> \*\*.*\*\* \(`(?P<id>[^`\n]+)`\)[ \t]*\r?\n(?:>.*(?:\n|\Z))*(?:\r?\n)?",
    re.MULTILINE,
)
"""A quoted passage in a skill, from the line that names its note to its end."""

_TITLE_ONLY: Final[re.Pattern[str]] = re.compile(
    r"^- (?!.*\[\[)(?!(?:frag-[\w-]+|\[purged\]) \().*(?=\(phase: [\w-]+\)[ \t]*\r?$)",
    re.MULTILINE,
)
"""A phase map's line for a note, where it is neither a link nor an id."""

_SHOWN: Final[re.Pattern[str]] = re.compile(r"\[\[\[purged\]\|(?:[^\[\]]*|.*?)\]\]")
"""A link whose id was erased, with the title that stood beside it."""

_REPORT_LINK: Final[re.Pattern[str]] = re.compile(
    r"^(?P<to>- \[\[[^\[\]|\n]+\|)(?P<title>.*)\]\](?=[ \t]*\r?$)", re.MULTILINE
)
"""A line of the compost report."""

_DECISION_SOURCE: Final[re.Pattern[str]] = re.compile(
    r"^## Source Fragments[ \t]*\r?\n\s*- (?P<id>.*)$", re.MULTILINE | re.IGNORECASE
)
"""The first line under the heading, which says whose decision a page is."""

_COMPOST_SOURCES: Final[frozenset[str]] = frozenset(
    {"original_fragment", "original_thread", "original_project"}
)
"""The keys of a compost note Creek wrote. One the owner saved has none."""

_ENERGY: Final[re.Pattern[str]] = re.compile(
    r"(?<=^## What energy remains\n)(?P<said>.*?)(?=^## Related Fragments$)",
    re.MULTILINE | re.DOTALL,
)
_NAMED_ID: Final[re.Pattern[str]] = re.compile(r"frag-[\w-]+|\[purged\]")

_CLAIM: Final[re.Pattern[str]] = re.compile(
    r"\s*(?P<said>.*?)[ \t]*\[\^(?P<id>[^\]\n]+)\][ \t]*\r?$", re.DOTALL | re.MULTILINE
)
"""A compiled claim, with what stands before it and cites nothing."""

_FOOTNOTES: Final[re.Pattern[str]] = re.compile(r"^\[\^[^\]\n]+\]:", re.MULTILINE)


def is_report(page: Path) -> bool:
    """Whether a page is a report of ``creek lint`` or ``creek state``.

    Args:
        page: A page in one of :data:`REPORT_FOLDERS`.

    Returns:
        Whether its name is one the two commands give.
    """
    return any(page.match(name) for name in _REPORTS)


def without_the_erased(data: bytes, erased: frozenset[str]) -> bytes | None:
    """Return one page without the words of the notes being erased.

    Args:
        data: The page's bytes.
        erased: The ids of the notes.

    Returns:
        What to leave of it: *data* itself when it holds none of their words,
        or ``None`` when the whole page goes.
    """
    text = data.decode("utf-8", errors="surrogateescape")
    header = _HEADER.match(text)
    kind = _TYPE.search(header["yaml"]) if header is not None else None
    clean = _CLEANERS.get(kind["type"]) if kind is not None else None
    if clean is None:
        return data
    kept = clean(_SHOWN.sub("[[[purged]]]", text), erased | {_PURGED})
    if kept is None:
        return None
    return data if kept == text else kept.encode("utf-8", errors="surrogateescape")


def _bare(entry: object) -> str:
    """Return an id without its link, brackets or quotes."""
    return str(entry).partition("|")[0].strip("[]'\" \r")


def _names_any(entries: object, erased: frozenset[str]) -> bool:
    """Whether a front matter list holds an erased id."""
    return isinstance(entries, list) and any(_bare(e) in erased for e in entries)


def _has_key(header: re.Match[str], key: str) -> bool:
    """Whether a page's front matter holds *key*, which only Creek writes."""
    return re.search(rf"^{key}:", header["yaml"], re.MULTILINE) is not None


def _parsed(text: str) -> frontmatter.Post | None:
    """Return a page's front matter and body, or ``None`` if it can't be read."""
    try:
        return frontmatter.loads(text.replace("\r\n", "\n"))
    except (*FRONTMATTER_LOAD_ERRORS, *_TOO_DEEP):
        return None


def _clean_draft(text: str, _erased: frozenset[str]) -> str:
    """Return a draft Creek generated without its prompt."""
    header = _HEADER.match(text)
    if header is None or not _has_key(header, "idea_strategy"):
        return text
    start, end = header.span("yaml")
    return text[:start] + _PROMPT.sub("", text[start:end]) + text[end:]


def _clean_skill(text: str, erased: frozenset[str]) -> str:
    """Return a skill without the passages it quotes from an erased note."""
    return _EXEMPLAR.sub(
        lambda quoted: "" if _bare(quoted["id"]) in erased else quoted[0], text
    )


def _clean_decision(text: str, erased: frozenset[str]) -> str | None:
    """Return a decision, or ``None`` for one Creek made from an erased note."""
    header = _HEADER.match(text)
    source = _DECISION_SOURCE.search(text)
    generated = header is not None and _has_key(header, "detection_method")
    if generated and source is not None and _bare(source["id"]) in erased:
        return None
    return text


def _clean_phase_map(text: str, _erased: frozenset[str]) -> str:
    """Return a phase map that counts, and doesn't name, a note it can't link."""
    return _TITLE_ONLY.sub("- ", text)


def _clean_summary(text: str, _erased: frozenset[str]) -> str:
    """Return a register summary, whose ids the reference scrub sees to."""
    return text


def _clean_report(text: str, _erased: frozenset[str]) -> str:
    """Return the compost report with links that end where their titles do.

    It was written with a title's own brackets in the link. The scrub takes
    out the link to a page that goes, and couldn't tell where such a one ends.
    """
    return _REPORT_LINK.sub(
        lambda link: link["to"] + re.sub(r"[\[\]]", "", link["title"]) + "]]", text
    )


def _clean_compost(text: str, erased: frozenset[str]) -> str | None:
    """Return a compost note without the erased notes, or ``None`` if none is left."""
    post = _parsed(text)
    if post is None or _COMPOST_SOURCES.isdisjoint(post.metadata):
        return text
    if _bare(post.get("original_fragment", "")) in erased:
        return None
    left = _others(post.get("fragments"), erased)
    if left is None:
        return text
    if not left:
        return None
    post["fragments"] = left
    body = _ENERGY.sub(lambda part: _without_energy(part["said"], erased), post.content)
    post.content = "\n".join(
        line for line in body.split("\n") if not _lists_erased(line, erased)
    )
    return frontmatter.dumps(post) + "\n"


def _others(listed: object, erased: frozenset[str]) -> list[object] | None:
    """Return a list of ids without the erased, or ``None`` if it names none."""
    if not isinstance(listed, list) or not _names_any(listed, erased):
        return None
    return [entry for entry in listed if _bare(entry) not in erased]


def _lists_erased(line: str, erased: frozenset[str]) -> bool:
    """Whether *line* is the bullet of an erased note, by the id at its end."""
    named = _NAMED_ID.findall(line) if line.startswith("- ") else []
    return bool(named) and _bare(named[-1]) in erased


def _without_energy(said: str, erased: frozenset[str]) -> str:
    """Return what a compost note says remains, without the erased notes.

    It lists the notes, and under them quotes their titles in the same order.
    Where the two don't pair up, no title can be told from another, and all go.
    """
    lines = [line for line in said.split("\n") if line.strip()]
    notes = [line for line in lines if line.startswith("- ")]
    kept = [not _lists_erased(note, erased) for note in notes]
    if all(kept):
        return said
    titles = [line for line in lines if line not in notes]
    if len(titles) != len(notes):
        titles = []
    return "\n".join(["", *compress(notes, kept), "", *compress(titles, kept), "", ""])


def _clean_compiled(text: str, erased: frozenset[str]) -> str | None:
    """Return a compiled page without the claims that cite an erased note.

    A claim made from several notes goes too: nothing says which words in it
    came from which. ``creek compile`` writes the page again from what is left.
    """
    post = _parsed(text)
    entries = post.get("provenance") if post is not None else None
    if post is None or not isinstance(entries, list):
        return text
    kept: list[object] = []
    gone: dict[str, str] = {}
    for entry in entries:
        if isinstance(entry, dict) and _names_any(entry.get("fragment_ids"), erased):
            gone[str(entry.get("claim_id"))] = str(entry.get("claim_excerpt"))
        else:
            kept.append(entry)
    if not gone:
        return text
    body = _without_claims(post.content, gone) if kept else None
    if body is None:
        return None
    post["provenance"] = kept
    post.content = body
    return frontmatter.dumps(post) + "\n"


def _without_claims(body: str, gone: Mapping[str, str]) -> str | None:
    """Return a compiled page's body without some of its claims.

    What cites nothing and stands before a claim that goes, goes with it: it
    can be that claim's own first paragraph.

    Args:
        body: The body: a title, the claims, then their footnotes.
        gone: The claims to leave out: each one's id, and its first words. A
            page also keeps the ids of claims an earlier compile made.

    Returns:
        The body, or ``None`` when it holds one of them and doesn't mark it.
    """
    footnotes = _FOOTNOTES.search(body)
    at = footnotes.start() if footnotes is not None else len(body)
    title, _, said = body[:at].partition("\n")
    said = _CLAIM.sub(lambda claim: "" if claim["id"] in gone else claim[0], said)
    left = " ".join(said.split())
    if any(excerpt and excerpt in left for excerpt in gone.values()):
        return None
    notes = [
        line
        for line in body[at:].split("\n")
        if line.partition("]:")[0].removeprefix("[^") not in gone
    ]
    return "\n\n".join([title, said.strip(), "\n".join(notes)])


_CLEANERS: Final[Mapping[str, Callable[[str, frozenset[str]], str | None]]] = {
    "draft": _clean_draft,
    "skill": _clean_skill,
    "decision": _clean_decision,
    "wavelength_report": _clean_phase_map,
    "voice-register-summary": _clean_summary,
    "compost": _clean_compost,
    "compost-report": _clean_report,
    "compiled_page": _clean_compiled,
}
"""How a page of each ``type:`` is cleaned."""


__all__ = ["NOT_WALKED", "REPORT_FOLDERS", "is_report", "without_the_erased"]
