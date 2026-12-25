"""Clean compost notes written before withheld fragments were screened (#1403).

#1311 stopped ``creek compost scan`` naming intimate and paradox fragments in
the notes it writes. Notes from older scans still name them: in the filename
(a project note is named after its tag), in the frontmatter, and in the body.
No later scan can repair one, because
:func:`~creek.generate.compost_scan.load_composted_source_ids` reads the note's
own source back out of it and skips that source as already composted.

``creek compost rewrite`` walks the canonical folder and the review queue and
decides each note's fate from the vault as it stands, through the same screen
the scan uses:

* **removed** — today's detector would not write it: every fragment behind it is
  withheld, or too few admitted ones carry its tag.
* **rewritten** — its source is fine, but the note names a withheld fragment or
  carries a title its source no longer has. It is rebuilt from admitted
  fragments, and renamed when its title changed.
* **left alone** — it names nothing withheld. Its bytes are not touched.

Two kinds are reported and never changed, because either guess could destroy
something:

* **edited by hand** — it needs a change, but holds text this module did not
  generate, which rebuilding would discard.
* **unverified** — its source, or a fragment it lists, is not in the vault, so
  nothing says whether it was withheld.

**No model and no embedding runs.** Whether a fragment *reads* as abandonment
was settled when its note was written and is not asked again. What is asked is
who may be named, which the frontmatter answers.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Final

import frontmatter

from creek._containment import contained_markdown
from creek._fsio import atomic_rewrite_text
from creek.generate.compost import (
    CANONICAL_RELDIR,
    COMPOST_REPORT_NAME,
    CompostCandidate,
    CompostTracker,
    _compost_source_of,
    _fragment_is_energetic,
    _fragment_thread_titles,
    _resolve_compost_note_path,
    _sanitize_filename,
    _unwrap_source_id,
)
from creek.generate.compost_scan import _load_fragments, _load_threads
from creek.generate.note_links import bare_note_ids, open_note_links
from creek.time import effective_authored_date
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from pathlib import Path

    from creek.config import CompostConfig
    from creek.models import Fragment, Thread

logger = logging.getLogger(__name__)

_SOURCE_TYPES: Final[dict[str, str]] = {
    "original_fragment": "fragment",
    "original_thread": "thread",
    "original_project": "project",
}
"""The frontmatter key naming a note's source, and the candidate type it means."""

_LEGACY_KEYS: Final[frozenset[str]] = frozenset({"matched_keywords"})
"""Keys only the retired keyword detector wrote (before FEAT-018).

Generated rather than hand-typed, so they do not make a note "edited", and
nothing reads them, so a rebuilt note goes without.
"""

_BODY_LINK_RE: Final[re.Pattern[str]] = re.compile(r"\[\[([^\]|#]+)")

_ENERGY_SECTION_RE: Final[re.Pattern[str]] = re.compile(
    r"^## What energy remains$(.*?)^## Related Fragments$",
    re.MULTILINE | re.DOTALL,
)

_SNAPSHOT_SECTION_RE: Final[re.Pattern[str]] = re.compile(
    r"^## Compost(?:ed Notes|ing Ideas) \(snapshot\)$(.*?)^## Active Threads$",
    re.MULTILINE | re.DOTALL,
)


@dataclass(frozen=True)
class CompostRewritePlan:
    """What a rewrite would change, decided before anything is written.

    Attributes:
        removals: Notes today's detector would not have written.
        rewrites: Notes to rebuild, each with its rebuilt candidate and the
            date it was first composted.
        edited: Notes that need a change but hold text Creek did not write.
        unverified: Notes naming a source or fragment the vault does not hold.
        report_stale: Whether ``_Compost-Report.md`` lists a note under a name
            it will not have once the changes above are made.
    """

    removals: tuple[Path, ...]
    rewrites: tuple[tuple[Path, CompostCandidate, date], ...]
    edited: tuple[Path, ...]
    unverified: tuple[Path, ...]
    report_stale: bool

    @property
    def changes_anything(self) -> bool:
        """Return whether applying this plan would write to the vault."""
        return bool(self.removals or self.rewrites or self.report_stale)


@dataclass(frozen=True)
class _Corpus:
    """The vault as the compost screen sees it.

    Attributes:
        admitted: Every fragment a compost note may name, by id.
        withheld: Every fragment it may not, by id.
        threads: Every thread, by id.
        min_project_fragments: How many admitted fragments must carry a tag
            before it counts as a project.
    """

    admitted: dict[str, Fragment]
    withheld: dict[str, Fragment]
    threads: dict[str, Thread]
    min_project_fragments: int


@dataclass(frozen=True)
class _Note:
    """One compost note on disk.

    Attributes:
        path: The note.
        post: Its parsed frontmatter and body.
        source_type: ``"fragment"``, ``"thread"`` or ``"project"``.
        source_id: The bare id or tag it was written for.
        fragment_ids: The fragments its frontmatter lists.
    """

    path: Path
    post: frontmatter.Post
    source_type: str
    source_id: str
    fragment_ids: tuple[str, ...]

    @property
    def named_ids(self) -> frozenset[str]:
        """Return every id the note names, in its frontmatter or its body."""
        return frozenset(self.fragment_ids) | frozenset(
            _BODY_LINK_RE.findall(self.post.content)
        )


class _UnverifiedSourceError(Exception):
    """A note's source is not in the vault, so nothing says who may be named."""


def _read_note(path: Path) -> _Note | None:
    """Parse the compost note at *path*.

    Args:
        path: A markdown file in the canonical folder or the review queue.

    Returns:
        The note, or ``None`` for a file that is unreadable or records no
        compost source (the report, an intimate-body stub, a saved note).
    """
    try:
        post = frontmatter.load(str(path))
    except FRONTMATTER_LOAD_ERRORS:
        logger.debug("Skipping unreadable compost note: %s", path)
        return None
    recorded = _compost_source_of(post)
    if recorded is None:
        return None
    key, raw = recorded
    listed = post.get("fragments")
    return _Note(
        path=path,
        post=post,
        source_type=_SOURCE_TYPES[key],
        source_id=_unwrap_source_id(raw),
        fragment_ids=tuple(
            _unwrap_source_id(item)
            for item in (listed if isinstance(listed, list) else [])
        ),
    )


def _read_notes(vault_path: Path, review_queue_relpath: str) -> list[_Note]:
    """Return every compost note, in the canonical folder and the review queue."""
    paths = {
        path
        for folder in (CANONICAL_RELDIR, review_queue_relpath)
        for path in contained_markdown(vault_path / folder)
    }
    return [note for path in sorted(paths) if (note := _read_note(path)) is not None]


def _load_corpus(vault_path: Path, tracker: CompostTracker) -> _Corpus:
    """Load the vault and split its fragments with the scan's own screen."""
    fragments, _bodies = _load_fragments(vault_path)
    admitted: dict[str, Fragment] = {}
    withheld: dict[str, Fragment] = {}
    for fragment in fragments:
        side = withheld if tracker.is_withheld(fragment) else admitted
        side[fragment.id] = fragment
    # An id two files claim is withheld if either of them is.
    for fragment_id in withheld:
        admitted.pop(fragment_id, None)
    return _Corpus(
        admitted=admitted,
        withheld=withheld,
        threads={thread.id: thread for thread in _load_threads(vault_path)},
        min_project_fragments=tracker.project_min_fragments,
    )


def _fragment_source(note: _Note, corpus: _Corpus) -> tuple[str, list[Fragment]] | None:
    """Resolve a fragment note's current title and fragments, or ``None``."""
    if note.source_id in corpus.withheld:
        return None
    fragment = corpus.admitted.get(note.source_id)
    if fragment is None:
        raise _UnverifiedSourceError
    return fragment.title, [fragment]


def _thread_source(note: _Note, corpus: _Corpus) -> tuple[str, list[Fragment]] | None:
    """Resolve a thread note's current title and fragments, or ``None``.

    The rule is ``CompostTracker._thread_candidate``'s: a thread that only
    withheld fragments name is not named, and one with no fragments at all is.
    """
    thread = corpus.threads.get(note.source_id)
    if thread is None:
        raise _UnverifiedSourceError
    related = [
        fragment
        for fragment in corpus.admitted.values()
        if thread.title in _fragment_thread_titles(fragment)
    ]
    if not related and any(
        thread.title in _fragment_thread_titles(fragment)
        for fragment in corpus.withheld.values()
    ):
        return None
    return thread.title, related


def _project_source(note: _Note, corpus: _Corpus) -> tuple[str, list[Fragment]] | None:
    """Resolve a project note's tag and fragments, or ``None``.

    A tag is its own title, so it is only ever safe or not. It is not when
    withheld fragments are what lifted it to a project.
    """
    tag = note.source_id
    carriers = [frag for frag in corpus.admitted.values() if tag in frag.tags]
    hidden = any(tag in fragment.tags for fragment in corpus.withheld.values())
    if hidden and len(carriers) < corpus.min_project_fragments:
        return None
    if not carriers:
        raise _UnverifiedSourceError
    return tag, carriers


_SOURCE_RESOLVERS: Final = {
    "fragment": _fragment_source,
    "thread": _thread_source,
    "project": _project_source,
}
"""How each kind of note is checked against the vault.

A resolver returns the title and fragments the note may carry today, or
``None`` when it should not exist, and raises :class:`_UnverifiedSourceError`
when the vault does not say.
"""


def _as_written(note: _Note) -> tuple[CompostCandidate, date] | None:
    """Recover the candidate *note* was generated from, or ``None`` if edited.

    The candidate is read back out of the note and rendered again. Anything
    but an exact match means the note holds something the generator did not
    write, and rebuilding it would lose that.

    Args:
        note: The note to test.

    Returns:
        ``(candidate, composted date)`` for an untouched note, else ``None``.
    """
    metadata = {
        key: _bare(value)
        for key, value in note.post.metadata.items()
        if key not in _LEGACY_KEYS
    }
    try:
        composted = date.fromisoformat(str(metadata.get("composted_date")))
    except ValueError:
        return None
    candidate = _candidate_from(note)
    rendered = CompostTracker.build_note(candidate, composted)
    matches = (
        len(candidate.energy_excerpts) == len(candidate.energy_fragment_ids)
        and rendered.metadata == metadata
        and _same_words(rendered.content, note.post.content)
    )
    return (candidate, composted) if matches else None


def _bare(value: object) -> object:
    """Return a frontmatter value with a link to an id, or a list of them, as ids.

    They were written as links before #2455.
    """
    if isinstance(value, list):
        return [_bare(item) for item in value]
    return _unwrap_source_id(value) if isinstance(value, str) else value


def _same_words(rendered: str, content: str) -> bool:
    """Report whether two bodies say the same, however they link their notes."""
    return bare_note_ids(rendered).strip() == bare_note_ids(content).strip()


def _candidate_from(note: _Note) -> CompostCandidate:
    """Read *note* back as the candidate it says it was written from.

    Nothing is checked here: a value that is not what the generator writes
    comes back different, and the comparison in :func:`_as_written` finds it.
    """
    metadata = note.post.metadata
    section = _ENERGY_SECTION_RE.search(bare_note_ids(note.post.content))
    energy = section.group(1).splitlines() if section is not None else []
    similarity = metadata.get("embedding_similarity")
    reasoning = metadata.get("verifier_reasoning")
    return CompostCandidate(
        source_type=note.source_type,
        source_id=note.source_id,
        title=str(metadata.get("title")),
        reason=str(metadata.get("reason")),
        fragment_ids=list(note.fragment_ids),
        energy_fragment_ids=[line[2:] for line in energy if line.startswith("- ")],
        energy_excerpts=[line[2:] for line in energy if line.startswith("> ")],
        similarity=similarity if isinstance(similarity, float) else None,
        verifier_reasoning=reasoning if isinstance(reasoning, str) else None,
        for_review="compost-review" in str(metadata.get("tags")),
    )


def _project_reason(fragments: Sequence[Fragment], composted: date) -> str:
    """Restate a project's silence from the fragments that may be named.

    The recorded count was measured from the newest fragment of all, which may
    be a withheld one, and a date is one of the things the screen withholds.
    """
    authored = [effective_authored_date(fragment) for fragment in fragments]
    before = [day for day in authored if day <= composted]
    if not before:
        return ""
    return f"Project silent for {(composted - max(before)).days} days"


def _rebuilt(
    written: CompostCandidate,
    composted: date,
    *,
    title: str,
    fragments: Sequence[Fragment],
) -> CompostCandidate:
    """Return *written* restated from admitted *fragments* only."""
    energetic = [frag for frag in fragments if _fragment_is_energetic(frag)]
    reason = (
        _project_reason(fragments, composted)
        if written.source_type == "project"
        else written.reason
    )
    return CompostCandidate(
        source_type=written.source_type,
        source_id=written.source_id,
        title=title,
        reason=reason,
        fragment_ids=[fragment.id for fragment in fragments],
        energy_fragment_ids=[fragment.id for fragment in energetic],
        energy_excerpts=[fragment.title for fragment in energetic],
        similarity=written.similarity,
        verifier_reasoning=written.verifier_reasoning,
        for_review=written.for_review,
    )


class _PlanBuilder:
    """Sort notes into the lists a :class:`CompostRewritePlan` holds."""

    def __init__(self, corpus: _Corpus) -> None:
        """Start an empty plan against *corpus*."""
        self._corpus = corpus
        self.removals: list[Path] = []
        self.rewrites: list[tuple[Path, CompostCandidate, date]] = []
        self.edited: list[Path] = []
        self.unverified: list[Path] = []

    def add(self, note: _Note) -> None:
        """Decide *note*'s fate and record it.

        A clean note is not recorded, unless it lists a fragment the vault does
        not hold. That one is left alone too, but reported.
        """
        try:
            source = _SOURCE_RESOLVERS[note.source_type](note, self._corpus)
        except _UnverifiedSourceError:
            self.unverified.append(note.path)
            return
        if source is not None and not self._says_too_much(note, source[0]):
            if any(item not in self._corpus.admitted for item in note.fragment_ids):
                self.unverified.append(note.path)
            return
        written = _as_written(note)
        if written is None:
            self.edited.append(note.path)
        elif source is None:
            self.removals.append(note.path)
        else:
            candidate, composted = written
            title, fragments = source
            rebuilt = _rebuilt(candidate, composted, title=title, fragments=fragments)
            self.rewrites.append((note.path, rebuilt, composted))

    def _says_too_much(self, note: _Note, title: str) -> bool:
        """Return whether *note* names a withheld fragment or a former title."""
        return (
            bool(note.named_ids & self._corpus.withheld.keys())
            or str(note.post.get("title")) != title
        )


def _report_is_stale(
    vault_path: Path,
    gone: frozenset[Path],
) -> bool:
    """Return whether the compost report lists a note that will not be there.

    Args:
        vault_path: Vault root.
        gone: Notes that are about to be removed or rebuilt.

    Returns:
        ``True`` when a snapshot line names one of *gone*, or a note that no
        longer exists under that name and title. ``False`` with no report.
    """
    folder = vault_path / CANONICAL_RELDIR
    report = folder / COMPOST_REPORT_NAME
    try:
        text = report.read_text(encoding="utf-8")
    except OSError:
        return False
    section = _SNAPSHOT_SECTION_RE.search(text)
    if section is None:
        return False
    listed = {line for line in section.group(1).splitlines() if line.startswith("- [[")}
    current = {
        f"- [[{stem}|{title}]]"
        for title, stem in CompostTracker.recorded_notes(folder)
        if folder / f"{stem}.md" not in gone
    }
    return not listed <= current


def plan_compost_rewrite(
    vault_path: Path,
    *,
    config: CompostConfig,
) -> CompostRewritePlan:
    """Decide what cleaning *vault_path*'s compost notes would change.

    Args:
        vault_path: Vault root.
        config: Compost settings: the review-queue path and whether paradox
            fragments are withheld. Intimate ones always are.

    Returns:
        The plan. Nothing has been written.
    """
    tracker = CompostTracker(skip_paradox=config.skip_paradox, skip_intimate=True)
    builder = _PlanBuilder(_load_corpus(vault_path, tracker))
    for note in _read_notes(vault_path, config.review_queue_relpath):
        builder.add(note)
    changed = (*builder.removals, *(path for path, _new, _day in builder.rewrites))
    return CompostRewritePlan(
        removals=tuple(builder.removals),
        rewrites=tuple(builder.rewrites),
        edited=tuple(builder.edited),
        unverified=tuple(builder.unverified),
        report_stale=_report_is_stale(vault_path, frozenset(changed)),
    )


def _rewrite_note(
    path: Path, candidate: CompostCandidate, composted: date, vault_path: Path
) -> None:
    """Write *candidate* over the note at *path*, renaming it if it is retitled.

    The new file is written before the old one is removed, so an interruption
    leaves two notes and never none; the next run finishes the job.
    """
    post = CompostTracker.build_note(candidate, composted)
    target = path
    stem = f"{composted.isoformat()}-{_sanitize_filename(candidate.title)}"
    if not re.fullmatch(rf"{re.escape(stem)}(?:-\d+)?", path.stem):
        recorded = _compost_source_of(post)
        assert recorded is not None  # nosec B101  # build_note always records one
        target = _resolve_compost_note_path(path.parent, stem, recorded)
    post.content = open_note_links(post.content, vault_path, keep_ids=True)
    atomic_rewrite_text(target, frontmatter.dumps(post))
    if target != path:
        path.unlink()


def apply_compost_rewrite(
    vault_path: Path,
    plan: CompostRewritePlan,
    *,
    now: datetime | None = None,
) -> None:
    """Carry out *plan*.

    Removals come first, so a rebuilt note can take a filename one of them
    held. The report is regenerated last, and only when it is out of date.

    Args:
        vault_path: Vault root.
        plan: The plan from :func:`plan_compost_rewrite`. The caller holds the
            vault's content lock and has checked that the plan is still true.
        now: Clock for the report's date. Defaults to the current time.
    """
    for path in plan.removals:
        path.unlink()
    for path, candidate, composted in plan.rewrites:
        _rewrite_note(path, candidate, composted, vault_path)
    if plan.report_stale:
        CompostTracker(now=now).generate_compost_report(vault_path)
