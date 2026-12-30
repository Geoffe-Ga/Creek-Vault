"""Cutting a note where its writer's phase changes (#2587, #2588)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import patch

import frontmatter
import httpx
import pytest

from creek.classify.classify_engine import run_classify
from creek.classify.llm import LLMClassificationResult, LLMClassifier
from creek.classify.llm.providers import RequestKeyRejectedError
from creek.classify.structured import ShapedPrompt
from creek.classify.turns import (
    MAX_PASSAGE_CHARS,
    agreed,
    build_turns_prompt,
    parse_turns,
    parts,
    passages,
    questions,
    stretches,
    turn_finder,
)
from creek.config import CreekConfig, LLMConfig
from creek.hierarchy import select_by_policy
from creek.ingest.base import IngestedFragment
from creek.models import (
    Dosage,
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    Phase,
    SourcePlatform,
    WavelengthClassification,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

LOW = (
    "I have nothing left this month. I lie on the workshop floor in the "
    "afternoon and I cannot see a way that any of it starts again."
)
UP = (
    "I am sleeping again and this morning I swept the floor. A little strength "
    "comes back each week, and yesterday I sharpened two chisels for fun."
)
HOW_TO = (
    "Set the hive on level ground out of the wind. Order the bees in winter, "
    "and look for eggs every ten days between April and the end of July."
)
OPEN = Phase.UNCLASSIFIED


def _answer(*seen: tuple[str, str]) -> str:
    """Return the model's answer, one ``(shown, phase)`` for each passage."""
    return json.dumps(
        {
            "passages": [
                {"number": number, "shown": shown, "phase": phase}
                for number, (shown, phase) in enumerate(seen, start=1)
            ]
        }
    )


class TestPassages:
    """A note is read in pieces that say enough about their writer."""

    def test_together_they_are_the_whole_text(self) -> None:
        """Nothing is lost or rewritten, blank lines included."""
        body = f"# March\n\n{LOW}\n\n\n{UP}\n\n- one\n\n- two\n"
        assert "".join(passages(body)) == body

    def test_a_short_paragraph_is_read_with_the_next(self) -> None:
        """A heading goes with what it stands over, a last word with the end."""
        read = passages(f"# March\n\n{LOW}\n\n{UP}\n\nGood night.")
        assert [text.split()[0] for text in read] == ["#", "I"]
        assert read[1].endswith("Good night.")

    def test_a_short_note_is_one_passage(self) -> None:
        """Too little text to change phase in."""
        assert passages("Tired.\n\nVery.") == ["Tired.\n\nVery."]
        assert passages("  \n\n ") == []

    def test_a_long_note_is_asked_about_in_several_questions(self) -> None:
        """Each question fits the prompt, and no passage is left out."""
        read = [LOW * 20 for _ in range(6)]
        groups = questions(read)
        assert len(groups) > 1
        assert [text for group in groups for text in group] == read
        assert all(sum(map(len, group)) <= MAX_PASSAGE_CHARS for group in groups)


class TestParts:
    """Where the phase changes, the text is cut."""

    def test_one_phase_is_one_part(self) -> None:
        """An open passage belongs to the stretch around it."""
        assert parts([LOW, HOW_TO, LOW], [Phase.RISING, OPEN, Phase.RISING]) == [
            (Phase.RISING, LOW + HOW_TO + LOW)
        ]

    def test_it_cuts_where_the_phase_changes(self) -> None:
        """An open passage goes with the one before it."""
        phases = [OPEN, Phase.BOTTOMING_OUT, OPEN, Phase.RESTORATION]
        assert parts(["a ", "b ", "c ", "d "], phases) == [
            (Phase.BOTTOMING_OUT, "a b c"),
            (Phase.RESTORATION, "d"),
        ]

    def test_no_phase_at_all_is_one_part(self) -> None:
        """A how-to stays whole."""
        assert parts(["a ", "b "], [OPEN, OPEN]) == [(OPEN, "a b")]


class TestAgreed:
    """The two looks at a part have to name the same phase."""

    def test_two_phases_of_going_down_will_do(self) -> None:
        """Energy ebbs in both, and the part keeps the phase it was sorted in."""
        assert agreed(
            [Phase.DIMINISHING, Phase.RESTORATION],
            [Phase.WITHDRAWAL, Phase.RESTORATION],
        ) == [Phase.WITHDRAWAL, Phase.RESTORATION]

    def test_one_long_ebb_is_one_part(self) -> None:
        """The answers ``qwen3:8b`` gave for an essay that ebbs throughout (#2598)."""
        looks = agreed(
            [Phase.DIMINISHING, Phase.WITHDRAWAL, Phase.DIMINISHING, Phase.RISING],
            [Phase.WITHDRAWAL, Phase.DIMINISHING, Phase.WITHDRAWAL, Phase.RISING],
        )
        assert looks == [Phase.WITHDRAWAL] * 3 + [Phase.RISING]

    def test_an_ebb_is_cut_where_both_looks_name_both_phases(self) -> None:
        """A burnout that ends on the floor has two parts."""
        phases = [Phase.WITHDRAWAL, Phase.BOTTOMING_OUT]
        assert agreed(phases, phases) == phases

    def test_an_essay_about_getting_better_is_one_part(self) -> None:
        """The answers ``qwen3:8b`` gave for one that never changes (#2596)."""
        looks = agreed(
            [Phase.RESTORATION, Phase.WITHDRAWAL, Phase.RESTORATION],
            [Phase.PEAKING, Phase.RISING, Phase.RESTORATION],
        )
        assert looks == [OPEN, OPEN, Phase.RESTORATION]
        assert len(stretches(looks)) == 1

    def test_down_in_one_and_up_in_the_other_is_no_phase(self) -> None:
        """The model can't tell, so its word doesn't cut the note."""
        assert agreed(
            [Phase.RESTORATION, Phase.WITHDRAWAL, Phase.RESTORATION],
            [Phase.RESTORATION, Phase.PEAKING, Phase.RESTORATION],
        ) == [Phase.RESTORATION, OPEN, Phase.RESTORATION]

    def test_one_sure_neighbour_in_the_same_phase_is_enough(self) -> None:
        """Both parts belong to one stretch."""
        assert agreed(
            [Phase.BOTTOMING_OUT, Phase.RISING, Phase.RISING],
            [Phase.RISING, Phase.RISING, OPEN],
        ) == [Phase.RISING, Phase.RISING, OPEN]


class TestQuestion:
    """What the model is asked, and what is made of its answer."""

    def test_it_asks_for_one_answer_for_each_passage(self) -> None:
        """The shape holds a local model to every passage."""
        prompt = build_turns_prompt([LOW, UP])
        assert isinstance(prompt, ShapedPrompt)
        listed = prompt.schema["properties"]["passages"]  # type: ignore[index]
        assert (listed["minItems"], listed["maxItems"]) == (2, 2)
        assert "PASSAGE 2:\nI am sleeping" in prompt

    def test_the_words_have_to_be_in_that_passage(self) -> None:
        """Words from elsewhere, or none at all, leave a passage open."""
        answer = _answer(
            ("I have nothing left", "bottoming_out"),
            ("I have nothing left", "bottoming_out"),
            ("none", "peaking"),
        )
        assert parse_turns(answer, [LOW, UP, HOW_TO]) == [
            Phase.BOTTOMING_OUT,
            OPEN,
            OPEN,
        ]

    @pytest.mark.parametrize(
        "answer",
        [
            "no idea",
            "[]",
            '{"passages": 3}',
            '{"passages": ["x", {"number": 9}, {"number": "1"}]}',
            _answer(("I have nothing left", "none")),
        ],
    )
    def test_an_unreadable_answer_finds_no_turn(self, answer: str) -> None:
        """Nothing is guessed."""
        assert parse_turns(answer, [LOW, UP]) == [OPEN, OPEN]

    @pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), ValueError("bad")])
    def test_a_failed_call_leaves_the_note_whole(self, failure: Exception) -> None:
        """The note keeps the label it already has."""
        assert _find(failure) == []

    def test_a_refused_key_ends_the_run(self) -> None:
        """As it does everywhere else: every further call would be refused."""
        with pytest.raises(RequestKeyRejectedError):
            _find(RequestKeyRejectedError("refused"))


def _find(failure: Exception) -> list[IngestedFragment]:
    """Look for turns with a model whose call ends in *failure*."""
    llm = LLMClassifier(LLMConfig(), available=True)
    note = IngestedFragment(
        fragment=Fragment(
            id="frag-two",
            title="Two states",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        ),
        body=f"{LOW}\n\n{UP}",
    )
    with patch.object(LLMClassifier, "invoke_prompt", side_effect=failure):
        return turn_finder(llm)(note)


# ---- The whole pass --------------------------------------------------------


def _sorts_as(phases: dict[str, Phase]) -> Callable[..., LLMClassificationResult]:
    """Return a stand-in model that reads a text's phase from its first words."""

    def _sort(fragment: Fragment, content: str = "") -> LLMClassificationResult:
        found = {phase for text, phase in phases.items() if text in content}
        wave = WavelengthClassification(
            phase=found.pop() if len(found) == 1 else Phase.PEAKING if found else OPEN,
            dosage=Dosage.MEDICINE if found else Dosage.UNCLASSIFIED,
        )
        update = {
            "frequency": FrequencyClassification(primary=Frequency.F5),
            "wavelength": wave,
        }
        return LLMClassificationResult(
            fragment=fragment.model_copy(update=update), reasoning=""
        )

    return _sort


class _Vault:
    """A vault holding one note, sorted by a stand-in model."""

    def __init__(self, root: Path, body: str, platform: SourcePlatform) -> None:
        """Write *body* as a note from *platform*."""
        self.root = root
        self.asked: list[str] = []
        self.id = "frag-turn00000001"
        note = Fragment(
            id=self.id, title="The year", source=FragmentSource(platform=platform)
        )
        folder = root / "01-Fragments" / "Notes"
        folder.mkdir(parents=True)
        post = frontmatter.Post(body, **note.model_dump(mode="json"))
        (folder / "year.md").write_text(frontmatter.dumps(post), encoding="utf-8")

    def sort(self, phases: dict[str, Phase], turns: str, *, force: bool = False) -> int:
        """Classify with splitting on, and return how many calls it took."""
        self.asked.clear()
        sort = _sorts_as(phases)

        def _one(fragment: Fragment, content: str = "") -> LLMClassificationResult:
            self.asked.append(content)
            return sort(fragment, content)

        def _turns(prompt: str) -> str:
            self.asked.append(prompt)
            return turns

        config = CreekConfig()
        config.classification.reatomize = True
        with (
            patch.object(LLMClassifier, "available", new=True),
            patch.object(LLMClassifier, "classify_with_reasoning", side_effect=_one),
            patch.object(LLMClassifier, "invoke_prompt", side_effect=_turns),
        ):
            summary = run_classify(
                vault_path=self.root, config=config, method="llm", force=force
            )
        assert not summary.errors
        return len(self.asked)

    def notes(self) -> dict[str, frontmatter.Post]:
        """Return every note by its title."""
        pages = (self.root / "01-Fragments").rglob("*.md")
        posts = [frontmatter.loads(page.read_text(encoding="utf-8")) for page in pages]
        return {str(post["title"]): post for post in posts}


MIXED = {LOW[:30]: Phase.BOTTOMING_OUT, UP[:30]: Phase.RESTORATION}
TURNS = _answer(
    ("I have nothing left", "bottoming_out"), ("A little strength", "restoration")
)


def test_a_mixed_note_is_cut_where_it_turns(tmp_path: Path) -> None:
    """Each part holds its own words and its own phase, and the note has none."""
    vault = _Vault(tmp_path, f"{LOW}\n\n{UP}", SourcePlatform.MARKDOWN)
    assert vault.sort(MIXED, TURNS) == 4  # the note, where it turns, two parts
    notes = vault.notes()
    assert sorted(notes) == ["The year", "The year (1 of 2)", "The year (2 of 2)"]
    whole, first, second = (notes[title] for title in sorted(notes))
    assert (first.content, second.content) == (LOW, UP)
    assert [post["wavelength"]["phase"] for post in (whole, first, second)] == [
        "unclassified",
        "bottoming_out",
        "restoration",
    ]
    assert whole["wavelength"]["dosage"] == "unclassified"
    assert whole["frequency"]["primary"] == "F5"
    assert whole["child_ids"] == [first["id"], second["id"]]
    assert {first["parent_id"], second["parent_id"]} == {vault.id}
    assert whole.content == f"{LOW}\n\n{UP}"


def test_a_cut_note_is_not_sorted_or_cut_again(tmp_path: Path) -> None:
    """A second run asks nothing, and a forced one keeps the parts it has."""
    vault = _Vault(tmp_path, f"{LOW}\n\n{UP}", SourcePlatform.MARKDOWN)
    vault.sort(MIXED, TURNS)
    ids = {post["id"] for post in vault.notes().values()}
    assert vault.sort(MIXED, TURNS) == 0
    assert vault.sort(MIXED, TURNS, force=True) == 3  # each note once
    notes = vault.notes()
    assert {post["id"] for post in notes.values()} == ids
    assert notes["The year"]["wavelength"]["phase"] == "unclassified"
    assert len(notes["The year"]["child_ids"]) == 2


def test_a_turn_the_parts_do_not_show_cuts_nothing(tmp_path: Path) -> None:
    """The first look can be wrong. Both parts are at the bottom, so it was."""
    vault = _Vault(tmp_path, f"{LOW}\n\n{UP}", SourcePlatform.MARKDOWN)
    one_phase = dict.fromkeys(MIXED, Phase.BOTTOMING_OUT)
    vault.sort(one_phase, TURNS)
    (only,) = vault.notes().values()
    assert only["wavelength"]["phase"] == "bottoming_out"
    assert only["child_ids"] == []


def test_neighbours_in_one_phase_become_one_part(tmp_path: Path) -> None:
    """A turn that isn't one between two parts, beside one that is."""
    body = f"{LOW}\n\n{UP}\n\n{HOW_TO}"
    vault = _Vault(tmp_path, body, SourcePlatform.MARKDOWN)
    sorts = {
        LOW[:30]: Phase.BOTTOMING_OUT,
        UP[:30]: Phase.RESTORATION,
        HOW_TO[:30]: Phase.RESTORATION,
    }
    turns = _answer(
        ("I have nothing left", "bottoming_out"),
        ("A little strength", "restoration"),
        ("Set the hive on level", "rising"),
    )
    assert vault.sort(sorts, turns) == 5  # the note, its turns and three parts
    notes = vault.notes()
    assert sorted(notes) == ["The year", "The year (1 of 2)", "The year (2 of 2)"]
    first, second = notes["The year (1 of 2)"], notes["The year (2 of 2)"]
    assert (first.content, second.content) == (LOW, f"{UP}\n\n{HOW_TO}")
    assert second["wavelength"]["phase"] == "restoration"
    assert notes["The year"]["child_ids"] == [first["id"], second["id"]]


def test_a_look_at_the_joined_text_cannot_undo_the_cut(tmp_path: Path) -> None:
    """Both looks agreed on each part, so the longer text isn't asked again (#2594)."""
    vault = _Vault(tmp_path, f"{UP}\n\n{LOW}\n\n{HOW_TO}", SourcePlatform.MARKDOWN)
    sorts = {
        f"{LOW}\n\n{HOW_TO}": Phase.RESTORATION,
        UP[:30]: Phase.RESTORATION,
        LOW[:30]: Phase.WITHDRAWAL,
        HOW_TO[:30]: Phase.WITHDRAWAL,
    }
    turns = _answer(
        ("A little strength", "restoration"),
        ("I have nothing left", "bottoming_out"),
        ("Set the hive on level", "withdrawal"),
    )
    vault.sort(sorts, turns)
    notes = vault.notes()
    assert notes["The year (2 of 2)"]["wavelength"]["phase"] == "withdrawal"


def test_a_doubtful_part_in_the_middle_cuts_nothing(tmp_path: Path) -> None:
    """Restoration on both sides, and two answers that differ in between."""
    vault = _Vault(tmp_path, f"{LOW}\n\n{UP}\n\n{HOW_TO}", SourcePlatform.MARKDOWN)
    sorts = {
        LOW[:30]: Phase.RESTORATION,
        UP[:30]: Phase.PEAKING,
        HOW_TO[:30]: Phase.RESTORATION,
    }
    turns = _answer(
        ("I have nothing left", "restoration"),
        ("A little strength", "withdrawal"),
        ("Set the hive on level", "restoration"),
    )
    vault.sort(sorts, turns)
    assert list(vault.notes()) == ["The year"]


def test_a_note_that_shows_no_phase_stays_whole(tmp_path: Path) -> None:
    """An open phase is an answer, and no reason to ask every sentence (#2587)."""
    body = "\n\n".join([HOW_TO] * 4)
    vault = _Vault(tmp_path, body, SourcePlatform.MARKDOWN)
    assert vault.sort({}, _answer(*[("none", "none")] * 4)) == 2
    assert len(vault.notes()) == 1


def test_a_chat_is_not_cut(tmp_path: Path) -> None:
    """Chat messages keep to the rule they had (ADR-0011)."""
    vault = _Vault(tmp_path, f"{LOW}\n\n{UP}", SourcePlatform.CLAUDE)
    assert vault.sort(MIXED, TURNS) == 1
    assert len(vault.notes()) == 1


def test_the_parts_stand_in_for_a_note_without_a_phase() -> None:
    """Whole-note readings see the parts of a cut note, and never both."""

    def _note(name: str, phase: Phase, **more: object) -> Fragment:
        return Fragment(
            id=f"frag-{name}",
            title=name,
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            wavelength=WavelengthClassification(phase=phase),
            **more,  # type: ignore[arg-type]
        )

    cut = _note("cut", OPEN, child_ids=["frag-a", "frag-b"])
    first = _note("a", Phase.RISING, level="section", parent_id="frag-cut")
    second = _note("b", Phase.PEAKING, level="section", parent_id="frag-cut")
    whole = _note("whole", Phase.PEAKING, child_ids=["frag-c"])
    piece = _note("c", Phase.PEAKING, level="paragraph", parent_id="frag-whole")
    every = [cut, first, second, whole, piece]
    assert select_by_policy(every, "documents") == [first, second, whole]
    assert select_by_policy([cut, whole], "documents") == [cut, whole]
    assert select_by_policy(every, "leaves") == [first, second, piece]
