"""A note's file name carries the day its writer gave it (#2399)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest
from pydantic import BaseModel
from typer.testing import CliRunner

from creek.main import app
from creek.models import Eddy, Fragment, FragmentSource, SourcePlatform
from creek.vault.writer import _extract_date_str

if TYPE_CHECKING:
    from pathlib import Path

_PACIFIC = timezone(timedelta(hours=-8))


def _fragment(**dates: datetime | None) -> Fragment:
    """Return a fragment with these dates.

    Args:
        **dates: ``created`` and ``authored_at``.

    Returns:
        The fragment.
    """
    return Fragment(
        id="frag-000000000001",
        title="A note",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        **dates,
    )


def test_a_dated_note_is_filed_under_that_date(tmp_path: Path) -> None:
    """The command a person runs, and the name they find in Obsidian."""
    vault, note = tmp_path / "vault", tmp_path / "note.md"
    note.write_text("---\ndate: 2026-11-02\n---\n# Beans\n\nWords.", encoding="utf-8")
    runner = CliRunner()
    assert runner.invoke(app, ["init", "--vault", str(vault)]).exit_code == 0
    args = ["ingest", "--type", "markdown", "--input", str(note), "--vault", str(vault)]

    for _again in range(2):
        assert runner.invoke(app, [*args, "--yes"]).exit_code == 0

    filed = [path.name for path in (vault / "01-Fragments").rglob("*.md")]
    assert filed == ["2026-11-02-Beans.md"]


@pytest.mark.parametrize(
    ("created", "authored_at", "expected"),
    [
        # A bare date, kept as midnight UTC beside its shifted twin.
        (
            datetime(2026, 11, 1, 16, tzinfo=_PACIFIC),
            datetime(2026, 11, 2, tzinfo=UTC),
            "2026-11-02",
        ),
        # A chat turn at 9 PM in California is that evening's, not UTC's.
        (
            datetime(2026, 11, 1, 21, tzinfo=_PACIFIC),
            datetime(2026, 11, 2, 5, tzinfo=UTC),
            "2026-11-01",
        ),
        # A document with no date of its own, stamped in UTC.
        (datetime(2026, 11, 2, 5, tzinfo=UTC), None, "2026-11-01"),
        (datetime(2026, 11, 2, 9, tzinfo=UTC), None, "2026-11-02"),
        # Midnight exactly is a date somebody wrote, in whatever zone.
        (datetime(2026, 11, 2, tzinfo=UTC), None, "2026-11-02"),
    ],
)
def test_the_day_is_the_owners(
    created: datetime, authored_at: datetime | None, expected: str
) -> None:
    """A date given outright is kept; a moment is the owner's own day."""
    fragment = _fragment(created=created, authored_at=authored_at)
    assert _extract_date_str(fragment) == expected


class _Undated(BaseModel):
    """A model with no date at all."""


def test_a_plain_date_and_no_date_still_work() -> None:
    """Other kinds of note carry a date, or none at all."""
    eddy = Eddy.model_construct(formed=date(2026, 3, 4))
    assert _extract_date_str(eddy) == "2026-03-04"
    assert _extract_date_str(_Undated()) == date.today().isoformat()
