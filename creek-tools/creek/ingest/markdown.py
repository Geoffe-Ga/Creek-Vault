"""Markdown file ingestor for the Creek ingest pipeline.

Ingests existing ``.md`` files by preserving their content, detecting or
merging YAML frontmatter, and normalizing formatting. Files that already
have frontmatter get Creek fields merged in as defaults (existing fields
take priority). Files without frontmatter receive fresh Creek frontmatter.

Exports:
    MarkdownIngestor: Concrete ``Ingestor`` subclass for markdown files.
    _enumerate_markdown_paths: Walk a directory for ``.md`` paths, reporting
        every subtree it could not list.
    privacy_mark: The level a file names in its own header.
    _infer_platform: Read a note's ``SourcePlatform`` from its folder's name.
    _merge_frontmatter: Merge Creek defaults with existing frontmatter.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import frontmatter

from creek.ingest.base import (
    Ingestor,
    ParsedFragment,
    PartialDiscoveryError,
    RawDocument,
    file_modified_time,
    normalize_encoding,
    normalize_timestamp,
    parse_authored_at,
)
from creek.models import PrivacyTier, SourcePlatform
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS, PARSER_FAULTS
from creek.vault.tier_reading import declares_tier, parse_tier

if TYPE_CHECKING:
    from datetime import datetime

logger = logging.getLogger(__name__)

_TIER_KEY: Final[str] = "privacy_tier"
"""Front matter key the owner marks a note's tier with."""

# ---- The Owner's Folder Names ----

_JOURNAL_PATH_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)/daily/"),
    re.compile(r"(?i)/journal/"),
    re.compile(r"(?i)/diary/"),
]
"""Folder names that say the owner keeps a journal there."""

_ESSAY_PATH_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)/essay"),
    re.compile(r"(?i)/writing/"),
]
"""Folder names that say the owner keeps essays there."""

# ---- Helper Functions ----


def _infer_platform(file_path: Path) -> SourcePlatform:
    """Return the platform the owner's own folders give a note (#2606).

    A folder named for a journal or for essays is the owner saying what is in
    it. The note's words are never read for this: what kind of writing a text
    is takes judgment, and the platform picks the note's folder in the vault
    and its weight in the voice fingerprint. So a note anywhere else is a plain
    note, whatever it says. A ``source`` the owner wrote in the front matter
    replaces this answer; see :func:`_merge_frontmatter`.

    Args:
        file_path: The note's path. Its folders count and its own name doesn't.

    Returns:
        ``JOURNAL``, ``ESSAY``, or ``MARKDOWN`` for a plain note.
    """
    # Slashes at both ends, so a relative ``journal/entry.md`` matches too.
    folders = f"/{file_path.parent.as_posix()}/"

    if any(p.search(folders) for p in _JOURNAL_PATH_PATTERNS):
        return SourcePlatform.JOURNAL

    if any(p.search(folders) for p in _ESSAY_PATH_PATTERNS):
        return SourcePlatform.ESSAY

    return SourcePlatform.MARKDOWN


def _merge_frontmatter(
    creek_defaults: dict[str, Any],
    existing: dict[str, Any],
) -> dict[str, Any]:
    """Merge Creek-generated frontmatter with existing frontmatter.

    Creek fields act as defaults: they are only included if the
    corresponding key does not already exist in the existing
    frontmatter. Existing fields always take priority.

    Args:
        creek_defaults: Creek-generated frontmatter fields.
        existing: Existing frontmatter from the markdown file.

    Returns:
        A merged dict where existing fields override Creek defaults.
    """
    merged = creek_defaults.copy()
    merged.update(existing)
    return merged


@dataclass(frozen=True)
class PrivacyMark:
    """The privacy level a Markdown file names in its own header.

    Attributes:
        tier: The level it counts as.
        readable: Whether the header could be parsed. When not, *tier* is the
            most private one, whatever the mark says.
    """

    tier: PrivacyTier
    readable: bool


def privacy_mark(text: str) -> PrivacyMark | None:
    """Return the privacy mark of a Markdown file, as an import counts it.

    One colon too many in a title makes the whole header unreadable, and the
    ``privacy_tier`` under it used to be dropped with the rest. The note was
    then filed as ``personal``, which a cloud model may read, though its owner
    had written ``intimate`` (#1406). What the mark said can't be trusted out of
    a header that doesn't parse, so a header that names the key at all gets the
    most private tier, as an unrecognised value does everywhere else.

    Args:
        text: The file's full text.

    Returns:
        The mark, or ``None`` when the file has no header or its header has no
        mark.
    """
    try:
        post = frontmatter.loads(text)
    except (*FRONTMATTER_LOAD_ERRORS, *PARSER_FAULTS):
        return _mark_in_unreadable(text)
    if not declares_tier(post.metadata):
        return None
    tier = parse_tier(post[_TIER_KEY]) or PrivacyTier.INTIMATE
    return PrivacyMark(tier, readable=True)


def _mark_in_unreadable(text: str) -> PrivacyMark | None:
    """Return the mark in a header that failed to parse, or ``None``."""
    stripped = text.strip()
    handler = frontmatter.detect_format(stripped, frontmatter.handlers)
    if handler is None or _TIER_KEY not in handler.split(stripped)[0]:
        return None
    return PrivacyMark(PrivacyTier.INTIMATE, readable=False)


def _mark_kept_from(text: str, path: Path) -> dict[str, Any]:
    """Return the front matter an unreadable header leaves standing (#1406).

    Args:
        text: The full text, whose front matter failed to parse.
        path: The note's path, for the warning.

    Returns:
        ``privacy_tier: intimate``, or nothing when the header has no mark.
    """
    mark = _mark_in_unreadable(text)
    if mark is None:
        return {}
    logger.warning(
        "%s has a privacy mark that can't be read, so its note is filed as "
        "intimate. If that is too strict, change privacy_tier in the note",
        path,
    )
    return {_TIER_KEY: mark.tier.value}


def _extract_timestamp_from_frontmatter(fm_data: dict[str, Any]) -> str | None:
    """Extract a timestamp string from frontmatter date fields.

    Checks for ``date``, ``created``, and ``created_at`` fields in order.

    Args:
        fm_data: The parsed frontmatter dictionary.

    Returns:
        A timestamp string if found, or ``None``.
    """
    for key in ("date", "created", "created_at"):
        value = fm_data.get(key)
        if value is not None:
            return str(value)
    return None


# FEAT-031: authored-date precedence specific to Markdown sources.
# ``published`` wins because a user-asserted publication date is the
# truest source-side timestamp; ``date`` and ``created`` are common
# author-supplied aliases. We deliberately do NOT consider
# ``created_at``/``modified``/``updated`` — those track later edits,
# not the original authoring moment.
_MARKDOWN_AUTHORED_AT_KEYS: tuple[str, ...] = ("published", "date", "created")


def _extract_authored_at_from_frontmatter(fm_data: dict[str, Any]) -> datetime | None:
    """Resolve the source-authored timestamp from a markdown file's frontmatter.

    Walks :data:`_MARKDOWN_AUTHORED_AT_KEYS` in order and returns the
    first parseable value as a timezone-aware datetime. Returns
    ``None`` when no key is present or every candidate fails to parse
    — never guesses, per the FEAT-031 contract.

    Values are routed through :func:`parse_authored_at` so the source
    timezone is preserved (or UTC-defaulted) per the FEAT-031 spec.
    Using the LA-anchored :func:`normalize_timestamp` here would shift
    a bare ``published: 2024-03-15`` to 2024-03-14 17:00 PDT — wrong
    answer for an authored date.

    Args:
        fm_data: The parsed frontmatter dictionary.

    Returns:
        A tz-aware datetime when a parseable field is present, else
        ``None``.
    """
    for key in _MARKDOWN_AUTHORED_AT_KEYS:
        value = fm_data.get(key)
        if value is None:
            continue
        try:
            parsed = parse_authored_at(value)
        except ValueError:
            logger.warning(
                "Markdown frontmatter %r=%r is not parseable as a date; "
                "skipping for authored_at.",
                key,
                value,
            )
            continue
        if parsed is not None:
            return parsed
    return None


MARKDOWN_EXTENSIONS: frozenset[str] = frozenset({".md", ".markdown"})
"""The filename suffixes this ingestor discovers, matched CASE-SENSITIVELY.

``.md`` was the only one until #2401, so ``page.markdown`` was left out of a
folder without a word though an upload of it was read. The case rule is older
and deliberate: ``rglob("*.md")`` — the glob :func:`_enumerate_markdown_paths`
replaced — does not match ``B.MD``, and ``name.lower().endswith(...)`` would
silently WIDEN what ingest picks up relative to every vault ingested before it.
"""


_MARKDOWN_SUFFIXES = tuple(sorted(MARKDOWN_EXTENSIONS))


def _enumerate_markdown_paths(dir_path: Path) -> tuple[list[Path], list[str]]:
    """List every Markdown path under *dir_path*, recording what it could not read.

    ``os.walk(..., onerror=...)`` replaces ``Path.rglob("*.md")`` for exactly
    one reason: ``rglob`` **swallows** a ``scandir`` failure, so a
    subdirectory the process cannot list is indistinguishable from an empty
    one, and the walk reports success with no documents. That is what let one
    permission change silently orphan a whole corpus (#1444).

    Parity with the glob it replaces is deliberate in three places:

    * ``followlinks=False`` is what reproduces ``**``'s refusal to descend
      through a symlinked directory. Do not change it.
    * The suffix test is case-sensitive; see :data:`MARKDOWN_EXTENSIONS`.
    * The accumulated FULL paths are sorted once at the end, which is the
      order ``sorted(dir_path.rglob("*.md"))`` produced. Sorting per-directory
      basenames instead would not be the same order.

    A real directory or a symlinked directory named ``*.md`` lands in the
    walk's ``dirnames`` rather than its ``filenames``, so unlike the glob this
    never offers one as a candidate — measured, and the reason the caller's
    ``is_file()`` filter is now defence in depth rather than the only guard.

    Args:
        dir_path: Directory to walk.

    Returns:
        A tuple of (sorted candidate paths, one reason per unlistable
        subtree). An empty reasons list means the enumeration saw the whole
        tree.
    """
    reasons: list[str] = []

    def _record(error: OSError) -> None:
        """Record a subtree the walk could not list, then let it walk on.

        Args:
            error: The ``scandir`` failure, whose ``filename`` is the path
                that could not be listed.
        """
        reasons.append(f"cannot list {error.filename}: {error}")

    found: list[Path] = []
    for parent, _dirnames, filenames in os.walk(
        dir_path, onerror=_record, followlinks=False
    ):
        for name in filenames:
            if name.endswith(_MARKDOWN_SUFFIXES):
                found.append(Path(parent) / name)
    return sorted(found), reasons


# ---- MarkdownIngestor ----


class MarkdownIngestor(Ingestor):
    """Ingestor for existing Markdown (``.md``) files.

    Discovers ``.md`` files recursively, parses their content and
    frontmatter using ``python-frontmatter``, preserves existing
    formatting, and generates Creek-compatible frontmatter with a
    merge strategy that respects existing fields.
    """

    def discover(self, source_path: Path) -> list[RawDocument]:
        """Find all ``.md`` files at the given source path (recursively).

        If ``source_path`` is a file, returns a single-element list for
        that file. If it is a directory, it is walked recursively for
        ``*.md``. If the path does not exist, returns an empty list.

        Args:
            source_path: A file or directory path to search.

        Returns:
            A list of ``RawDocument`` objects for each discovered file.

        Raises:
            PartialDiscoveryError: When the directory walk could not list some
                subtree or could not read some candidate file. Carries the
                documents it did read, so the caller keeps the harvest
                while learning the enumeration was incomplete (#1444).
        """
        if not source_path.exists():
            return []

        if source_path.is_file():
            return self._read_single_file(source_path)

        return self._read_directory(source_path)

    def _read_single_file(self, file_path: Path) -> list[RawDocument]:
        """Read a single markdown file into a RawDocument.

        Args:
            file_path: Path to the markdown file.

        Returns:
            A single-element list containing the RawDocument.
        """
        raw_bytes = file_path.read_bytes()
        _text, encoding = normalize_encoding(raw_bytes)
        return [
            RawDocument(
                path=file_path,
                content=raw_bytes,
                metadata={"source_type": "markdown"},
                detected_encoding=encoding,
            )
        ]

    def _read_directory(self, dir_path: Path) -> list[RawDocument]:
        """Recursively discover all .md files in a directory.

        Two passes, because they fail in different ways and both failures
        matter: enumeration answers "which subtrees could be listed", reading
        answers "which candidates could be opened". Either can come back
        partial, and a partial pass reports itself by raising
        :class:`~creek.ingest.base.PartialDiscoveryError` **carrying everything it
        did read** — so an unreadable corner of the tree costs the tombing
        pass and never the ingest (#1444).

        Args:
            dir_path: Directory path to search.

        Returns:
            A list of RawDocument objects for each .md file read.

        Raises:
            PartialDiscoveryError: When any subtree could not be listed or any
                candidate file could not be read. Carries the documents that
                *were* read plus one reason per failure.
        """
        candidates, reasons = _enumerate_markdown_paths(dir_path)
        docs: list[RawDocument] = []
        for md_file in candidates:
            # Defence in depth (#1378): ``*.md`` also matches a real directory
            # and a dangling symlink, and ``read_bytes()`` on either raises.
            # Skipping them keeps an ordinary junk entry from being reported
            # as an unreadable part of the source. It is no longer what stands
            # between one bad entry and a buried corpus — that is
            # ``IngestResult.discovery_complete``'s job, which disarms the
            # tomb sweep for any pass that could not see the whole source
            # (#1444).
            #
            # ``is_file()`` is inside the ``try`` with the read, not before
            # it. ``Path.is_file()`` swallows ENOENT/ENOTDIR/EBADF/ELOOP but
            # NOT EACCES, so a permission failure from its internal ``stat``
            # — an ancestor's execute bit revoked between the enumeration
            # above and this entry — would otherwise escape ``_read_directory``
            # entirely, past the ``raise`` below, and discard every document
            # already read. The harvest survives a bad entry uniformly or the
            # guarantee is not one.
            try:
                if not md_file.is_file():
                    continue
                raw_bytes = md_file.read_bytes()
            except OSError as exc:
                reasons.append(f"cannot read {md_file}: {exc}")
                continue
            _text, encoding = normalize_encoding(raw_bytes)
            docs.append(
                RawDocument(
                    path=md_file,
                    content=raw_bytes,
                    metadata={"source_type": "markdown"},
                    detected_encoding=encoding,
                )
            )
        if reasons:
            raise PartialDiscoveryError(docs, reasons)
        return docs

    def parse(self, raw: RawDocument) -> list[ParsedFragment]:
        """Parse a raw markdown document, extracting frontmatter and content.

        Uses ``python-frontmatter`` to separate YAML frontmatter from
        the markdown body, and extracts a timestamp from frontmatter or
        filesystem metadata.

        FEAT-031: when frontmatter carries a ``published`` / ``date`` /
        ``created`` field that parses cleanly, the resulting datetime
        is stashed on ``ParsedFragment.metadata['authored_at']`` so
        :meth:`generate_frontmatter` can promote it into the Creek
        fragment. ``None`` is the honest answer when no such field
        exists — the filesystem mtime is *not* a substitute (it lives
        in :attr:`ParsedFragment.timestamp` for ID hashing only).

        Args:
            raw: The raw document to parse.

        Returns:
            A single-element list containing the parsed fragment.
        """
        text, _encoding = normalize_encoding(raw.content)
        fm_data, content = self._parse_frontmatter(text, raw.path)
        timestamp = self._resolve_timestamp(fm_data, raw.path)
        authored_at = _extract_authored_at_from_frontmatter(fm_data)

        return [
            ParsedFragment(
                content=content,
                metadata={
                    "existing_frontmatter": fm_data,
                    "authored_at": authored_at,
                },
                source_path=str(raw.path),
                timestamp=timestamp,
            )
        ]

    def _parse_frontmatter(self, text: str, path: Path) -> tuple[dict[str, Any], str]:
        """Parse YAML frontmatter from markdown text.

        A header that cannot be parsed does not cost the owner their note: the
        entire text becomes content. A privacy mark in that header still counts
        (:func:`_mark_kept_from`).

        Args:
            text: The full markdown text (possibly with frontmatter).
            path: The note's path, for the warning.

        Returns:
            A tuple of (frontmatter_dict, content_body).
        """
        try:
            post = frontmatter.loads(text)
        except (*FRONTMATTER_LOAD_ERRORS, *PARSER_FAULTS) as exc:
            # The type name only: a YAML error quotes the header it choked on.
            logger.warning(
                "The front matter of %s can't be read (%s), so the whole file "
                "is taken as text",
                path,
                type(exc).__name__,
            )
            return _mark_kept_from(text, path), text
        else:
            return post.metadata.copy(), post.content

    def _resolve_timestamp(self, fm_data: dict[str, Any], file_path: Path) -> datetime:
        """Resolve a timestamp from frontmatter or filesystem metadata.

        Checks frontmatter fields first (date, created, created_at),
        then falls back to the file's modification time.

        **This value is an identity anchor, not an authorship claim.**
        :func:`creek.ingest.base.generate_fragment_id` hashes it, so the
        fallback must be a pure function of the file's epoch mtime —
        invariant under the host's ``TZ`` env var, its tzdata, its DST
        state, and its operating system (#1329). That is exactly what
        :func:`~creek.ingest.base.file_modified_time` guarantees, and it is
        why this must never be "simplified" back to a bare
        ``datetime.fromtimestamp(mtime)`` (host-local, so one file mints one
        id per timezone) or to ``st_birthtime`` (present on macOS/BSD,
        absent on Linux, so one file mints one id per operating system).

        Authorship is ``authored_at``'s job (FEAT-031), which has its own
        frontmatter fields and its own backfill.

        Args:
            fm_data: Parsed frontmatter dictionary.
            file_path: Path to the source file.

        Returns:
            A timezone-aware datetime; UTC when it comes from the filesystem.
        """
        fm_ts = _extract_timestamp_from_frontmatter(fm_data)
        if fm_ts is not None:
            try:
                return normalize_timestamp(fm_ts, None)
            except ValueError:
                logger.warning("Invalid frontmatter timestamp: %s", fm_ts)

        return file_modified_time(file_path)

    def convert_to_markdown(self, fragment: ParsedFragment) -> str:
        """Return the fragment content as-is (already markdown).

        Since the source files are already markdown, this method simply
        returns the content without modification, preserving all
        existing formatting.

        Args:
            fragment: The parsed fragment to convert.

        Returns:
            The markdown content string.
        """
        return fragment.content

    def generate_frontmatter(self, fragment: ParsedFragment) -> dict[str, Any]:
        """Generate Creek-compatible YAML frontmatter for a parsed fragment.

        Builds Creek default fields (type, title, source, created) and
        merges them with any existing frontmatter from the original file.
        Existing fields take priority over Creek defaults.

        Args:
            fragment: The parsed fragment with metadata.

        Returns:
            A merged dict of frontmatter key-value pairs.
        """
        existing_fm = fragment.metadata.get("existing_frontmatter", {})
        platform = _infer_platform(Path(fragment.source_path))
        title = self._derive_title(fragment)

        creek_defaults: dict[str, Any] = {
            "type": "fragment",
            "title": title,
            "source": {
                "platform": platform,
                "original_file": fragment.source_path,
            },
            "created": fragment.timestamp.isoformat(),
        }

        # FEAT-031: surface the frontmatter-derived authored date when
        # we have one. ``None`` is omitted rather than serialised so
        # downstream readers fall through to the model default.
        authored_at: datetime | None = fragment.metadata.get("authored_at")
        if authored_at is not None:
            creek_defaults["authored_at"] = authored_at.isoformat()

        return _merge_frontmatter(creek_defaults, existing_fm)

    def _derive_title(self, fragment: ParsedFragment) -> str:
        """Derive a title from the fragment content or source path.

        Looks for a level-1 heading (``# Title``) in the content. Falls
        back to the filename stem if no heading is found.

        Args:
            fragment: The parsed fragment.

        Returns:
            The derived title string.
        """
        heading_match = re.match(r"^#\s+(.+)$", fragment.content, re.MULTILINE)
        if heading_match:
            return heading_match.group(1).strip()
        return Path(fragment.source_path).stem
