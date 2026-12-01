"""Tests for what survives of Decision context (#2160).

The cross-vault context gatherer — Jaccard-related threads and decisions,
praxis lookup, the Phase x Frequency practice map, the wavelength advisory and
the ``## Context`` section — had no production caller and stood in for a
judgment by token overlap, so #2160 (epic #2155) deleted it and its tests.
Two pieces stay and are tested here: the Section 12.4 directive-wording guard,
now :func:`~creek.generate.decisions.soften_directives`, applied to every
reason a model gives, and :func:`~creek.generate.decisions.decision_from_note`.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.generate.decisions import decision_from_note, soften_directives
from creek.models import Frequency, Phase
from creek.time import today_la

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture()
def vault_path(tmp_path: Path) -> Path:
    """Create a vault scaffolding with the decision folders."""
    for d in ("08-Decisions/Active", "08-Decisions/Archive"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _write_post(path: Path, **fields: object) -> None:
    """Write a frontmatter post with the given metadata to ``path``."""
    body = str(fields.pop("content", ""))
    post = frontmatter.Post(content=body, **fields)
    path.write_text(frontmatter.dumps(post), encoding="utf-8")


class TestApplyGuardrails:
    """Tests for soften_directives, the Section 12.4 guard (#2160)."""

    def test_strips_you_should(self) -> None:
        """'you should' becomes descriptive framing."""
        out = soften_directives("You should take the job.")
        assert "you should" not in out.lower()
        assert "one option" in out.lower()

    def test_strips_best_option(self) -> None:
        """'the best option' is neutralised."""
        out = soften_directives("The best option is X.")
        assert "best option" not in out.lower()

    def test_strips_urgency(self) -> None:
        """'act now' urgency framing is removed."""
        out = soften_directives("Act now before it's too late.")
        assert "act now" not in out.lower()
        assert "too late" not in out.lower()

    def test_strips_permanence(self) -> None:
        """'this is permanent' is neutralised."""
        out = soften_directives("This is permanent, choose wisely.")
        assert "permanent" not in out.lower()

    def test_preserves_neutral_text(
        self,
    ) -> None:
        """Neutral descriptive text passes through unchanged."""
        msg = "## Context\n\n- [[thread-career]]\n"
        assert soften_directives(msg) == msg

    def test_case_insensitive_replacement(
        self,
    ) -> None:
        """Guardrail patterns match regardless of case."""
        out = soften_directives("YOU SHOULD decide.")
        assert "should" not in out.lower() or "option" in out.lower()


class TestDecisionFromNote:
    """Tests for the decision_from_note helper."""

    def test_reads_basic_fields(self, vault_path: Path) -> None:
        """Helper reads id, title, and frequency context from frontmatter."""
        note = vault_path / "08-Decisions" / "Active" / "2025-03-10-x.md"
        _write_post(
            note,
            type="decision",
            id="decision-xyz",
            title="X decision",
            status="sensing",
            opened=date(2025, 3, 10).isoformat(),
            wavelength_phase_at_opening="rising",
            frequency_context=["F1", "F5"],
        )
        decision = decision_from_note(note)
        assert decision.id == "decision-xyz"
        assert decision.title == "X decision"
        assert Frequency.F1 in decision.frequency_context
        assert decision.wavelength_phase_at_opening == "rising"

    def test_skips_unknown_frequencies(self, vault_path: Path) -> None:
        """Unknown frequency codes are dropped silently."""
        note = vault_path / "08-Decisions" / "Active" / "2025-03-10-y.md"
        _write_post(
            note,
            type="decision",
            id="decision-abc",
            title="Y decision",
            status="sensing",
            opened=date(2025, 3, 10).isoformat(),
            frequency_context=["F1", "F99"],
        )
        decision = decision_from_note(note)
        assert decision.frequency_context == [Frequency.F1]

    def test_coerces_phase_enum(self, vault_path: Path) -> None:
        """Unknown phases collapse to an empty string (model default)."""
        note = vault_path / "08-Decisions" / "Active" / "2025-03-10-z.md"
        _write_post(
            note,
            type="decision",
            id="decision-def",
            title="Z decision",
            status="sensing",
            opened=date(2025, 3, 10).isoformat(),
            wavelength_phase_at_opening="not-a-phase",
        )
        decision = decision_from_note(note)
        assert decision.wavelength_phase_at_opening == ""

    def test_accepts_valid_phase(self, vault_path: Path) -> None:
        """Valid phase strings are preserved."""
        note = vault_path / "08-Decisions" / "Active" / "2025-03-10-w.md"
        _write_post(
            note,
            type="decision",
            id="decision-www",
            title="W decision",
            status="sensing",
            opened=date(2025, 3, 10).isoformat(),
            wavelength_phase_at_opening=Phase.PEAKING.value,
        )
        decision = decision_from_note(note)
        assert decision.wavelength_phase_at_opening == "peaking"


# ---- Integration: gather -> render -> append end-to-end ----


class TestCoerceOpenedAndDecisionFromNote:
    """``opened`` is coerced to a date, or dropped so the model default wins."""

    def test_iso_string_becomes_a_date(self, vault_path: Path) -> None:
        """A well-formed ISO string round-trips into a real ``date``."""
        note = vault_path / "08-Decisions" / "Active" / "good.md"
        _write_post(
            note,
            type="decision",
            id="decision-good0001",
            title="A readable decision",
            status="sensing",
            opened="2025-06-01",
        )

        assert decision_from_note(note).opened == date(2025, 6, 1)

    def test_real_date_object_passes_through(self, vault_path: Path) -> None:
        """A YAML date scalar is already a ``date`` and is kept as-is.

        YAML parses an unquoted ``2025-06-02`` into a ``datetime.date``
        before the coercer ever sees it, so this exercises the
        short-circuit rather than the string-parsing branch.
        """
        note = vault_path / "08-Decisions" / "Active" / "yamldate.md"
        note.write_text(
            "---\n"
            "type: decision\n"
            "id: decision-yamldate1\n"
            "title: A YAML-dated decision\n"
            "status: sensing\n"
            "opened: 2025-06-02\n"
            "---\n"
            "body\n",
            encoding="utf-8",
        )

        assert decision_from_note(note).opened == date(2025, 6, 2)

    @pytest.mark.parametrize("raw", ["not-a-date", "2025-13-45", "", "  "])
    def test_unparseable_opened_falls_back_to_the_model_default(
        self,
        vault_path: Path,
        raw: str,
    ) -> None:
        """An unparseable ``opened`` is dropped, never passed through as a string.

        The assertion is on the *type*, not just on inequality: the
        failure this pins is ``_coerce_opened`` returning the raw string,
        which would sail into ``Decision.opened`` and make every
        downstream date comparison a ``TypeError``.
        """
        note = vault_path / "08-Decisions" / "Active" / "bad.md"
        _write_post(
            note,
            type="decision",
            id="decision-bad00001",
            title="An unparseable decision",
            status="sensing",
            opened=raw,
        )

        opened = decision_from_note(note).opened

        assert isinstance(opened, date)
        # The model default is ``Decision.opened``'s ``default_factory=today_la``
        # (creek/models.py:1019) -- the LA date, NOT the system-local one. Asserting
        # against ``date.today()`` here passes in LA and fails on a UTC runner for the
        # seven hours after UTC midnight -- which is how this first went red in CI.
        assert opened == today_la()

    def test_non_scalar_opened_falls_back_to_the_model_default(
        self,
        vault_path: Path,
    ) -> None:
        """An ``opened`` that is neither a date nor a string is dropped.

        This is the coercer's final fallthrough — a list here reaches
        neither the ``isinstance(raw, date)`` branch nor the string
        branch.
        """
        note = vault_path / "08-Decisions" / "Active" / "listopened.md"
        _write_post(
            note,
            type="decision",
            id="decision-listopen1",
            title="A list-opened decision",
            status="sensing",
            opened=["2025-06-01"],
        )

        assert isinstance(decision_from_note(note).opened, date)
