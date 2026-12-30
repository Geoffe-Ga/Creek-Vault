"""What a pass leaves on disk when it cuts a note, and when it can't (#2621).

These run the whole pass. Only the provider is a stand-in, so the prompts, the
answers and the files are the real ones.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import frontmatter
import httpx
import pytest

from creek.classify.classify_engine import run_classify
from creek.classify.llm import LLMClassifier
from creek.classify.llm.completion import Completion
from creek.classify.structured import ShapedPrompt
from creek.config import CreekConfig, LLMConfig, LLMRoutingConfig
from creek.generate.wavelength import ModeProfileGenerator, generate_phase_map
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.vault.notes_above import NotesAbove
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from creek.classify.classify_engine import ClassifySummary

LOW = (
    "I have nothing left this month. I lie on the workshop floor in the "
    "afternoon and I cannot see a way that any of it starts again. #floor"
)
UP = (
    "I am sleeping again and this morning I swept the floor. A little strength "
    "comes back each week, and yesterday I sharpened two chisels for fun. #chisels"
)
NOTE = "frag-turn00000001"


class _Model:
    """A stand-in provider that knows the two texts, and can be made to fail."""

    available = True

    def __init__(self) -> None:
        """Fail at nothing."""
        self.fails: str | None = None
        self.sees_no_phase_in: str | None = None
        self.sees_no_frequency_in: str | None = None
        self.backwards = False
        self.asked: list[str] = []

    def complete(self, prompt: str, *, max_tokens: int | None = None) -> Completion:
        """Answer the way the model does, in text."""
        del max_tokens
        kind = _kind(prompt)
        self.asked.append(kind)
        if kind == self.fails:
            raise httpx.ReadTimeout("slow")
        if kind == "turns":
            seen = [("I have nothing left", "bottoming_out")]
            seen.append(("A little strength", "restoration"))
            seen = seen[::-1] if self.backwards else seen
            entries = [
                {"number": number, "shown": shown, "phase": phase}
                for number, (shown, phase) in enumerate(seen, start=1)
            ]
            return Completion(text=json.dumps({"passages": entries}))
        verdict = _verdict(kind)
        if kind == self.sees_no_phase_in:
            verdict["wavelength"] = {"shown": "none", "phase": "unclassified"}
        if kind == self.sees_no_frequency_in:
            verdict["frequency"] = {"primary": "unclassified", "secondary": []}
        return Completion(text=json.dumps(verdict))


def _kind(prompt: str) -> str:
    """Return what *prompt* is about: where a note turns, or which text."""
    if isinstance(prompt, ShapedPrompt):
        return "turns"
    low, up = "I have nothing left this" in prompt, "I am sleeping again" in prompt
    return "note" if low and up else "low" if low else "up"


def _verdict(kind: str) -> dict[str, object]:
    """Return how the model sorts the note, or one of its halves."""
    phase, shown, feelings, potential = {
        "note": ("bottoming_out", LOW[:19], ["grief", "joy"], "explicit"),
        "low": ("bottoming_out", LOW[:19], ["grief"], "none"),
        "up": ("restoration", "A little strength", ["joy"], "explicit"),
    }[kind]
    return {
        "frequency": {"primary": "F5", "secondary": []},
        "wavelength": {
            "shown": shown,
            "phase": phase,
            "mode": "inhabit",
            "orientation": "unclassified",
            "dosage": "medicine",
            "color": "unclassified",
            "descriptor": "",
        },
        "praxis": {"type": "commitment", "potential": potential},
        "texture": {"emotional": feelings},
    }


class _Vault:
    """A vault with one note in it that turns."""

    def __init__(self, root: Path) -> None:
        """Write the note."""
        self.root = root
        self.model = _Model()
        note = Fragment(
            id=NOTE,
            title="The year",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            tags=["mine"],
            privacy_tier="personal",
        )
        self.path = root / "01-Fragments" / "Notes" / "year.md"
        self.path.parent.mkdir(parents=True)
        post = frontmatter.Post(f"{LOW}\n\n{UP}", **note.model_dump(mode="json"))
        self.path.write_text(frontmatter.dumps(post), encoding="utf-8")

    def sort(self, *, force: bool = False, cut: bool = True) -> ClassifySummary:
        """Run a pass."""
        config = CreekConfig()
        config.classification.reatomize = cut
        with (
            patch(
                "creek.classify.llm.orchestrator.build_provider",
                return_value=self.model,
            ),
            patch.object(LLMClassifier, "RETRY_DELAY", 0.0),
        ):
            return run_classify(
                vault_path=self.root, config=config, method="llm", force=force
            )

    def notes(self) -> list[frontmatter.Post]:
        """Return the note and then its parts, as they are on disk."""
        found = [
            frontmatter.load(str(page))
            for page in (self.root / "01-Fragments").rglob("*.md")
        ]
        return sorted(found, key=lambda post: str(post["title"]))

    def edit(self, title: str, **header: object) -> None:
        """Change a note the way its owner does, in an editor."""
        for page in (self.root / "01-Fragments").rglob("*.md"):
            post = frontmatter.load(str(page))
            if post["title"] == title:
                post.content = str(header.pop("body", post.content))
                post.metadata.update(header)
                page.write_text(frontmatter.dumps(post), encoding="utf-8")

    def is_cut_in_two(self) -> bool:
        """Return whether the vault holds the note and the two parts it names."""
        note, *held = self.notes()
        assert [post["wavelength"]["phase"] for post in (note, *held)] == [
            "unclassified",
            "bottoming_out",
            "restoration",
        ]
        assert all(post["classification_method"] == "llm" for post in (note, *held))
        return bool(note["child_ids"] == [post["id"] for post in held])


@pytest.fixture
def vault(tmp_path: Path) -> _Vault:
    """Return a vault with one note in it that turns."""
    return _Vault(tmp_path)


def test_a_note_that_turns_is_cut(vault: _Vault) -> None:
    """The whole way, from the prompts to the files."""
    summary = vault.sort()
    assert not summary.errors
    assert vault.model.asked == ["note", "turns", "low", "up"]
    assert vault.is_cut_in_two()
    assert [post.content for post in vault.notes()[1:]] == [LOW, UP]
    assert {post["classification_provider"] for post in vault.notes()} == {"ollama"}


def test_a_part_has_only_what_is_said_in_it(vault: _Vault) -> None:
    """Its own feelings, hashtags and practice, and the owner's own tag."""
    vault.sort()
    note, low, up = vault.notes()
    assert note["tags"] == ["mine", "floor", "chisels"]
    assert (low["tags"], up["tags"]) == (["mine", "floor"], ["mine", "chisels"])
    assert (low["emotional_texture"], up["emotional_texture"]) == (["grief"], ["joy"])
    assert [post["praxis_potential"] for post in (note, low, up)] == [
        "none",
        "none",
        "explicit",
    ]
    assert len(list((vault.root / "04-Praxis").rglob("*.md"))) == 1


@pytest.mark.parametrize("call", ["turns", "low"])
def test_a_call_that_fails_is_made_again_next_time(vault: _Vault, call: str) -> None:
    """Half an answer settles nothing, and the summary counts it."""
    vault.model.fails = call
    summary = vault.sort()
    assert (summary.classified, summary.llm_call_failed) == (0, 1)
    (note,) = vault.notes()
    assert "classification_method" not in note.metadata
    vault.model.fails = None
    assert not vault.sort().errors
    assert vault.is_cut_in_two()


def test_the_first_look_is_not_the_second_one_too(vault: _Vault) -> None:
    """A part is sorted with its phase open. One that shows none is no turn."""
    vault.model.sees_no_phase_in = "up"
    vault.sort()
    (note,) = vault.notes()
    assert note["wavelength"]["phase"] == "bottoming_out"


def test_a_part_without_a_verdict_is_not_stamped_as_sorted(vault: _Vault) -> None:
    """A note with no frequency is split at its paragraphs, and one call fails."""
    vault.model.sees_no_frequency_in = "note"
    vault.model.fails = "low"
    vault.sort()
    parts = [post for post in vault.notes() if post["id"] != NOTE]
    sorted_ones = {
        post.content for post in parts if post.get("classification_method") == "llm"
    }
    assert UP in sorted_ones
    assert LOW in {post.content for post in parts} - sorted_ones


Write = Callable[..., Path]
WRITE: Write = VaultWriter.write_fragment


def _full_after(count: int, error: Exception | None = None) -> Write:
    """Return a write that finds the disk full once *count* parts are written."""
    left = [count]
    full = error or OSError(28, "No space left on device")

    def _write(
        self: VaultWriter, part: Fragment, *args: object, **more: object
    ) -> Path:
        if not left[0]:
            raise full
        left[0] -= 1
        return WRITE(self, part, *args, **more)

    return _write


@pytest.mark.parametrize("written", [0, 1])
@pytest.mark.parametrize("sorted_before", [False, True])
def test_a_part_that_cannot_be_written_leaves_the_note_as_it_was(
    vault: _Vault, written: int, *, sorted_before: bool
) -> None:
    """No phase is lost, no text is reported, and the next pass writes the rest."""
    if sorted_before:
        vault.sort(cut=False)
    (before,) = vault.notes()
    with patch.object(VaultWriter, "write_fragment", _full_after(written)):
        summary = vault.sort(force=True)
    assert summary.errors == (f"failed to write the parts of {NOTE} (OSError)",)
    after = vault.notes()[0]
    tags = {"tags": ["mine", "floor", "chisels"]}
    assert after.metadata == before.metadata | tags
    assert not vault.sort(force=sorted_before).errors
    assert vault.is_cut_in_two()


def test_a_part_the_writer_refuses_leaves_the_note_as_it_was(vault: _Vault) -> None:
    """The report names the kind of error, whose text can quote the note."""
    with patch.object(VaultWriter, "write_fragment", _full_after(1, ValueError(LOW))):
        summary = vault.sort()
    assert summary.errors == (f"failed to write the parts of {NOTE} (ValueError)",)
    assert "classification_method" not in vault.notes()[0].metadata


def _break_off(vault: _Vault, written: int) -> None:
    """Run a pass that dies once *written* parts are on disk."""
    left = [written]

    def _stop(self: VaultWriter, *args: object, **more: object) -> Path:
        if not left[0]:
            raise KeyboardInterrupt
        left[0] -= 1
        return WRITE(self, *args, **more)

    after = "creek.classify.classify_engine._finalise_fragment_write"
    with (
        patch.object(VaultWriter, "write_fragment", _stop),
        patch(after, side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        vault.sort(force=True)
    assert len(vault.notes()) == 1 + written


@pytest.mark.parametrize("written", [0, 1, 2])
@pytest.mark.parametrize("sorted_before", [False, True])
def test_a_cut_that_was_broken_off_is_finished_by_the_next_pass(
    vault: _Vault, written: int, *, sorted_before: bool
) -> None:
    """The parts that are there stay, with what the owner put in them."""
    if sorted_before:
        vault.sort(cut=False)
    before = vault.path.read_bytes()
    _break_off(vault, written)
    assert vault.path.read_bytes() == before
    vault.edit("The year (1 of 2)", comment="Mine.")
    vault.sort(force=sorted_before)
    assert vault.is_cut_in_two()
    assert vault.notes()[1].get("comment") == ("Mine." if written else None)


def test_the_parts_of_a_part_are_finished_too(vault: _Vault) -> None:
    """A note without a frequency goes down to its sentences."""
    vault.model.sees_no_frequency_in = "note"
    vault.model.fails = "low"
    _break_off(vault, 2)
    vault.sort()
    parts = {post["id"]: post for post in vault.notes()}
    named = [part for post in parts.values() for part in post["child_ids"]]
    assert sorted(named) == sorted(set(parts) - {NOTE})


@pytest.mark.parametrize("change", ["written in", "moved", "cut elsewhere", "broken"])
def test_a_part_that_does_not_fit_is_left_and_the_note_stays_whole(
    vault: _Vault, change: str
) -> None:
    """Naming it would leave some of the note's words out of its parts."""
    _break_off(vault, 1)
    (part,) = vault.path.parent.glob("*1-of-2*")
    if change == "written in":
        vault.edit("The year (1 of 2)", body="My own words in this part.")
    elif change == "moved":
        part = part.rename(vault.root / "01-Fragments" / "moved.md")
    elif change == "cut elsewhere":
        vault.edit("The year", body=f"{UP}\n\n{LOW}")
        vault.model.backwards = True
    before = part.read_bytes()
    if change == "broken":
        part.write_bytes(before.replace(b"tags:", b"tags: [", 1))
    kept = part.read_bytes()
    vault.sort()
    assert part.read_bytes() == kept
    part.write_bytes(before)
    note, *held = vault.notes()
    assert len(held) == 1
    assert note["child_ids"] == []
    assert note["wavelength"]["phase"] == "bottoming_out"
    assert note["classification_method"] == "llm"


@pytest.mark.parametrize("deleted", [False, True])
def test_a_part_in_another_folder_is_not_written_twice(
    vault: _Vault, *, deleted: bool
) -> None:
    """Whether a pass was broken off, or the owner deleted the other part."""
    if deleted:
        vault.sort()
        for page in vault.path.parent.glob("*2-of-2*"):
            page.unlink()
    else:
        _break_off(vault, 1)
    (part,) = vault.path.parent.glob("*1-of-2*")
    moved = vault.root / "01-Fragments" / "Mine" / part.name
    moved.parent.mkdir()
    part.rename(moved)
    vault.edit("The year (1 of 2)", privacy_tier="intimate")
    vault.sort(force=deleted)
    assert moved.exists()
    assert vault.is_cut_in_two()
    assert vault.notes()[1]["privacy_tier"] == "intimate"


def test_a_note_that_turns_no_more_leaves_a_stray_part_alone(vault: _Vault) -> None:
    """A pass removes no file, whatever it is."""
    _break_off(vault, 1)
    vault.model.sees_no_phase_in = "up"
    vault.sort()
    assert len(vault.notes()) == 2
    assert vault.notes()[0]["wavelength"]["phase"] == "bottoming_out"


@pytest.mark.parametrize("cut", [False, True])
def test_no_pass_takes_away_a_part_or_what_its_owner_put_in(
    vault: _Vault, *, cut: bool
) -> None:
    """Tags, a mark, a comment and a new file name all outlive a forced pass."""
    vault.sort()
    mine = {"tags": ["mine", "keep"], "comment": "Mine.", "privacy_tier": "intimate"}
    vault.edit("The year (1 of 2)", **mine)
    vault.edit("The year (2 of 2)", body="My own words in this part.")
    moved = vault.root / "01-Fragments" / "Mine" / "renamed.md"
    moved.parent.mkdir()
    for page in vault.path.parent.glob("*1-of-2*"):
        page.rename(moved)
    vault.sort(force=True, cut=cut)
    note, low, up = vault.notes()
    assert note["child_ids"] == [low["id"], up["id"]]
    assert note["wavelength"]["phase"] == "unclassified"
    assert {"mine", "keep"} <= set(low["tags"])
    assert (low["comment"], low["privacy_tier"]) == ("Mine.", "intimate")
    assert up.content == "My own words in this part."
    assert not list(vault.root.rglob("Orphaned/*.md"))


def test_a_note_whose_parts_the_owner_deleted_is_cut_anew(vault: _Vault) -> None:
    """How to have a note cut again after writing in it."""
    vault.sort()
    for page in vault.path.parent.glob("*-of-2*"):
        page.unlink()
    vault.edit("The year", body=f"{LOW}\n\n{UP} And a third one today.")
    vault.sort(force=True)
    assert vault.is_cut_in_two()
    assert vault.notes()[2].content == f"{UP} And a third one today."


def test_a_cut_that_an_older_creek_made_is_left_alone(vault: _Vault) -> None:
    """Its parts name their note, are other pieces of it, and aren't named by it."""
    vault.sort()
    vault.edit("The year (1 of 2)", id="frag-older0000001", tags=["keep"])
    vault.edit("The year", child_ids=[])
    vault.sort(force=True)
    note, low, _up = vault.notes()
    assert (note["child_ids"], "keep" in low["tags"]) == ([], True)
    assert note["wavelength"]["phase"] == "bottoming_out"


def test_a_part_the_owner_deleted_comes_back_with_a_forced_pass(vault: _Vault) -> None:
    """The other one stays as it is."""
    vault.sort()
    vault.edit("The year (2 of 2)", comment="Mine.")
    (gone,) = vault.path.parent.glob("*1-of-2*")
    gone.unlink()
    vault.sort(force=True, cut=False)
    assert vault.notes()[0]["wavelength"]["phase"] == "unclassified"
    vault.sort(force=True)
    assert vault.is_cut_in_two()
    assert vault.notes()[2]["comment"] == "Mine."


def test_parts_with_a_broken_header_are_not_replaced(vault: _Vault) -> None:
    """They are in the vault, whatever the index makes of them."""
    vault.sort()
    for title in ("The year (1 of 2)", "The year (2 of 2)"):
        vault.edit(title, level="zzz", comment="Mine.")
    vault.sort(force=True)
    assert vault.is_cut_in_two()
    assert [post["comment"] for post in vault.notes()[1:]] == ["Mine.", "Mine."]


def test_a_part_with_a_broken_header_stays_named(vault: _Vault) -> None:
    """A cut of another kind would leave its file behind, named by nobody."""
    vault.sort()
    for page in vault.path.parent.glob("*2-of-2*"):
        page.unlink()
    vault.edit("The year (1 of 2)", level="zzz")
    vault.edit("The year", frequency={"primary": "unclassified", "secondary": []})
    vault.model.sees_no_frequency_in = "note"
    vault.sort(force=True)
    note, *held = vault.notes()
    assert len(held) == 1
    assert held[0]["id"] in note["child_ids"]


def test_a_pass_that_does_not_cut_takes_a_note_at_its_word(vault: _Vault) -> None:
    """Parts with a broken header are there, though the index has no row for them."""
    vault.sort()
    for title in ("The year (1 of 2)", "The year (2 of 2)"):
        vault.edit(title, level="zzz")
    vault.sort(force=True, cut=False)
    assert vault.is_cut_in_two()


def test_two_files_with_one_id_keep_the_parts(vault: _Vault) -> None:
    """A copy that a sync made is cut like the first, and shares its parts."""
    copy = vault.path.with_name("year-conflict.md")
    copy.write_bytes(vault.path.read_bytes())
    with patch.object(VaultWriter, "write_fragment", _full_after(3)):
        vault.sort()
    vault.sort(force=True)
    posts = vault.notes()
    assert [post["title"] for post in posts].count("The year") == 2
    assert len(posts) == 4


@pytest.mark.parametrize("deleted", [False, True])
def test_a_note_goes_where_its_most_private_part_may_go(
    vault: _Vault, *, deleted: bool
) -> None:
    """The owner marked one part, and the note says the same words.

    When the other part is gone, the note is cut anew, by the same model.
    """
    vault.sort()
    for page in vault.path.parent.glob("*2-of-2*"):
        if deleted:
            page.unlink()
    vault.edit("The year (1 of 2)", privacy_tier="intimate")
    config = CreekConfig()
    config.classification.reatomize = True
    config.llm = LLMRoutingConfig(
        classification=LLMConfig(provider="anthropic"),
        default=LLMConfig(provider="ollama"),
    )
    asked: list[tuple[str, str]] = []

    def _provider(conf: LLMConfig) -> _Model:
        model = _Model()
        ask = model.complete

        def _complete(prompt: str, *, max_tokens: int | None = None) -> Completion:
            asked.append((str(conf.provider), _kind(prompt)))
            return ask(prompt, max_tokens=max_tokens)

        model.complete = _complete  # type: ignore[method-assign]
        return model

    with patch("creek.classify.llm.orchestrator.build_provider", side_effect=_provider):
        run_classify(vault_path=vault.root, config=config, method="llm", force=True)
    clouds = [kind for provider, kind in asked if provider != "ollama"]
    assert clouds == ([] if deleted else ["up"])
    assert {("ollama", "low"), ("ollama", "note")} <= set(asked)
    assert (("ollama", "turns") in asked) is deleted
    note, low, _up = vault.notes()
    assert (note["privacy_tier"], low["privacy_tier"]) == ("personal", "intimate")
    assert note["classification_provider"] == "ollama"


def test_a_part_of_a_part_counts_too(vault: _Vault) -> None:
    """The sentences of a paragraph, and one that forgot which note it is from."""
    vault.model.sees_no_frequency_in = "note"
    vault.model.fails = "low"
    vault.sort()
    note = Fragment.model_validate(frontmatter.load(str(vault.path)).metadata)
    posts = {str(post["id"]): post for post in vault.notes()}
    (sentences,) = (
        post["child_ids"]
        for post in posts.values()
        if post["child_ids"] and post["id"] != NOTE
    )
    assert set(sentences) < NotesAbove(vault.root).below(note)
    forgetful = note.model_copy(update={"child_ids": []})
    assert NotesAbove(vault.root).below(forgetful) == set(posts) - {NOTE}
    vault.edit(str(posts[note.child_ids[0]]["title"]), parent_id=None)
    assert NotesAbove(vault.root).below(note) == set(posts) - {NOTE}


def test_no_part_of_a_part_is_left_without_a_name(vault: _Vault) -> None:
    """A part that names none of its own would not name them after a new cut."""
    vault.model.sees_no_frequency_in = "note"
    vault.model.fails = "low"
    vault.sort()
    pages = {
        page: frontmatter.load(str(page)) for page in vault.path.parent.glob("*.md")
    }
    (above,) = (
        post
        for post in pages.values()
        if post.metadata.get("child_ids") and post["id"] != NOTE
    )
    for page, post in pages.items():
        if post["id"] not in {NOTE, above["id"]}:
            page.unlink()
    vault.edit(str(above["title"]), child_ids=[])
    vault.sort(force=True)
    posts = vault.notes()
    named = {part for post in posts for part in post["child_ids"]}
    assert {post["id"] for post in posts} <= named | {NOTE}


def test_a_practice_is_filed_once(vault: _Vault) -> None:
    """From the part that holds it, however often the note is sorted."""
    vault.sort()
    vault.sort(force=True)
    assert vault.notes()[0]["praxis_potential"] == "none"
    assert len(list((vault.root / "04-Praxis").rglob("*.md"))) == 1


def test_a_note_split_at_its_paragraphs_gives_each_its_own(vault: _Vault) -> None:
    """The other way to split, for a verdict without a frequency."""
    vault.model.sees_no_frequency_in = "note"
    vault.sort()
    parts = {post.content: post for post in vault.notes() if post["id"] != NOTE}
    low, up = parts[LOW], parts[UP]
    assert (low["tags"], up["tags"]) == (["mine", "floor"], ["mine", "chisels"])
    assert (low["emotional_texture"], up["emotional_texture"]) == (["grief"], ["joy"])
    assert len(list((vault.root / "04-Praxis").rglob("*.md"))) == 1


def test_the_phase_reports_count_the_parts_and_not_the_note(vault: _Vault) -> None:
    """The note's mode is in both parts too, and would be there three times."""
    vault.sort()
    anchor = datetime.now(tz=UTC).date()
    chart = generate_phase_map(vault.root, mode="monthly", anchor=anchor)
    assert chart is not None
    assert "Fragments observed: 2" in chart.read_text(encoding="utf-8")
    (profile,) = ModeProfileGenerator().generate_mode_profiles(vault.root)
    text = profile.read_text(encoding="utf-8")
    assert "The year (1 of 2)" in text
    assert "|The year]]" not in text


def test_no_model_on_the_device_leaves_only_that_note_out(vault: _Vault) -> None:
    """An intimate part keeps its note from the cloud, and the run goes on."""
    vault.sort()
    vault.edit("The year (1 of 2)", privacy_tier="intimate")
    config = CreekConfig()
    cloud = LLMConfig(provider="anthropic")
    config.llm = LLMRoutingConfig(classification=cloud, default=cloud)
    with patch(
        "creek.classify.llm.orchestrator.build_provider", return_value=vault.model
    ):
        vault.model.asked.clear()
        summary = run_classify(
            vault_path=vault.root,
            config=config,
            method="llm",
            force=True,
            fragment_ids=[NOTE],
        )
    assert vault.model.asked == []
    assert summary.withheld_above_ceiling == 1
    assert vault.is_cut_in_two()
