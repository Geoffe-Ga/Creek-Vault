"""``creek lint --check decision-source`` (#1488).

#1431 stopped ``creek fill`` naming a Decision note after an ``intimate``
fragment, and did nothing about a note already named that way. These run the
command over a vault holding one and read the report it wrote, because what
leaks is a filename.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.generate.decisions import DecisionCandidate, DecisionDetector
from creek.lint.checks import decision_source
from creek.lint.checks.decision_source import run
from creek.models import (
    Fragment,
    FragmentSource,
    PrivacyTier,
    SourcePlatform,
)
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

runner = CliRunner()

TITLE = "Whether to tell them about the affair"
FRAGMENT_ID = "frag-0123456789ab"


def _write_source(vault: Path, tier: PrivacyTier, **extras: object) -> Path:
    """Write the source fragment at *tier*."""
    return write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=FRAGMENT_ID,
            title=TITLE,
            source=FragmentSource(platform=SourcePlatform.JOURNAL),
            created=datetime(2026, 5, 1, tzinfo=UTC),
            privacy_tier=tier,
        ),
        body="A private paragraph.",
        extras=extras,
    )


def _write_decision(vault: Path, fragment_id: str = FRAGMENT_ID) -> Path:
    """Write the note a pre-#1431 run wrote: named after its source's title."""
    return DecisionDetector().create_decision_note(
        DecisionCandidate(
            fragment_id=fragment_id,
            fragment_title=TITLE,
            reason="It weighs telling against not telling.",
            detection_method="model",
            confidence=0.9,
        ),
        vault,
    )


def _findings(vault: Path) -> list[str]:
    """Run the check through the CLI and return the report's finding lines."""
    result = runner.invoke(
        app, ["lint", "--check", "decision-source", "--vault", str(vault)]
    )
    assert result.exit_code == 0, result.output
    (report,) = (vault / "00-Creek-Meta" / "Processing-Log").glob("lint-*.md")
    text = report.read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line.startswith("- source-")]


def test_a_note_named_after_a_now_intimate_fragment_is_reported(tmp_path: Path) -> None:
    """The report names the note's path and its source id, and not its title."""
    _write_source(tmp_path, PrivacyTier.INTIMATE)
    note = _write_decision(tmp_path)

    (finding,) = _findings(tmp_path)

    assert finding.startswith("- source-intimate:")
    assert f"`{note.relative_to(tmp_path)}`" in finding
    assert FRAGMENT_ID in finding
    assert TITLE not in finding
    assert str(tmp_path) not in finding


@pytest.mark.parametrize(
    ("undeclared", "reported"),
    [(PrivacyTier.PERSONAL, False), (PrivacyTier.INTIMATE, True)],
)
def test_a_source_with_no_tier_key_reads_as_the_shared_rule_says(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    undeclared: PrivacyTier,
    *,
    reported: bool,
) -> None:
    """The check asks Creek's one tier reader and adds no rule of its own."""
    source = _write_source(tmp_path, PrivacyTier.OPEN)
    lines = source.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [line for line in lines if not line.startswith("privacy_tier:")]
    assert len(kept) == len(lines) - 1
    source.write_text("".join(kept), encoding="utf-8")
    _write_decision(tmp_path)

    def shared_rule(raw: Mapping[str, object]) -> PrivacyTier:
        assert "privacy_tier" not in raw
        return undeclared

    monkeypatch.setattr(decision_source, "raw_privacy_tier", shared_rule)

    assert bool(_findings(tmp_path)) is reported


@pytest.mark.parametrize(
    "tier",
    [PrivacyTier.OPEN, PrivacyTier.PERSONAL, PrivacyTier.UNCLASSIFIED],
)
def test_a_source_below_intimate_is_not_reported(
    tmp_path: Path,
    tier: PrivacyTier,
) -> None:
    """Every tier ``generate_decisions`` still admits is left alone."""
    _write_source(tmp_path, tier)
    _write_decision(tmp_path)

    assert _findings(tmp_path) == []


def test_a_note_whose_source_is_gone_is_reported_differently(tmp_path: Path) -> None:
    """The orphan half carries its own token, so the two can be told apart."""
    _write_source(tmp_path, PrivacyTier.OPEN).unlink()
    note = _write_decision(tmp_path)

    (finding,) = _findings(tmp_path)

    assert finding.startswith("- source-missing:")
    assert note.name in finding
    assert "intimate" not in finding


def test_the_summary_does_not_say_how_many_are_intimate(tmp_path: Path) -> None:
    """An MCP caller at any ceiling is given the summary, so it counts both halves."""
    _write_source(tmp_path, PrivacyTier.INTIMATE)
    _write_decision(tmp_path)
    _write_decision(tmp_path, fragment_id="frag-gone")

    assert run(tmp_path).summary == (
        "2 Decision note(s) whose source fragment is intimate or gone"
    )


def test_an_archived_note_is_covered_too(tmp_path: Path) -> None:
    """A finished decision keeps its filename in ``08-Decisions/Archive``."""
    _write_source(tmp_path, PrivacyTier.INTIMATE)
    note = _write_decision(tmp_path)
    archive = tmp_path / "08-Decisions" / "Archive"
    archive.mkdir()
    note.rename(archive / note.name)

    (finding,) = _findings(tmp_path)

    assert "08-Decisions/Archive/" in finding


def test_one_intimate_claimant_of_a_shared_id_is_enough(tmp_path: Path) -> None:
    """Two files claiming the source id resolve to the more sensitive one."""
    source = _write_source(tmp_path, PrivacyTier.INTIMATE)
    source.rename(source.with_name("a-first.md"))
    _write_source(tmp_path, PrivacyTier.OPEN)
    _write_decision(tmp_path)

    (finding,) = _findings(tmp_path)

    assert finding.startswith("- source-intimate:")


def test_a_hand_typed_source_is_not_quoted_back(tmp_path: Path) -> None:
    """Text somebody typed where the id goes may be anything, a title included."""
    _write_decision(tmp_path, fragment_id="[[The affair]]")

    (finding,) = _findings(tmp_path)

    assert finding.startswith("- source-missing:")
    assert "The affair" not in finding


def test_a_note_that_records_no_source_is_the_owners_own(tmp_path: Path) -> None:
    """A Decision note written by hand has nothing to compare against."""
    active = tmp_path / "08-Decisions" / "Active"
    active.mkdir(parents=True)
    (active / f"{date(2026, 5, 1)}-mine.md").write_text(
        "---\ntype: decision\n---\n\nShould I move?\n", encoding="utf-8"
    )

    assert _findings(tmp_path) == []


def test_the_check_changes_nothing(tmp_path: Path) -> None:
    """Reporting is the whole remedy: the note is the owner's to rename."""
    _write_source(tmp_path, PrivacyTier.INTIMATE)
    note = _write_decision(tmp_path)
    before = note.read_bytes()

    _findings(tmp_path)

    assert note.read_bytes() == before
