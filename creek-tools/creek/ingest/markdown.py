"""Markdown file ingestor for the Creek ingest pipeline.

Ingests existing ``.md`` files by preserving their content, detecting or
merging YAML frontmatter, and normalizing formatting. Files that already
have frontmatter get Creek fields merged in as defaults (existing fields
take priority). Files without frontmatter receive fresh Creek frontmatter.

Exports:
    MarkdownIngestor: Concrete ``Ingestor`` subclass for markdown files.
    _enumerate_markdown_paths: Walk a directory for ``.md`` paths, reporting
        every subtree it could not list.
    _detect_document_type: Classify content as journal, essay, technical, or notes.
    _infer_platform: Map document type and path to a ``SourcePlatform``.
    _merge_frontmatter: Merge Creek defaults with existing frontmatter.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
from creek.models import SourcePlatform

if TYPE_CHECKING:
    from datetime import datetime

logger = logging.getLogger(__name__)

# ---- Pattern Constants ----

_JOURNAL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^\d{4}-\d{2}-\d{2}", re.MULTILINE),
    re.compile(r"(?i)\bdear diary\b"),
    re.compile(r"(?i)\btoday i\b"),
    re.compile(r"(?i)\breflect(?:ed|ing)?\b"),
]
"""Regex patterns that indicate journal-style content."""

_ESSAY_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)^#{1,2}\s+introduction", re.MULTILINE),
    re.compile(r"(?i)^#{1,2}\s+conclusion", re.MULTILINE),
    re.compile(r"(?i)\bthesis\b"),
    re.compile(r"(?i)\bin this essay\b"),
]
"""Regex patterns that indicate essay-style content."""

_TECHNICAL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"```\w+", re.MULTILINE),
    re.compile(r"(?i)\bapi\b"),
    re.compile(r"(?i)\bconfiguration\b"),
    re.compile(r"(?i)\bfunction\b"),
]
"""Regex patterns that indicate technical content."""

_JOURNAL_PATH_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)/daily/"),
    re.compile(r"(?i)/journal/"),
    re.compile(r"(?i)/diary/"),
]
"""Path patterns that indicate journal content."""

_ESSAY_PATH_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)/essay"),
    re.compile(r"(?i)/writing/"),
]
"""Path patterns that indicate essay content."""

# ---- Score Thresholds ----

_TYPE_SCORE_THRESHOLD = 2
"""Minimum pattern match count to classify as a specific document type."""


# ---- Helper Functions ----


def _detect_document_type(content: str) -> str:
    """Classify markdown content as journal, essay, technical, or notes.

    Uses regex pattern matching to score content against known patterns
    for each document type. Returns the type with the highest score
    above the threshold, or ``'notes'`` as the default.

    Args:
        content: The markdown content body to classify.

    Returns:
        One of ``'journal'``, ``'essay'``, ``'technical'``, or ``'notes'``.
    """
    if not content.strip():
        return "notes"

    scores: dict[str, int] = {
        "journal": _count_pattern_matches(content, _JOURNAL_PATTERNS),
        "essay": _count_pattern_matches(content, _ESSAY_PATTERNS),
        "technical": _count_pattern_matches(content, _TECHNICAL_PATTERNS),
    }

    best_type = max(scores, key=lambda k: scores[k])
    if scores[best_type] >= _TYPE_SCORE_THRESHOLD:
        return best_type

    return "notes"


def _count_pattern_matches(content: str, patterns: list[re.Pattern[str]]) -> int:
    """Count how many patterns match within the content.

    Args:
        content: The text to search.
        patterns: A list of compiled regex patterns.

    Returns:
        The number of patterns that matched at least once.
    """
    return sum(1 for p in patterns if p.search(content))


def _infer_platform(document_type: str, file_path: Path) -> SourcePlatform:
    """Infer the source platform from document type and file path.

    First checks the document type for a direct mapping. If the type
    is ``'notes'``, falls back to path-based heuristics (e.g., files
    in a ``daily/`` or ``journal/`` directory are classified as journal).
    Generic markdown notes default to :attr:`SourcePlatform.MARKDOWN`
    so the writer routes them to the dedicated ``Notes`` subfolder.

    Args:
        document_type: The detected document type (journal, essay, etc.).
        file_path: The path to the source markdown file.

    Returns:
        The inferred ``SourcePlatform`` enum value.
    """
    type_map: dict[str, SourcePlatform] = {
        "journal": SourcePlatform.JOURNAL,
        "essay": SourcePlatform.ESSAY,
        "technical": SourcePlatform.CODE,
    }

    if document_type in type_map:
        return type_map[document_type]

    return _infer_platform_from_path(file_path)


def _infer_platform_from_path(file_path: Path) -> SourcePlatform:
    """Infer platform from directory path patterns.

    Args:
        file_path: The path to check for known directory patterns.

    Returns:
        The inferred ``SourcePlatform`` enum value.
    """
    path_str = str(file_path)

    if any(p.search(path_str) for p in _JOURNAL_PATH_PATTERNS):
        return SourcePlatform.JOURNAL

    if any(p.search(path_str) for p in _ESSAY_PATH_PATTERNS):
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
        the markdown body. Detects document type from content patterns
        and extracts a timestamp from frontmatter or filesystem metadata.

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
        fm_data, content = self._parse_frontmatter(text)
        document_type = _detect_document_type(content)
        timestamp = self._resolve_timestamp(fm_data, raw.path)
        authored_at = _extract_authored_at_from_frontmatter(fm_data)

        return [
            ParsedFragment(
                content=content,
                metadata={
                    "existing_frontmatter": fm_data,
                    "document_type": document_type,
                    "authored_at": authored_at,
                },
                source_path=str(raw.path),
                timestamp=timestamp,
            )
        ]

    def _parse_frontmatter(self, text: str) -> tuple[dict[str, Any], str]:
        """Parse YAML frontmatter from markdown text.

        Handles malformed frontmatter gracefully by treating the entire
        text as content if parsing fails.

        Args:
            text: The full markdown text (possibly with frontmatter).

        Returns:
            A tuple of (frontmatter_dict, content_body).
        """
        try:
            post = frontmatter.loads(text)
        except Exception:
            logger.warning("Failed to parse frontmatter, treating as plain content")
            return {}, text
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
        document_type = fragment.metadata.get("document_type", "notes")
        existing_fm = fragment.metadata.get("existing_frontmatter", {})
        platform = _infer_platform(document_type, Path(fragment.source_path))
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
