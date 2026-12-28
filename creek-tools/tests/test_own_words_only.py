"""What Creek finds about the owner comes from the owner's words (#2554).

An assistant's answer became a decision of the owner's, and half of a ChatGPT
export is ChatGPT's.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from creek.classify.praxis_writer import write_praxis_pages
from creek.classify.privacy_filter import PrivacyTierOverride
from creek.config import EmbeddingsConfig
from creek.generate.compost import CompostTracker
from creek.generate.decisions import _admitted_decision_fragments
from creek.generate.liminal_judge import LiminalJudgmentRefusedError
from creek.generate.paradox import generate_paradoxes
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    PraxisPotential,
    PraxisType,
    PrivacyTier,
    SourcePlatform,
)
from creek.own_words import is_owners_own
from tests.helpers import write_fragment_file
from tests.synchronicity_support import seed_vector_cache

if TYPE_CHECKING:
    from pathlib import Path


def _note(
    note_id: str,
    author: Authorship = Authorship.SELF,
    *,
    slug: str | None = None,
    kept_as: str = "self",
) -> Fragment:
    """A practice somebody wrote."""
    return Fragment(
        id=note_id,
        title="Ten minutes",
        source=FragmentSource(
            platform=SourcePlatform.CHATGPT, author=author, author_slug=slug
        ),
        privacy_tier=PrivacyTier.PERSONAL,
        praxis_potential=PraxisPotential.EXPLICIT,
        praxis_type=PraxisType.HABIT,
    ).model_copy(update={"representativeness": kept_as})


_MINE = _note("frag-00000001")
_NOT_MINE = [
    _note("frag-00000002", Authorship.AI),
    _note("frag-00000003", Authorship.OTHER),
    _note("frag-00000004", slug="montaigne"),
    _note("frag-00000005", kept_as="reference"),
]


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """One note of the owner's among four that aren't."""
    (tmp_path / "00-Creek-Meta").mkdir()
    for note in (_MINE, *_NOT_MINE):
        write_fragment_file(vault=tmp_path, fragment=note, body="I sit every morning.")
    seed_vector_cache(tmp_path, {n.id: [1.0, 0.0] for n in (_MINE, *_NOT_MINE)})
    return tmp_path


def test_whose_words_a_note_holds() -> None:
    """Written by the owner, filed under no other author, and no reference."""
    assert is_owners_own(_MINE)
    assert not any(map(is_owners_own, _NOT_MINE))


def test_a_decision_is_the_owners(vault: Path) -> None:
    """The model is asked about their notes alone."""
    passages, withheld = _admitted_decision_fragments(vault, PrivacyTierOverride.ALL)

    assert [passage.fragment.id for passage in passages] == [_MINE.id]
    assert withheld == 0


def test_a_paradox_needs_two_notes_of_the_owners(vault: Path) -> None:
    """With a pair to judge and no model to ask, the pass refuses."""
    assert generate_paradoxes(vault, EmbeddingsConfig(), judge=None) == []

    second = _note("frag-00000006")
    write_fragment_file(vault=vault, fragment=second, body="I never sit.")
    notes = (_MINE, *_NOT_MINE, second)
    seed_vector_cache(vault, {note.id: [1.0, 0.0] for note in notes})
    with pytest.raises(LiminalJudgmentRefusedError):
        generate_paradoxes(vault, EmbeddingsConfig(), judge=None)


def test_a_practice_is_the_owners(vault: Path) -> None:
    """Advice in an answer is no habit of theirs."""
    assert write_praxis_pages(vault).written == 1


def test_a_plan_given_up_is_the_owners() -> None:
    """Compost asks the model about their notes alone, and scores no other."""
    tracker = CompostTracker(
        now=datetime(2026, 12, 1, tzinfo=UTC), similarity_fn=lambda _text: 1.0
    )

    offered = tracker.unjudged_fragments([_MINE, *_NOT_MINE])
    found = tracker.detect_compost_candidates(threads=[], fragments=[_MINE, *_NOT_MINE])

    assert len(offered) == 1
    assert len(found) == 1


def test_a_silent_project_is_the_owners() -> None:
    """A topic that only somebody else's notes carry is no project of theirs."""
    tracker = CompostTracker(now=datetime(2027, 12, 1, tzinfo=UTC))
    theirs = [
        note.model_copy(update={"tags": ["beekeeping"], "id": f"frag-1000000{n}"})
        for n, note in enumerate(_NOT_MINE * 3)
    ]
    mine = [
        _MINE.model_copy(update={"tags": ["beekeeping"], "id": f"frag-2000000{n}"})
        for n in range(len(theirs))
    ]

    assert tracker.detect_compost_candidates(threads=[], fragments=theirs) == []
    assert len(tracker.detect_compost_candidates(threads=[], fragments=mine)) == 1
