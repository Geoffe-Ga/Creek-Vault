"""Blank lines of a kept report that the owner names (#2631).

``creek purge redact-report`` is the way to act on what
:mod:`creek.purge.report_mentions` found. It blanks whole lines, so that no
part of a title is left, and keeps every other byte and the number of lines,
so that the other places a purge named stay right.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from creek._fsio import atomic_rewrite_bytes
from creek.purge.audit import PurgeAuditEntry, PurgeAuditLog
from creek.purge.report_mentions import (
    REDACTED,
    is_report,
    line_numbers,
    line_ranges,
    redacted,
)

if TYPE_CHECKING:
    from pathlib import Path

    from creek.purge.audit import PurgeOutcomeStatus, PurgePhase

_OPERATION: Final[str] = "redact-report"
"""What the purge log calls it."""


@dataclass(frozen=True)
class LineChange:
    """One line that was named.

    Attributes:
        number: Which line, counted from 1.
        before: What it says.
        after: What it becomes. The same for a line with nothing to redact.
    """

    number: int
    before: str
    after: str


@dataclass(frozen=True)
class ReportRedaction:
    """What a redaction does to one report.

    Attributes:
        path: The report's own path, relative to the vault, every link followed.
        changes: The lines named, in order.
    """

    path: str
    changes: tuple[LineChange, ...]


def redact_report(
    vault_path: Path, report: str, lines: str, *, apply: bool
) -> ReportRedaction:
    """Blank some lines of a kept report, or show what that would do.

    The caller holds the vault's content lock when it applies.

    Args:
        vault_path: The vault root.
        report: The report, relative to the vault.
        lines: The lines, as a purge gives them: ``14,32,40-52``.
        apply: Write the change. Without it nothing is written or logged.

    Returns:
        The lines before and after.

    Raises:
        ValueError: If *report* is not a kept report of this vault, or a line
            is not in it or belongs to its header.
        OSError: If the report can't be read or written.
    """
    page = vault_path / report
    if not is_report(vault_path, page):
        msg = (
            f"{report!r} is not a report of this vault. This command only opens "
            "00-Creek-Meta/State/*.md, and lint-*.md and review-queue-*.md in "
            "00-Creek-Meta/Processing-Log."
        )
        raise ValueError(msg)
    real = page.resolve(strict=True)
    parts = real.read_bytes().split(b"\n")
    numbers = line_numbers(lines, len(parts) - (not parts[-1]))
    header = _header_length(parts)
    if numbers[0] <= header:
        msg = (
            f"Lines 1 to {header} are the report's header, which Creek reads. "
            "Leave them out, or change them in an editor."
        )
        raise ValueError(msg)
    changes: list[LineChange] = []
    for number in numbers:
        before = parts[number - 1].decode("utf-8", errors="surrogateescape")
        after = redacted(before)
        parts[number - 1] = after.encode("utf-8", errors="surrogateescape")
        changes.append(LineChange(number, before, after))
    relpath = real.relative_to(vault_path.resolve()).as_posix()
    if apply:
        _write(vault_path, real, b"\n".join(parts), relpath, line_ranges(numbers))
    return ReportRedaction(relpath, tuple(changes))


def _header_length(parts: list[bytes]) -> int:
    """Return how many lines a report's front matter takes, fences included."""
    if parts[0].removeprefix(b"\xef\xbb\xbf").rstrip() != b"---":
        return 0
    closing = (at for at, line in enumerate(parts[1:], 2) if line.rstrip() == b"---")
    return next(closing, 0)


def _write(vault_path: Path, page: Path, data: bytes, relpath: str, lines: str) -> None:
    """Write a redacted report between the two lines the purge log keeps of it.

    Args:
        vault_path: The vault root.
        page: The report's own file.
        data: Its new contents.
        relpath: Its vault-relative path, for the log.
        lines: The lines changed, for the log.
    """
    log = PurgeAuditLog(vault_path)
    operation_id = uuid.uuid4().hex

    def record(
        phase: PurgePhase,
        status: PurgeOutcomeStatus | None = None,
        failure_reason: str | None = None,
    ) -> None:
        """Append one entry: where, and never what stood there."""
        log.append(
            PurgeAuditEntry(
                operation=_OPERATION,
                criteria={"report": relpath, "lines": lines},
                phase=phase,
                operation_id=operation_id,
                status=status,
                failure_reason=failure_reason,
            )
        )

    record("intent")
    try:
        atomic_rewrite_bytes(page, data)
    except BaseException as exc:
        record("outcome", "partial", type(exc).__name__)
        raise
    record("outcome", "complete")


__all__ = ["REDACTED", "LineChange", "ReportRedaction", "redact_report"]
