"""End-to-end reachability of ``08-Decisions/`` via praxis (issue #877).

The unit suites pin each half of the fix in isolation. This suite pins the
thing the operator actually cares about: that a fragment carrying real
deliberation signals, run through the shipped CLI, ends up producing a
Decision note — a folder that was **structurally unreachable** before #877.

Why it was unreachable: ``DecisionDetector._detect_pattern``
(``creek/generate/decisions.py``) requires all three of
``praxis_potential == "explicit"``, ``voice.confidence == "exploring"``, and
an ``{F1, F4}`` or ``{F1, F5}`` frequency overlap. Nothing in the pipeline
ever wrote ``praxis_potential``, so the first condition was false for 100%
of the 35,330-fragment demo vault and the pattern strategy could never
fire. Only the *keyword* strategy — a title-substring match — could ever
produce a Decision note.

Which is exactly the trap this test is built to avoid. The fixture title
contains **none** of ``DECISION_KEYWORDS``, so the keyword strategy cannot
fire; the note asserted below can only exist if the pattern strategy ran,
and the pattern strategy can only run if ``praxis_potential`` was actually
written. Assertions on ``detection_method`` make that explicit rather than
implicit.

Since #2158 ``praxis_potential`` is a model judgment, so the classify step
runs ``--method llm`` against a canned provider (:mod:`tests.canned_model`):
the real prompt, parser and merges run, and the verdict is fixed by the test
rather than read off the body's wording. No network.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.generate.decisions import DECISION_KEYWORDS
from creek.models import Authorship, Fragment, FragmentSource, SourcePlatform
from tests.canned_model import CannedProvider, install_canned_provider
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()

_FRAGMENT_ID = "frag-praxis-e2e01"

_TITLE = "Winter boiler notes"
"""A title that matches no ``DECISION_KEYWORDS`` — pinned by a test below.

``DecisionDetector._detect_keywords`` matches against the *title only*. A
title carrying "considering" or "should i" would produce a Decision note
through the keyword strategy alone, false-greening this suite even with the
#877 bug fully present.
"""

_DELIBERATION_BODY = (
    "Exploring the survival math again: safety first, "
    "then a strategy for the winter.\n"
    "- [ ] book the boiler service before October"
)
"""A deliberation the canned model answers with all three conditions."""

_DELIBERATION_VERDICT: Final[str] = (
    "frequency:\n  primary: F1\n  secondary: [F5]\n"
    "wavelength:\n  phase: rising\n  mode: express\n  orientation: do\n"
    "  dosage: medicine\n  color: beige\n  descriptor: Survival\n"
    "confidence_scores:\n  mode: 0.9\n  orientation: 0.9\n  dosage: 0.9\n"
    "voice:\n  voice_register: analytical\n  confidence: exploring\n"
    "praxis:\n  potential: explicit\n  type: insight\n"
)
"""The model's verdict: ``{F1, F5}``, ``exploring`` and ``explicit``.

Exactly the three conditions ``DecisionDetector._detect_pattern`` reads.
"""


def _install_deliberation_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the model answer :data:`_DELIBERATION_VERDICT` for every fragment."""
    install_canned_provider(monkeypatch, CannedProvider(base=_DELIBERATION_VERDICT))


def _seed(vault: Path) -> Path:
    """Write the single deliberation fragment into *vault*.

    Written with **no** ``classification_method`` stamp, so the OPS-001 /
    issue-#321 resume short-circuit does not preserve it — otherwise the
    run would skip the fragment entirely and the model would never see
    it.

    Args:
        vault: Vault root.

    Returns:
        Path to the seeded fragment file.
    """
    return write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=_FRAGMENT_ID,
            title=_TITLE,
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_DELIBERATION_BODY,
    )


def _active_decision_notes(vault: Path) -> list[Path]:
    """Return every markdown note under ``08-Decisions/Active/``.

    Sorted so the list is stable; ``Path.glob`` yields in filesystem
    order, which is hash-ordered on APFS.

    Args:
        vault: Vault root.

    Returns:
        Sorted list of decision-note paths (empty when the folder is
        absent).
    """
    active = vault / "08-Decisions" / "Active"
    if not active.exists():
        return []
    return sorted(active.glob("*.md"))


def test_fixture_title_matches_no_decision_keyword() -> None:
    """The fixture title must not trip the keyword detection strategy.

    Guards the whole suite: if a future edit renames the fixture to
    something containing "considering" or "the question is", every
    assertion below would still pass while testing nothing about #877.
    """
    lowered = _TITLE.lower()
    assert not [keyword for keyword in DECISION_KEYWORDS if keyword in lowered]


@pytest.mark.integration
def test_classify_then_report_produces_a_pattern_detected_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek classify`` → ``creek report`` yields one pattern Decision note.

    The full #877 payload, through the shipped CLI:

    1. Before the run the fragment reads ``praxis_potential: none`` and no
       Decision note exists — the pre-#877 steady state of a whole vault.
    2. ``creek classify --method llm`` writes the model's ``explicit`` to
       disk (plus the F1/F5 frequencies and ``exploring`` confidence the
       pattern strategy also needs).
    3. ``creek report --type decisions`` now produces exactly one note,
       and its ``detection_method`` is ``"pattern"`` — not ``"keyword"``,
       which is the only strategy that could ever fire before the fix.
    """
    _install_deliberation_model(monkeypatch)
    vault = tmp_path / "vault"
    path = _seed(vault)

    # 1. Pre-state: the bug's signature, and no decisions reachable.
    before = frontmatter.load(str(path)).metadata
    assert before["praxis_potential"] == "none"
    assert _active_decision_notes(vault) == []

    empty = runner.invoke(app, ["report", "--type", "decisions", "--vault", str(vault)])
    assert empty.exit_code == 0, empty.output
    assert _active_decision_notes(vault) == [], (
        "a Decision note appeared before classification — the fixture is "
        "firing through some path other than praxis_potential"
    )

    # 2. Classification stamps every axis the pattern strategy reads.
    classified = runner.invoke(
        app,
        ["classify", "--method", "llm", "--vault", str(vault)],
    )
    assert classified.exit_code == 0, classified.output

    after = frontmatter.load(str(path)).metadata
    assert after["praxis_potential"] == "explicit"
    assert after["frequency"]["primary"] == "F1"
    assert "F5" in after["frequency"]["secondary"]
    assert after["voice"]["confidence"] == "exploring"

    # 3. …and 08-Decisions is finally reachable.
    reported = runner.invoke(
        app,
        ["report", "--type", "decisions", "--vault", str(vault)],
    )
    assert reported.exit_code == 0, reported.output

    notes = _active_decision_notes(vault)
    assert len(notes) == 1, f"expected exactly one decision note, got {notes}"
    note = frontmatter.load(str(notes[0])).metadata
    assert note["detection_method"] == "pattern"
    assert note["title"] == _TITLE


@pytest.mark.integration
def test_report_decisions_is_idempotent_after_the_praxis_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second ``creek report`` run adds no duplicate note.

    ``creek fill`` runs the decisions report on every invocation. Now that
    the pattern strategy can actually fire, a non-idempotent writer would
    grow one duplicate note per fill — so the existing
    already-captured-fragment guard is re-pinned against the newly-live
    code path.
    """
    _install_deliberation_model(monkeypatch)
    vault = tmp_path / "vault"
    _seed(vault)
    classified = runner.invoke(
        app, ["classify", "--method", "llm", "--vault", str(vault)]
    )
    assert classified.exit_code == 0, classified.output

    for _ in range(2):
        result = runner.invoke(
            app,
            ["report", "--type", "decisions", "--vault", str(vault)],
        )
        assert result.exit_code == 0, result.output

    assert len(_active_decision_notes(vault)) == 1


# --------------------------------------------------------------------------- #
# 04-Praxis (#2122)
# --------------------------------------------------------------------------- #

_SIT_FRAGMENT_ID = "frag-praxis-sit01"

_SIT_BODY = (
    "From now on, I'm committing to a 10-minute morning sit.\n"
    "I will keep the cushion by the window."
)
"""Practice language; the page exists, under ``04-Praxis/Daily/``, because
the canned model calls the fragment an ``explicit`` ``habit`` (#2186).
"""


def _seed_sit(vault: Path) -> None:
    """Write the morning-sit fragment into a scaffolded *vault*."""
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=_SIT_FRAGMENT_ID,
            title="Cushion notes",
            source=FragmentSource(
                platform=SourcePlatform.MARKDOWN,
                author=Authorship.SELF,
            ),
        ),
        body=_SIT_BODY,
    )


def _praxis_pages(vault: Path) -> list[Path]:
    """Return every markdown page under ``04-Praxis``, sorted."""
    root = vault / "04-Praxis"
    return sorted(root.rglob("*.md")) if root.is_dir() else []


@pytest.mark.integration
def test_classify_writes_a_daily_praxis_page_derived_from_the_fragment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek classify`` turns an explicit fragment into a ``Daily`` page, once.

    Before #2122 the fragment gained ``praxis_potential: explicit`` and
    ``04-Praxis/`` stayed empty forever: ``write_praxis`` had no caller.
    """
    install_canned_provider(
        monkeypatch,
        CannedProvider(
            default_section="praxis:\n  potential: explicit\n  type: habit\n"
        ),
    )
    vault = tmp_path / "vault"
    _seed_sit(vault)
    assert _praxis_pages(vault) == []

    for _ in range(2):
        result = runner.invoke(
            app, ["classify", "--method", "llm", "--force", "--vault", str(vault)]
        )
        assert result.exit_code == 0, result.output

    pages = _praxis_pages(vault)
    assert len(pages) == 1, f"expected exactly one praxis page, got {pages}"
    assert pages[0].parent == vault / "04-Praxis" / "Daily"
    meta = frontmatter.load(str(pages[0])).metadata
    assert meta["derived_from"] == [_SIT_FRAGMENT_ID]
    assert meta["praxis_type"] == "habit"
    assert meta["status"] == "proposed"
    assert meta["title"] == "From now on, I'm committing to a 10-minute morning sit."
