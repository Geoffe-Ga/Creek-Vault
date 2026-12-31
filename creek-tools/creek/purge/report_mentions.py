"""Where the reports Creek keeps still name a note that was erased (#2631).

The owner keeps past reports, so a purge changes none. It says which lines of
them name an erased note, and ``creek purge redact-report`` shows those lines
and can blank them. The reports are:

* ``00-Creek-Meta/State/*.md``, from ``creek state``;
* ``00-Creek-Meta/Processing-Log/lint-<date>.md``, from ``creek lint``;
* ``00-Creek-Meta/Processing-Log/review-queue-<time>.md``, from
  ``creek process``.

A report is searched for names: the note's id, title, aliases and file name,
and those of a page that was named after it. A line that quotes the note
without naming it is not found. What is reported is a path and line numbers,
never a word of the line, because the purge log keeps it.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from fnmatch import fnmatchcase
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import unquote

from creek.purge.audit import ReportMention

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

logger = logging.getLogger(__name__)

_REPORTS: Final[dict[Path, tuple[str, ...]]] = {
    Path("00-Creek-Meta", "State"): ("*.md",),
    Path("00-Creek-Meta", "Processing-Log"): ("lint-*.md", "review-queue-*.md"),
}
"""Each report folder, and the names of the reports directly in it."""

REDACTED: Final[str] = "[redacted by owner]"
"""What stands on a line the owner redacted, in place of all its words."""

_SHAPE: Final[re.Pattern[str]] = re.compile(
    r"\s*(?:>[ \t]*)*(?:#{1,6}[ \t]+|(?:[-*+]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?)?"
)
"""What makes a line a quote, a heading, a list item or a task."""

_CELL_EDGE: Final[re.Pattern[str]] = re.compile(r"(?<!\\)\|")

_WORD: Final[re.Pattern[str]] = re.compile(r"[^\W_]+")

_STANDS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\[\[([^\[\]|#]*)[^\[\]|]*(?:\|([^\[\]]*))?\]\]"),
    re.compile(r"\[([^\[\]]*)\]\(([^()]*)\)"),
    re.compile(r"`([^`]+)`"),
    re.compile(r"\*\*(.+?)\*\*"),
    re.compile(r"\"([^\"]+)\"|\u201c([^\u201d]+)\u201d"),
    re.compile(r"(?<!\w)'(.+?)'(?!\w)|\u2018(.+?)\u2019(?!\w)"),
)
"""Where a report sets a name apart: a link, code, bold or quotes."""

_MIN_PHRASE_LETTERS: Final[int] = 8
"""How long a title of several words is before it is looked for in plain text."""

_Phrases = dict[str, "_Phrases"]
"""Phrases as a tree of words. A phrase ends where the key ``""`` is."""


class ErasedNames:
    """Every name of the pages one purge erased.

    A title is matched as a whole phrase, in any case and whatever marks stand
    around its words, so an escaped or linked title and a file name made from
    it are found too. One word, a few letters or a bare date would match lines
    that have nothing to do with the note. Such a name counts only where it
    stands alone: in a link, in quotes, in code or bold, as a file name, or as
    a whole list item.
    """

    def __init__(self) -> None:
        """Start with no names."""
        self._phrases: _Phrases = {}
        self._short: set[tuple[str, ...]] = set()

    def __bool__(self) -> bool:
        """Whether there is any name to look for."""
        return bool(self._phrases or self._short)

    def add(self, names: Iterable[str], *, note_id: str = "") -> None:
        """Add the names of one page.

        Args:
            names: Its title, aliases and file name without the extension.
            note_id: Its id, or ``""`` for none.
        """
        for name in {note_id, *names}:
            words = _words(name)
            if len(words) > 1 and (name == note_id or _is_distinctive(words)):
                self._add_phrase(words)
            elif name.strip():
                self._short.add(words or (name.strip(),))

    def _add_phrase(self, words: tuple[str, ...]) -> None:
        """Add *words* to the tree of phrases."""
        node = self._phrases
        for word in words:
            node = node.setdefault(word, {})
        node[""] = {}

    def are_in(self, line: str) -> bool:
        """Whether *line* holds one of the names.

        Args:
            line: One line of a report. A link in it may be percent-encoded.
        """
        spellings = (line, unquote(line)) if "%" in line else (line,)
        return any(self._phrase_in(text) or self._short_in(text) for text in spellings)

    def _phrase_in(self, text: str) -> bool:
        """Whether a phrase starts at any word of *text*."""
        words = _words(text) if self._phrases else ()
        return any(self._starts_at(words, at) for at in range(len(words)))

    def _starts_at(self, words: tuple[str, ...], at: int) -> bool:
        """Whether a phrase starts at the word *at* of *words*."""
        node = self._phrases
        for word in words[at:]:
            if "" in node:
                return True
            if word not in node:
                return False
            node = node[word]
        return "" in node

    def _short_in(self, text: str) -> bool:
        """Whether a short name stands alone in *text*."""
        return bool(self._short) and any(
            (_words(name) or (name.strip(),)) in self._short
            for name in _names_set_apart(text)
        )


def _words(text: str) -> tuple[str, ...]:
    """Return the words of *text*, folded so that spellings of one compare equal."""
    return tuple(_WORD.findall(unicodedata.normalize("NFKC", text).casefold()))


def _is_distinctive(words: tuple[str, ...]) -> bool:
    """Whether a name of these words can be looked for in plain text."""
    letters = "".join(words)
    return len(letters) >= _MIN_PHRASE_LETTERS and not letters.isdecimal()


def _names_set_apart(text: str) -> Iterator[str]:
    """Yield what a line sets apart as a name, and the file a path ends in."""
    yield text[_shape_of(text) :]
    for pattern in _STANDS:
        for span in chain.from_iterable(
            found.groups() for found in pattern.finditer(text)
        ):
            if span:
                yield span
                yield span.rpartition("/")[2].removesuffix(".md")


def _shape_of(line: str) -> int:
    """Return how many characters at the start of *line* only give it its shape."""
    shape = _SHAPE.match(line)
    return shape.end() if shape is not None else 0


def redacted(line: str) -> str:
    """Return *line* with the marker in place of its words.

    Args:
        line: One line, without its line feed.

    Returns:
        A line of the same shape: a list item stays one, and a table row keeps
        its number of cells. A blank or redacted line comes back as it is.
    """
    words = line.rstrip()
    if not words:
        return line
    tail = line[len(words) :]
    edges = len(_CELL_EDGE.findall(words))
    if edges > 1 and words.lstrip().startswith("|") and words.endswith("|"):
        return f"| {REDACTED} |{'  |' * (edges - 2)}{tail}"
    return f"{line[: _shape_of(words)]}{REDACTED}{tail}"


def line_ranges(numbers: Iterable[int]) -> str:
    """Return rising line numbers as ``--lines`` takes them: ``14,32,40-52``."""
    runs: list[list[int]] = []
    for number in numbers:
        if runs and runs[-1][1] == number - 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ",".join(
        f"{first}-{last}" if last > first else str(first) for first, last in runs
    )


_RANGE: Final[re.Pattern[str]] = re.compile(r"\s*(\d{1,9})(?:\s*-\s*(\d{1,9}))?\s*")


def line_numbers(said: str, total: int) -> list[int]:
    """Read line numbers written as :func:`line_ranges` writes them.

    Args:
        said: The numbers, such as ``14,32,40-52``.
        total: How many lines the report has.

    Returns:
        The numbers, each once, in rising order.

    Raises:
        ValueError: If one is not a number, or the report has no such line.
    """
    numbers: set[int] = set()
    for part in said.split(","):
        found = _RANGE.fullmatch(part)
        if found is None:
            msg = f"{said!r} is not a list of line numbers. Write it like 14,32,40-52."
            raise ValueError(msg)
        first = int(found[1])
        last = int(found[2] or first)
        if not 1 <= first <= last <= total:
            msg = f"There is no line {part.strip()}. The report has lines 1 to {total}."
            raise ValueError(msg)
        numbers.update(range(first, last + 1))
    return sorted(numbers)


def is_report(vault_path: Path, page: Path) -> bool:
    """Whether *page*, once every link is followed, is a report of this vault.

    Args:
        vault_path: The vault root.
        page: Any path.

    Returns:
        ``False`` too for a file that is not there.
    """
    try:
        real = page.resolve(strict=True)
        folder = real.parent.relative_to(vault_path.resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    return real.is_file() and _has_report_name(real.name, _REPORTS.get(folder, ()))


def _has_report_name(name: str, patterns: tuple[str, ...]) -> bool:
    """Whether a file name is that of a report in a folder with these patterns."""
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def find_mentions(
    vault_path: Path, erased: ErasedNames
) -> tuple[list[ReportMention], list[str]]:
    """Find the lines of the kept reports that name an erased note.

    Args:
        vault_path: The vault root.
        erased: The names to look for. With none, no report is read.

    Returns:
        The reports that name one, and the vault-relative paths of those that
        could not be read in full: never leave the owner to take an unread
        report for one that names nothing.
    """
    mentions: list[ReportMention] = []
    unread: list[str] = []
    if not erased:
        return mentions, unread
    for page in _pages(vault_path, unread):
        relpath = page.relative_to(vault_path).as_posix()
        try:
            data = page.read_bytes()
        except OSError as exc:
            # The type alone: a message can quote more than the path.
            logger.warning("Could not read %s (%s)", relpath, type(exc).__name__)
            unread.append(relpath)
            continue
        text = data.decode("utf-8", errors="replace")
        if "\ufffd" in text:
            unread.append(relpath)
        lines = line_ranges(
            number
            for number, line in enumerate(text.split("\n"), start=1)
            if erased.are_in(line) and redacted(line) != line
        )
        if lines:
            mentions.append(ReportMention(path=relpath, lines=lines))
    return mentions, unread


def _pages(vault_path: Path, unread: list[str]) -> Iterator[Path]:
    """Yield each report once, in path order within its folder.

    Args:
        vault_path: The vault root.
        unread: Takes each folder that can't be listed, and each folder or
            report that is a link to something else than a report.
    """
    for reldir, patterns in _REPORTS.items():
        names = _names_in(vault_path, reldir)
        if names is None:
            unread.append(reldir.as_posix())
            continue
        for name in names:
            page = vault_path / reldir / name
            if not _has_report_name(name, patterns):
                continue
            if not page.is_symlink():
                yield page
            # ``latest.md`` is a link to a week's file, which is listed itself.
            # One whose week was deleted leads nowhere.
            elif page.exists() and not is_report(vault_path, page):
                unread.append((reldir / name).as_posix())


def _names_in(vault_path: Path, reldir: Path) -> list[str] | None:
    """Return the names in one report folder, or ``None`` if it can't be read.

    Args:
        vault_path: The vault root.
        reldir: The folder. Creek does not follow one that is itself a link.
    """
    folder = vault_path / reldir
    if not folder.exists():
        return []
    if folder.resolve() != vault_path.resolve() / reldir:
        return None
    try:
        return sorted(entry.name for entry in folder.iterdir())
    except OSError:
        return None


__all__ = [
    "REDACTED",
    "ErasedNames",
    "ReportMention",
    "find_mentions",
    "is_report",
    "line_numbers",
    "line_ranges",
    "redacted",
]
