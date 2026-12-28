"""A page Creek writes about a note says what the note said, and links it (#2548)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter

from creek.classify.praxis_writer import write_praxis_pages
from creek.generate.decisions import (
    DecisionCandidate,
    DecisionDetector,
    _recorded_decision_source,
)
from creek.generate.wavelength import ModeProfileGenerator
from creek.lint.checks import orphan_compiled
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    Mode,
    Praxis,
    PraxisPotential,
    PraxisType,
    PrivacyTier,
    SourcePlatform,
    WavelengthClassification,
)
from creek.purge.engine import PurgeEngine
from creek.vault.writer import _render_praxis_body
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path


def _seed(
    vault: Path,
    *,
    title: str = "Tomato seed",
    body: str = "# Tomato seed\n\nI save seed from the best plant.",
    tier: PrivacyTier = PrivacyTier.PERSONAL,
) -> Path:
    """Write one sorted note into a vault that is set up."""
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    fragment = Fragment(
        id="frag-seed0001",
        title=title,
        source=FragmentSource(platform=SourcePlatform.MARKDOWN, author=Authorship.SELF),
        praxis_potential=PraxisPotential.EXPLICIT,
        praxis_type=PraxisType.INSIGHT,
        privacy_tier=tier,
        wavelength=WavelengthClassification(mode=Mode.INHABIT),
    )
    return write_fragment_file(vault=vault, fragment=fragment, body=body)


def test_a_practice_says_what_it_is_and_links_its_note(tmp_path: Path) -> None:
    """It said only "Praxis `Tomato seed` is a insight (proposed)"."""
    source = _seed(tmp_path)

    write_praxis_pages(tmp_path)

    (page,) = (tmp_path / "04-Praxis").rglob("*.md")
    assert frontmatter.load(str(page)).content == (
        f"I save seed from the best plant.\n\nFrom [[{source.stem}|Tomato seed]]."
    )


def test_a_practice_without_words_still_links_its_note(tmp_path: Path) -> None:
    """A scan that held no text has nothing to quote."""
    source = _seed(tmp_path, body="![[scan.png]]")

    write_praxis_pages(tmp_path)

    (page,) = (tmp_path / "04-Praxis").rglob("*.md")
    assert frontmatter.load(str(page)).content == f"From [[{source.stem}|Tomato seed]]."


def test_an_intimate_practice_is_only_linked(tmp_path: Path) -> None:
    """Its words stay in its own file."""
    _seed(tmp_path, tier=PrivacyTier.INTIMATE)

    write_praxis_pages(tmp_path)

    (page,) = (tmp_path / "04-Praxis").rglob("*.md")
    assert frontmatter.load(str(page)).content.startswith("From [[")


def test_a_found_practice_is_no_orphan(tmp_path: Path) -> None:
    """Nothing links back to one, so every one of them was reported."""
    _seed(tmp_path)
    write_praxis_pages(tmp_path)

    assert orphan_compiled.run(tmp_path).findings == []


def test_a_practice_without_a_body_is_named_in_english(tmp_path: Path) -> None:
    """The line for a page written without its source."""
    insight = Praxis(id="praxis-1", title="Rest", praxis_type=PraxisType.INSIGHT)
    habit = Praxis(id="praxis-2", title="Sit", praxis_type=PraxisType.HABIT)

    assert _render_praxis_body(insight) == "Praxis `Rest` is an insight (proposed).\n"
    assert _render_praxis_body(habit) == "Praxis `Sit` is a habit (proposed).\n"


def _decide(vault: Path) -> Path:
    """Write the decision note for the seeded note."""
    return DecisionDetector().create_decision_note(
        DecisionCandidate(
            fragment_id="frag-seed0001",
            fragment_title="Tomato seed",
            detection_method="model",
            judged_by="fake",
            reason="Which plant to save.",
            wavelength_phase_at_detection="rising",
            frequency_context=[],
        ),
        vault,
    )


def test_a_decision_links_its_note_and_keeps_its_id(tmp_path: Path) -> None:
    """The id is what says whose note it is, so it stays the first bullet."""
    source = _seed(tmp_path)

    note = _decide(tmp_path)

    assert f"- [[{source.stem}|Tomato seed]]\n" in note.read_text(encoding="utf-8")
    assert _recorded_decision_source(note) == "frag-seed0001"


def test_an_intimate_note_is_named_by_its_id_alone(tmp_path: Path) -> None:
    """A decision note can be read where the note it came from can't."""
    _seed(tmp_path, tier=PrivacyTier.INTIMATE)

    text = _decide(tmp_path).read_text(encoding="utf-8")

    assert "[[" not in text


def test_a_mode_profile_links_its_notes(tmp_path: Path) -> None:
    """Each sample opens the note it names."""
    source = _seed(tmp_path)

    (profile,) = ModeProfileGenerator().generate_mode_profiles(tmp_path)

    assert f"- [[{source.stem}|Tomato seed]]" in profile.read_text(encoding="utf-8")


def test_an_erased_note_leaves_no_title_in_a_mode_profile(tmp_path: Path) -> None:
    """Its id went and its title stayed, because the title was no link."""
    _seed(tmp_path)
    (profile,) = ModeProfileGenerator().generate_mode_profiles(tmp_path)

    PurgeEngine(tmp_path).purge_fragment("frag-seed0001")

    assert "Tomato seed" not in profile.read_text(encoding="utf-8")
