"""Owner-triggered reset of what the removed stand-ins wrote (#2163).

Epic #2155 replaced every keyword, regex and heuristic stand-in for a
judgment with a model ("I'd rather fail than pass on keywords and rules").
The deleted code still left its output in existing vaults. This module clears
that output so the next model pass redoes it, and nothing else.

What it clears, and how it knows
--------------------------------

Every category is recognised by provenance the writer left on disk, never by
reading the prose:

* ``classifications`` — a fragment stamped ``classification_method: rules``.
  The model never saw it, so its frequency, phase, mode, register,
  confidence, praxis potential and type and audience are the keyword
  classifier's or the regex and heuristic passes'. It is reset to
  ``classification_method: none`` with those axes unclassified. Its body,
  ``privacy_tier``, ``tags`` and every other key are kept byte for byte.
* ``praxis-pages`` — a ``04-Praxis`` page without ``derived_by: model`` that
  still has the old writer's exact shape: ``id`` is ``praxis-`` plus its one
  ``derived_from`` fragment and its ``status`` is still ``proposed``. A page
  the owner promoted or wrote is listed, not removed.
* ``decisions`` — an ``08-Decisions/Active`` note with a keyword
  ``detection_method`` (anything but ``model``) still at ``status: sensing``.
  One the owner moved on is listed. A note with no ``detection_method`` is
  the owner's and is not looked at.
* ``paradoxes`` — a ``10-Liminal/Paradoxes`` note of ``type: paradox`` with
  the rule detector's ``fragments`` and ``detected_date`` and no
  ``detection_method`` (the model's notes carry ``model``).
* ``voice-lexicon`` and ``rhetorical-patterns`` — a ``07-Voice/Lexicon``
  glossary or metaphor note, or a ``07-Voice/Rhetorical-Patterns`` note, of
  the generator's ``type`` without ``derived_by: model``.
* ``register-samples`` — a ``07-Voice/Register-Samples/<register>`` summary
  without ``derived_by: model``, and the sample copies its manifest records
  (hand-placed files in that folder are not in the manifest and stay).
* ``voice-profiles`` — a ``07-Voice/<register>-profile.md`` of ``type:
  voice_profile`` without ``judged``, the key every profile has carried since a
  model does the judging (#2607). It holds the keyword metaphor families and
  the passages the old score picked. The old writer dated the note and saved it
  in the same moment, so one last saved at any other time (edited, or copied
  without its times), or with no such date, is listed.
* ``cluster-names`` — ``02-Threads`` and ``03-Eddies`` pages. The TF-IDF
  namer left no stamp that tells its titles from a model's, so these are only
  ever **listed**: a named page not tagged ``needs-name`` is counted as
  unverified and left alone.

Unreadable notes
----------------

A note that cannot be read or parsed (no frontmatter fence, malformed YAML, a
header that is not a mapping, or bytes that are not UTF-8) is counted as
``unverified`` and never touched in ``praxis-pages``, ``decisions``,
``paradoxes``, ``voice-lexicon``, ``rhetorical-patterns``, ``voice-profiles``
and ``register-samples`` (its ``_Summary.md``): those folders are narrowly scoped
to what the stand-ins wrote, so a file there that cannot be checked is worth
telling the owner about. ``classifications`` is the exception: an unreadable
fragment is skipped uncounted, because ``01-Fragments`` is the whole corpus,
where a malformed note is ingestion's and lint's concern, not evidence of a
stand-in. ``cluster-names`` reads only to list, and skips what it cannot
read.

``10-Liminal/Synchronicities`` is not a category: the regex filter #2160
deleted only ever *withheld* notes, so every note on disk also meets the
cosine, platform and time criteria that stand.

A ``classification_method: llm`` fragment is never touched. Before #2158 its
praxis potential and audience could have been raised by the regex and
heuristic passes, but nothing on disk says which, and the rule is that what
cannot be placed is not removed.

Guarantees
----------

* **Owner-triggered only.** Nothing in the pipeline calls this: no migration,
  converge, sync or startup path. The ``creek reset-stand-ins`` command and
  ``POST /v1/stand-ins/reset`` are its only callers, and both dry-run first.
* **Content-free report.** Counts per category, never a path, id or title.
* **Idempotent.** A second run finds nothing left to clear.
* **Serialised.** The whole pass, dry run included, holds the vault
  content-mutation lock; meeting another writer raises
  :class:`~creek.vault.mutations.ContentMutationBusyError` before anything is
  read.
* **Contained.** Only regular files under the resolved vault root are read,
  rewritten or removed; a symlink is never followed, and no path is built
  from a value read out of a note.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final

import yaml

from creek._fsio import atomic_write_text
from creek.derivation import DERIVED_BY_KEY, DERIVED_BY_MODEL
from creek.models import VoiceRegister
from creek.purge.engine import require_vault_marker
from creek.vault.index import index_fragment_removed, index_fragment_written
from creek.vault.mutations import hold_content_mutation

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

logger = logging.getLogger(__name__)


class StandInCategory(StrEnum):
    """What the reset reports on, one count pair each, in report order."""

    CLASSIFICATIONS = "classifications"
    PRAXIS_PAGES = "praxis-pages"
    DECISIONS = "decisions"
    PARADOXES = "paradoxes"
    VOICE_LEXICON = "voice-lexicon"
    RHETORICAL_PATTERNS = "rhetorical-patterns"
    REGISTER_SAMPLES = "register-samples"
    VOICE_PROFILES = "voice-profiles"
    CLUSTER_NAMES = "cluster-names"


RESET_METHOD: Final[str] = "none"
"""``classification_method`` a reset fragment carries: unclassified."""

_RULES_METHOD: Final[str] = "rules"
"""The stamp the deleted keyword classifier wrote (#2157)."""

_UNCLASSIFIED: Final[str] = "unclassified"
"""The enum value of an unanswered classification axis."""

_CLASSIFICATION_DEFAULTS: Final[dict[str, dict[str, object]]] = {
    "frequency": {"primary": _UNCLASSIFIED, "secondary": []},
    "wavelength": {
        "phase": _UNCLASSIFIED,
        "mode": _UNCLASSIFIED,
        "orientation": _UNCLASSIFIED,
        "dosage": _UNCLASSIFIED,
        "color": _UNCLASSIFIED,
        "descriptor": "",
    },
    "voice": {"voice_register": None, "confidence": None},
}
"""The axes the keyword classifier wrote, at their unclassified values."""

_DROPPED_KEYS: Final[tuple[str, ...]] = (
    "classified_at",
    "praxis_type",
    "audience",
)
"""Keys removed from a reset fragment: unset reads as "no model answered"."""

_PRAXIS_POTENTIAL_KEY: Final[str] = "praxis_potential"
"""The praxis axis; reset to ``none``, its default."""

_PROPOSED: Final[str] = "proposed"
"""A praxis page's untouched status."""

_SENSING: Final[str] = "sensing"
"""A decision note's untouched status."""

_PRAXIS_ID_PREFIX: Final[str] = "praxis-"
"""The old praxis writer's id prefix; the rest is the source fragment id."""

_SUMMARY_FILENAME: Final[str] = "_Summary.md"
"""A register's sample summary (:mod:`creek.generate.voice`)."""

_MANIFEST_KEY: Final[str] = "exemplar_digests"
"""The summary key recording which sample copies the collector wrote."""

_PROFILE_SUFFIX: Final[str] = "-profile.md"
"""What follows the register in a voice profile's file name."""

_JUDGED_KEY: Final[str] = "judged"
"""Whether a model judged a profile; no keyword profile has it (#2161)."""

_WRITE_WINDOW: Final[timedelta] = timedelta(seconds=5)
"""The longest an untouched profile's last save may be from its own date.

The old writer took the date and saved the note with nothing in between, so this
only allows for a slow disk and a file system that rounds times. A person cannot
open, edit and save a note inside it.
"""

_NEEDS_NAME_TAG: Final[str] = "needs-name"
"""A cluster page still waiting for a model's name (#2159)."""

_OPEN_FENCE: Final[re.Pattern[str]] = re.compile(r"\A---[ \t]*\r?\n")
"""The frontmatter's opening fence, on line 1."""

_CLOSE_FENCE: Final[re.Pattern[str]] = re.compile(r"^---[ \t]*\r?$", re.MULTILINE)
"""The frontmatter's closing fence."""

_YAML_ERRORS: Final[tuple[type[Exception], ...]] = (
    yaml.YAMLError,
    ValueError,
    OverflowError,
    RecursionError,
)
"""Everything PyYAML lets escape on a malformed header (#1344)."""


@dataclass
class CategoryCount:
    """One category's tally.

    Attributes:
        cleared: Items the stand-ins wrote that were (or, on a dry run,
            would be) reset or removed.
        unverified: Items that may be stand-in output but whose provenance
            cannot be shown; listed here and never touched.
    """

    cleared: int = 0
    unverified: int = 0


@dataclass
class StandInReport:
    """What one reset did or, on a dry run, would do. Counts only.

    Attributes:
        dry_run: Whether the vault was left untouched.
        counts: One tally per :class:`StandInCategory` looked at, in its order.
    """

    dry_run: bool
    counts: dict[StandInCategory, CategoryCount] = field(
        default_factory=lambda: {
            category: CategoryCount() for category in StandInCategory
        }
    )


@dataclass(frozen=True)
class _Note:
    """A note's parsed header and the text after it, kept verbatim.

    Attributes:
        meta: The frontmatter mapping.
        rest: Everything from the end of the closing fence on.
    """

    meta: dict[object, object]
    rest: str


def _parse(text: str) -> _Note | None:
    """Split *text* into its frontmatter mapping and the verbatim rest.

    Args:
        text: A whole Markdown file.

    Returns:
        The note, or ``None`` with no fence, no closing fence, malformed
        YAML or a header that is not a mapping.
    """
    opening = _OPEN_FENCE.match(text)
    if opening is None:
        return None
    closing = _CLOSE_FENCE.search(text, opening.end())
    if closing is None:
        return None
    try:
        meta = yaml.safe_load(text[opening.end() : closing.start()])
    except _YAML_ERRORS:
        return None
    if not isinstance(meta, dict):
        return None
    return _Note(meta=meta, rest=text[closing.end() :])


def _read(path: Path) -> _Note | None:
    """Read and parse *path*; ``None`` when it cannot be read or parsed."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return _parse(text)


def _render(note: _Note) -> str:
    """Return *note* with its header re-serialised and its rest unchanged."""
    header = yaml.safe_dump(
        note.meta, sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    return f"---\n{header}---{note.rest}"


def _notes_under(vault: Path, resolved_vault: Path, *parts: str) -> Iterator[Path]:
    """Yield the regular, contained ``*.md`` files under ``vault/parts``.

    A symlink, at the folder or at any file, is skipped, as is anything that
    resolves outside the vault.

    Args:
        vault: The vault root as given.
        resolved_vault: The vault root, resolved once.
        *parts: The folder, relative to the vault, as fixed path segments.

    Yields:
        Each admitted file, in sorted order.
    """
    root = vault.joinpath(*parts)
    if root.is_symlink() or not root.is_dir():
        return
    for path in sorted(root.rglob("*.md")):
        if _contained_file(path, resolved_vault):
            yield path


def _contained_file(path: Path, resolved_vault: Path) -> bool:
    """Return whether *path* is a regular non-link file inside the vault."""
    if path.is_symlink() or not path.is_file():
        return False
    return path.resolve().is_relative_to(resolved_vault)


def _is_model(meta: dict[object, object]) -> bool:
    """Return whether *meta* carries the ``derived_by: model`` stamp."""
    return meta.get(DERIVED_BY_KEY) == DERIVED_BY_MODEL


@dataclass
class _Pass:
    """One reset pass over one vault.

    Attributes:
        vault: The vault root.
        resolved: The vault root, resolved once.
        report: The report being filled in.
    """

    vault: Path
    resolved: Path
    report: StandInReport

    def _count(self, category: StandInCategory) -> CategoryCount:
        """Return *category*'s tally."""
        return self.report.counts[category]

    def _remove(self, category: StandInCategory, path: Path) -> None:
        """Count *path* as cleared and, unless dry, delete it."""
        self._count(category).cleared += 1
        if not self.report.dry_run:
            path.unlink(missing_ok=True)
            index_fragment_removed(path)

    def _notes(self, *parts: str) -> Iterator[tuple[Path, _Note | None]]:
        """Yield each contained note under *parts* with its parse, or ``None``."""
        for path in _notes_under(self.vault, self.resolved, *parts):
            yield path, _read(path)

    def classifications(self) -> None:
        """Reset every ``rules``-stamped fragment to unclassified."""
        tally = self._count(StandInCategory.CLASSIFICATIONS)
        for path, note in self._notes("01-Fragments"):
            if note is None or note.meta.get("classification_method") != _RULES_METHOD:
                continue
            tally.cleared += 1
            if not self.report.dry_run:
                atomic_write_text(path, _render(_unclassified(note)))
                index_fragment_written(path)

    def praxis_pages(self) -> None:
        """Remove unstamped praxis pages still in the old writer's shape."""
        category = StandInCategory.PRAXIS_PAGES
        for path, note in self._notes("04-Praxis"):
            if note is None:
                self._count(category).unverified += 1
            elif _is_model(note.meta):
                continue
            elif _is_untouched_generated_praxis(note.meta):
                self._remove(category, path)
            else:
                self._count(category).unverified += 1

    def decisions(self) -> None:
        """Remove keyword-detected decision notes the owner has not moved on."""
        category = StandInCategory.DECISIONS
        for path, note in self._notes("08-Decisions", "Active"):
            if note is None:
                self._count(category).unverified += 1
                continue
            method = note.meta.get("detection_method")
            if method is None or method == DERIVED_BY_MODEL:
                continue
            if note.meta.get("status") == _SENSING:
                self._remove(category, path)
            else:
                self._count(category).unverified += 1

    def paradoxes(self) -> None:
        """Remove the rule detector's paradox notes."""
        category = StandInCategory.PARADOXES
        for path, note in self._notes("10-Liminal", "Paradoxes"):
            if note is None:
                self._count(category).unverified += 1
                continue
            if note.meta.get("type") != "paradox":
                continue
            meta = note.meta
            if "detection_method" in meta:
                if meta["detection_method"] != DERIVED_BY_MODEL:
                    self._count(category).unverified += 1
                continue
            if "fragments" in meta and "detected_date" in meta:
                self._remove(category, path)

    def voice_notes(self) -> None:
        """Remove unstamped lexicon and rhetorical-pattern notes."""
        self._typed_notes(
            StandInCategory.VOICE_LEXICON,
            ("07-Voice", "Lexicon"),
            frozenset({"lexicon", "metaphor-family"}),
        )
        self._typed_notes(
            StandInCategory.RHETORICAL_PATTERNS,
            ("07-Voice", "Rhetorical-Patterns"),
            frozenset({"rhetorical_patterns"}),
        )

    def _typed_notes(
        self,
        category: StandInCategory,
        parts: tuple[str, ...],
        types: frozenset[str],
    ) -> None:
        """Remove generator-typed notes under *parts* lacking the model stamp."""
        for path, note in self._notes(*parts):
            if note is None:
                self._count(category).unverified += 1
                continue
            if _is_model(note.meta):
                continue
            if note.meta.get("type") in types:
                self._remove(category, path)

    def register_samples(self) -> None:
        """Remove unstamped register summaries and the copies they record."""
        for register in VoiceRegister:
            folder = ("07-Voice", "Register-Samples", register.value)
            self._register(folder)

    def _register(self, folder: tuple[str, ...]) -> None:
        """Clear one register's samples when its summary is a stand-in's."""
        category = StandInCategory.REGISTER_SAMPLES
        summary = self.vault.joinpath(*folder, _SUMMARY_FILENAME)
        if not _contained_file(summary, self.resolved):
            return
        note = _read(summary)
        if note is None:
            self._count(category).unverified += 1
            return
        if _is_model(note.meta) or note.meta.get("type") != "voice-register-summary":
            return
        # The guards above have returned for an unreadable, model-stamped or
        # owner-typed summary, so only a stand-in's summary is removed below.
        recorded = _manifest(note.meta)
        for path in sorted(summary.parent.glob("*.md")):
            if _contained_file(path, self.resolved) and (
                _sample_digest(path.stem) in recorded
            ):
                self._remove(category, path)
        self._remove(category, summary)

    def voice_profiles(self) -> None:
        """Remove keyword voice profiles nobody has saved since; list the rest."""
        category = StandInCategory.VOICE_PROFILES
        for register in VoiceRegister:
            path = self.vault / "07-Voice" / f"{register.value}{_PROFILE_SUFFIX}"
            if not _contained_file(path, self.resolved):
                continue
            note = _read(path)
            if note is None:
                self._count(category).unverified += 1
            elif note.meta.get("type") != "voice_profile" or _JUDGED_KEY in note.meta:
                continue
            elif _saved_when_generated(path, note.meta):
                self._remove(category, path)
            else:
                self._count(category).unverified += 1

    def cluster_names(self) -> None:
        """List named thread and eddy pages; their provenance is unknowable."""
        tally = self._count(StandInCategory.CLUSTER_NAMES)
        for folder, kind in (("02-Threads", "thread"), ("03-Eddies", "eddy")):
            for _path, note in self._notes(folder):
                if note is None or note.meta.get("type") != kind:
                    continue
                tags = note.meta.get("tags")
                if not (isinstance(tags, list) and _NEEDS_NAME_TAG in tags):
                    tally.unverified += 1


def _unclassified(note: _Note) -> _Note:
    """Return *note* with every stand-in axis reset, all else unchanged."""
    meta = note.meta.copy()
    meta["classification_method"] = RESET_METHOD
    for key, default in _CLASSIFICATION_DEFAULTS.items():
        if key in meta:
            meta[key] = {**default}
    if _PRAXIS_POTENTIAL_KEY in meta:
        meta[_PRAXIS_POTENTIAL_KEY] = "none"
    for key in _DROPPED_KEYS:
        meta.pop(key, None)
    return _Note(meta=meta, rest=note.rest)


def _is_untouched_generated_praxis(meta: dict[object, object]) -> bool:
    """Return whether *meta* is the old praxis writer's page, never edited."""
    derived = meta.get("derived_from")
    if not (isinstance(derived, list) and len(derived) == 1):
        return False
    source = derived[0]
    return (
        isinstance(source, str)
        and meta.get("id") == f"{_PRAXIS_ID_PREFIX}{source}"
        and meta.get("status") == _PROPOSED
    )


def _saved_when_generated(path: Path, meta: dict[object, object]) -> bool:
    """Return whether *path* was last saved at its own ``generated_date``.

    Anything that saves the note again moves the first and not the second.

    Args:
        path: The profile.
        meta: Its frontmatter.

    Returns:
        ``False`` too when there is no date the old writer could have written:
        text, in ISO form, with a time zone.
    """
    stamp = meta.get("generated_date")
    if not isinstance(stamp, str):
        return False
    try:
        generated = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if generated.tzinfo is None:
        return False
    saved = datetime.fromtimestamp(path.stat().st_mtime, tz=generated.tzinfo)
    return abs(saved - generated) <= _WRITE_WINDOW


def _manifest(meta: dict[object, object]) -> frozenset[str]:
    """Return the sample digests a summary records, or nothing."""
    recorded = meta.get(_MANIFEST_KEY)
    if not isinstance(recorded, list):
        return frozenset()
    return frozenset(str(entry) for entry in recorded)


def _sample_digest(stem: str) -> str:
    """Return the manifest fingerprint of a sample stem.

    The same function as :func:`creek.generate.voice._sample_digest`; a test
    pins the two together.
    """
    return hashlib.sha256(stem.encode("utf-8")).hexdigest()


_STEPS: Final[tuple[Callable[[_Pass], None], ...]] = (
    _Pass.classifications,
    _Pass.praxis_pages,
    _Pass.decisions,
    _Pass.paradoxes,
    _Pass.voice_notes,
    _Pass.register_samples,
    _Pass.voice_profiles,
    _Pass.cluster_names,
)
"""The categories' passes, in report order."""


def reset_stand_ins(
    vault_path: Path, *, dry_run: bool, voice_profiles: bool = True
) -> StandInReport:
    """Clear (or, with *dry_run*, count) what the removed stand-ins wrote.

    Args:
        vault_path: The vault root.
        dry_run: Count only; write and delete nothing.
        voice_profiles: Whether to clear and report ``voice-profiles``.
            ``False`` for a caller that cannot be told of the category, so that
            nothing is removed that the report leaves out.

    Returns:
        The content-free report.

    Raises:
        ValueError: When *vault_path* is not a Creek vault.
        ContentMutationBusyError: When another writer holds the vault.
        OSError: When a rewrite or removal fails. Whatever already
            happened stays done, and a re-run picks up the rest.
    """
    require_vault_marker(vault_path)
    report = StandInReport(dry_run=dry_run)
    steps = list(_STEPS)
    if not voice_profiles:
        steps.remove(_Pass.voice_profiles)
        del report.counts[StandInCategory.VOICE_PROFILES]
    with hold_content_mutation(vault_path):
        state = _Pass(vault=vault_path, resolved=vault_path.resolve(), report=report)
        for step in steps:
            step(state)
    logger.info(
        "Stand-in reset (%s): %s",
        "dry run" if dry_run else "applied",
        {c.value: (n.cleared, n.unverified) for c, n in report.counts.items()},
    )
    return report
