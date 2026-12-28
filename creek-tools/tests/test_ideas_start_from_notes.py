"""An idea comes from the owner's notes first (#2552).

``creek mine`` listed ten versions of one unwritten corner above the ideas its
own notes held, and ``creek draft`` takes the first one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from creek.generate.mining import (
    IdeaMiner,
    IdeaSeed,
    MiningStrategy,
    _enumerate_ontology_tuples,
    _spread_out,
)
from creek.models import Phase, PraxisPotential
from tests.test_mining import _build_fragment, _write_fragment, fake_similarity

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault with one practice, written this week while rising."""
    note = _build_fragment(
        frag_id="frag-0a1b2c3d",
        title="Ten minutes on the cushion",
        phase=Phase.RISING,
        praxis=PraxisPotential.EXPLICIT,
    )
    now = datetime.now(tz=UTC)
    recent = note.model_copy(update={"created": now, "ingested": now})
    _write_fragment(tmp_path, recent, "Every morning I sit.")
    return tmp_path


def _ideas(vault: Path) -> list[IdeaSeed]:
    """The ideas, with no phase named."""
    return IdeaMiner(similarity=fake_similarity()).mine_all(
        vault, current_phase=Phase.UNCLASSIFIED
    )


def test_the_phase_comes_from_recent_notes(vault: Path) -> None:
    """Without ``--phase`` the owner's practices were never looked at."""
    assert _ideas(vault)[0].title == "Ten minutes on the cushion"


def test_an_old_phase_is_not_the_current_one(tmp_path: Path) -> None:
    """A note from two months ago doesn't say where its writer is now."""
    note = _build_fragment(
        frag_id="frag-0a1b2c3d",
        title="Ten minutes on the cushion",
        praxis=PraxisPotential.EXPLICIT,
    )
    past = datetime.now(tz=UTC) - timedelta(days=60)
    old = note.model_copy(update={"created": past, "ingested": past})
    _write_fragment(tmp_path, old, "Every morning I sit.")

    assert {idea.strategy for idea in _ideas(tmp_path)} == {
        MiningStrategy.UNEXPLORED_ONTOLOGY
    }


def test_unwritten_corners_come_last_and_differ(vault: Path) -> None:
    """Ten in a row differed in register and dosage only."""
    ideas = _ideas(vault)
    corners = [
        idea for idea in ideas if idea.strategy is MiningStrategy.UNEXPLORED_ONTOLOGY
    ]

    assert ideas[-len(corners) :] == corners
    assert len({idea.frequency_affinity for idea in corners}) > len(corners) // 2


@pytest.mark.parametrize("total", [0, 1, 2, 3, 10, None])
def test_spreading_out_loses_no_corner(total: int | None) -> None:
    """Every position comes back exactly once, whatever their number."""
    positions = _enumerate_ontology_tuples()[:total]

    spread = _spread_out(positions)

    assert len(spread) == len(positions)
    assert set(spread) == set(positions)
