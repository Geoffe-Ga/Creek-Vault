"""Where a markdown document is *code*, so link syntax there is not a link.

A page that documents wiki-link syntax writes `` `[[note-name]]` `` without
linking anything. Every scanner that asks "what does this page link to?"
therefore reads its matches through :func:`finditer_outside_code` (#1460).

The rules are CommonMark's, narrowed to what the question needs: fenced
blocks (backtick or tilde, also inside a quote or a list item) and inline code
spans, which end with their block. Indented code blocks are not recognised —
four spaces inside a list is ordinary text, and telling the two apart needs a
full parser. When a construct is ambiguous the text counts as prose, so the
worst case is the finding a scanner already reported.

**Not for the purge engine.** A right-to-be-forgotten sweep asks whether a
file still *names* the purged page, not whether it links it, and a code fence
is as readable as any other line. Its matching in :mod:`creek.purge.engine`
stays code-blind on purpose, pinned by
``test_a_purge_still_removes_a_name_written_inside_code``. The wiki-link
pattern in :mod:`creek.generate.state_tiers` is unaffected too: it parses
single frontmatter values, never prose.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator

_FRONTMATTER_RE: Final[re.Pattern[str]] = re.compile(
    r"---[ \t]*\r?\n.*?^---[ \t]*\r?$",
    re.DOTALL | re.MULTILINE,
)
"""A leading YAML block. YAML has no code spans, so its backticks open nothing."""

_LINE_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<quote>(?:[ \t]*>)*)"
    r"(?P<indent>[ \t]*)"
    r"(?P<markers>(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)*)",
)
"""The containers a line sits in: quote markers, indentation, list markers."""

_FENCE_OPEN_RE: Final[re.Pattern[str]] = re.compile(r"(`{3,})[^`]*|(~{3,}).*")
"""A line opening a fence. A backtick fence's info string holds no backtick."""

_OWN_BLOCK_RE: Final[re.Pattern[str]] = re.compile(r"#{1,6}(?:[ \t]|$)|\|")
"""A heading or a table row: one-line blocks no code span can leave."""

_BACKTICKS_RE: Final[re.Pattern[str]] = re.compile(r"`+")
"""One maximal run of backticks."""

_INLINE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"\\[\\`]|\[\[[^\[\]\n]+\]\]|(?P<ticks>`+)",
)
"""What decides whether a backtick run opens a span, read left to right.

An escaped backtick opens nothing, and a wiki-link that starts first keeps the
backticks in its title.
"""


@dataclass(frozen=True)
class _Line:
    """One physical line and the containers around its text.

    Attributes:
        start: Offset of the line's first character.
        end: Offset just past the line, its newline included.
        depth: How many quote markers precede the text.
        indent: Width of the indentation after them.
        marker_width: Width of the list markers after that, 0 without one.
        text: The rest of the line, without its line ending.
    """

    start: int
    end: int
    depth: int
    indent: int
    marker_width: int
    text: str


@dataclass(frozen=True)
class _Fence:
    """An open fenced block.

    Attributes:
        start: Offset of the line that opened it.
        ticks: The opening run, whose character and length decide the close.
        depth: Quote depth it was opened at.
        indent: Indentation a line needs to stay inside its list item.
    """

    start: int
    ticks: str
    depth: int
    indent: int

    def holds(self, line: _Line) -> bool:
        """Return whether *line* is still inside the containers of this fence."""
        if line.depth < self.depth:
            return False
        return not line.text.strip() or line.indent >= self.indent

    def closed_by(self, line: _Line) -> bool:
        """Return whether *line* is this fence's closing line."""
        text = line.text.strip()
        return (
            line.depth == self.depth
            and not line.marker_width
            and len(text) >= len(self.ticks)
            and not text.strip(self.ticks[0])
        )


def _iter_lines(content: str, start: int) -> Iterator[_Line]:
    r"""Yield every line of *content* from offset *start*, split on ``\n`` only."""
    while start < len(content):
        newline = content.find("\n", start)
        end = len(content) if newline < 0 else newline + 1
        raw = content[start:end].rstrip("\r\n")
        prefix = _LINE_PREFIX_RE.match(raw)
        # Every part of the prefix is optional, so the match cannot fail.
        width = prefix.end() if prefix else 0
        yield _Line(
            start=start,
            end=end,
            depth=prefix["quote"].count(">") if prefix else 0,
            indent=len(prefix["indent"]) if prefix else 0,
            marker_width=len(prefix["markers"]) if prefix else 0,
            text=raw[width:],
        )
        start = end


def _opened_fence(line: _Line) -> _Fence | None:
    """Return the fence *line* opens, or ``None``."""
    match = _FENCE_OPEN_RE.fullmatch(line.text)
    if match is None:
        return None
    return _Fence(
        start=line.start,
        ticks=match[1] or match[2],
        depth=line.depth,
        indent=line.indent + line.marker_width if line.marker_width else 0,
    )


@dataclass
class _Scanner:
    """Collects the code regions of one document, line by line.

    Attributes:
        content: The whole document.
        regions: ``(start, end)`` offsets found so far, in document order.
        fence: The fenced block being read, if any.
        block: ``(start, end, quote depth)`` of the open paragraph, if any.
    """

    content: str
    regions: list[tuple[int, int]] = field(default_factory=list)
    fence: _Fence | None = None
    block: tuple[int, int, int] | None = None

    def feed(self, line: _Line) -> None:
        """Consume one line."""
        if self.fence is not None and self._in_fence(self.fence, line):
            return
        self.fence = _opened_fence(line)
        if self.fence is not None:
            self._end_block()
        else:
            self._extend_block(line)

    def finish(self) -> list[tuple[int, int]]:
        """Close whatever is still open at the end and return the regions."""
        self._end_block()
        if self.fence is not None:
            self.regions.append((self.fence.start, len(self.content)))
        return self.regions

    def _in_fence(self, fence: _Fence, line: _Line) -> bool:
        """Read *line* against the open *fence*; ``False`` when it is outside.

        A fence also ends when the quote or list item holding it does, in
        which case the line belongs to whatever comes next.
        """
        if not fence.holds(line):
            self.regions.append((fence.start, line.start))
            self.fence = None
            return False
        if fence.closed_by(line):
            self.regions.append((fence.start, line.end))
            self.fence = None
        return True

    def _extend_block(self, line: _Line) -> None:
        """Add a prose line to the open paragraph, or start a new one."""
        if not line.text.strip():
            self._end_block()
            return
        alone = _OWN_BLOCK_RE.match(line.text) is not None
        if self.block is not None and (
            alone or line.marker_width or line.depth != self.block[2]
        ):
            self._end_block()
        start = line.start if self.block is None else self.block[0]
        self.block = (start, line.end, line.depth)
        if alone:
            self._end_block()

    def _end_block(self) -> None:
        """Find the code spans of the open paragraph and close it."""
        if self.block is not None:
            start, end, _ = self.block
            self.regions.extend(_inline_spans(self.content, start, end))
        self.block = None


def _inline_spans(content: str, start: int, end: int) -> Iterator[tuple[int, int]]:
    """Yield the inline code spans of one block, delimiters included.

    A run of *n* backticks closes only at the next run of exactly *n*; one
    that never closes is literal text. Runs are bucketed by length and each
    bucket is consumed once, so a block full of unpaired runs stays linear.
    """
    runs: dict[int, list[int]] = {}
    for run in _BACKTICKS_RE.finditer(content, start, end):
        runs.setdefault(len(run[0]), []).append(run.start())
    for bucket in runs.values():
        bucket.reverse()
    pos = start
    while (token := _INLINE_TOKEN_RE.search(content, pos, end)) is not None:
        pos = token.end()
        if token["ticks"] is None:
            continue
        width = len(token["ticks"])
        closers = runs.get(width, [])
        while closers and closers[-1] < pos:
            closers.pop()
        if closers:
            pos = closers.pop() + width
            yield token.start(), pos


def code_regions(content: str) -> list[tuple[int, int]]:
    """Return the ``(start, end)`` offsets of every code region of *content*.

    Args:
        content: A markdown document, with or without frontmatter.

    Returns:
        Non-overlapping half-open ranges in document order: fenced blocks
        with their fence lines, and inline spans with their backticks.
    """
    if "`" not in content and "~~~" not in content:
        return []
    header = _FRONTMATTER_RE.match(content)
    scanner = _Scanner(content)
    for line in _iter_lines(content, header.end() if header else 0):
        scanner.feed(line)
    return scanner.finish()


def finditer_outside_code(
    pattern: re.Pattern[str],
    content: str,
    *,
    target_group: int = 0,
) -> Iterator[re.Match[str]]:
    """Yield *pattern*'s matches in *content* that do not lie in code.

    A match counts as code when it starts there, or when *target_group* does:
    a stray ``[`` in prose can pair with a ``](…)`` inside a span. A link
    whose *text* is code (``[`foo.py`](foo.md)``) is still a link. After a
    match in code the search resumes at the end of that region, so half a link
    inside a span cannot swallow a real one after it.

    Args:
        pattern: The link pattern to look for.
        content: A markdown document.
        target_group: The group that must be outside code as well.

    Yields:
        Matches outside code, in document order.
    """
    match = pattern.search(content)
    if match is None:
        return
    regions = code_regions(content)
    starts = [start for start, _ in regions]
    while match is not None:
        resume = match.end()
        code_end = max(
            _region_end(regions, starts, match.start()),
            _region_end(regions, starts, match.start(target_group)),
        )
        if code_end:
            resume = code_end
        else:
            yield match
        match = pattern.search(content, resume)


def _region_end(regions: list[tuple[int, int]], starts: list[int], pos: int) -> int:
    """Return the end of the region holding *pos*, or 0 when it is in none."""
    index = bisect_right(starts, pos) - 1
    if index < 0 or pos >= regions[index][1]:
        return 0
    return regions[index][1]
