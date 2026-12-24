"""A reflection is read beside the right few past notes, in the writer's voice.

The end-to-end half of :mod:`tests.test_past_notes`: what reaches the model,
what may be said about a past note, and what a reflection is allowed to cost.
Costs are pinned as counts (files opened, model calls), never as times.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek.classify.llm.pool_boundary import pool_prompt_within_cap
from creek.classify.llm.providers import (
    ProviderRateLimitError,
    RequestKeyRejectedError,
)
from creek.classify.position import build_position_prompt, parse_position
from creek.models import PrivacyTier
from creek.vault import index as index_module
from creek.vault.index import VaultIndex, index_path, open_index
from creek.vault.past_notes import MAX_PAST_NOTES, Position
from creek_mcp.compiled_pages import RelatedCompiled
from creek_mcp.index_warmer import RECHECK_SECONDS, IndexWarmer
from creek_mcp.past_grounding import admitted_tiers
from creek_mcp.tier_ceiling import TierCeiling, tier_sensitivity
from creek_mcp.tools.reflect import RATE_LIMITED_REASON, reflect_tool
from tests.test_past_notes import _write

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

ENTRY: Final[str] = "I said yes to three more things today and I am so tired."
QUOTE: Final[str] = "I said yes to three more things"
PLACED: Final[str] = '{"frequency": "F3", "phase": "rising", "dosage": "toxic"}'
PASSAGE: Final[str] = "I went quiet for a week. The world kept its shape without me."
_PLACING: Final[str] = "Say where this journal entry stands"
MAX_MODEL_CALLS: Final[int] = 2


def _reply(**note: Any) -> str:
    """Return one model turn holding one note."""
    written = {"quote": QUOTE, "kind": "pattern", "note": "It costs you.", **note}
    return json.dumps({"notes": [written]})


class _Model:
    """A scripted model: one answer to "where", one to the reflection."""

    def __init__(
        self,
        reply: str = "",
        *,
        place: str = PLACED,
        place_error: Exception | None = None,
    ) -> None:
        """Script the two answers."""
        self._reply = reply or _reply()
        self._place = place
        self._place_error = place_error
        self.prompts: list[str] = []
        self.tiers: list[PrivacyTier] = []
        self.budgets: list[int] = []

    def __call__(self, tier: PrivacyTier, *, max_tokens: int) -> Callable[[str], str]:
        """Return the routed model, recording how it was asked for."""
        self.tiers.append(tier)
        self.budgets.append(max_tokens)
        return self._answer

    def _answer(self, prompt: str) -> str:
        """Answer *prompt*, recording it."""
        self.prompts.append(prompt)
        if not prompt.startswith(_PLACING):
            return self._reply
        if self._place_error is not None:
            raise self._place_error
        return self._place

    @property
    def reflection(self) -> str:
        """The prompt the notes were written from."""
        return self.prompts[-1]


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a minimal vault root."""
    root = tmp_path / "vault"
    for folder in ("00-Creek-Meta", "01-Fragments"):
        (root / folder).mkdir(parents=True)
    return root


def _reflect(vault: Path, model: _Model, **kwargs: Any) -> dict[str, Any]:
    """Reflect on :data:`ENTRY` at a ``personal`` ceiling unless told otherwise."""
    arguments: dict[str, Any] = {
        "content": ENTRY,
        "privacy_tier_ceiling": TierCeiling.PERSONAL,
        **kwargs,
    }
    if "entry_ref" in kwargs:
        arguments.pop("content")
    return reflect_tool(vault_path=vault, llm_factory=model, **arguments)


# ---- placing the entry ----


def test_an_unlabelled_entry_is_placed_once_then_reflected_on(vault: Path) -> None:
    """Two calls at most: one short one to place it, one to write the notes."""
    _write(vault, "river", body=PASSAGE)
    model = _Model()

    result = _reflect(vault, model)

    assert result["status"] == "ok"
    assert len(model.prompts) == MAX_MODEL_CALLS
    assert ENTRY in model.prompts[0]
    assert model.budgets[0] < model.budgets[1]
    assert PASSAGE in model.reflection


def test_a_labelled_entry_is_not_placed_again(vault: Path) -> None:
    """Creek already saved where it stands, so only the notes are asked for."""
    _write(vault, "entry", body=ENTRY)
    _write(vault, "river", body=PASSAGE)
    model = _Model()

    result = _reflect(vault, model, entry_ref="frag-entry")

    assert result["status"] == "ok"
    assert len(model.prompts) == 1
    assert PASSAGE in model.reflection
    assert model.reflection.count(ENTRY) == 1, "the entry was quoted back to itself"


def test_a_vault_with_nothing_placed_spends_no_call_on_placing(vault: Path) -> None:
    """There is nothing a position could find, so nobody is asked for one."""
    _write(vault, "unsorted", frequency="unclassified", phase="unclassified")
    model = _Model()

    result = _reflect(vault, model)

    assert result["status"] == "ok"
    assert len(model.prompts) == 1
    assert "SOURCE FRAGMENTS:\n(none)" in model.reflection


@pytest.mark.parametrize(
    "model",
    [
        _Model(place="I would rather not say."),
        _Model(place="[1, 2]"),
        _Model(place='{"frequency": "F99", "phase": 3}'),
        _Model(place_error=RuntimeError("a message that must not be logged")),
    ],
)
def test_an_entry_nobody_can_place_is_reflected_on_without_past_notes(
    vault: Path, model: _Model, caplog: pytest.LogCaptureFixture
) -> None:
    """No rule or keyword steps in: no answer means no past notes, and a reply."""
    _write(vault, "river", body=PASSAGE)

    result = _reflect(vault, model)

    assert result["status"] == "ok"
    assert "past_notes_unavailable" not in result
    assert PASSAGE not in model.reflection
    assert "must not be logged" not in caplog.text


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ProviderRateLimitError("wait"), RATE_LIMITED_REASON),
        (RequestKeyRejectedError("no"), "reflection request key rejected"),
    ],
)
def test_a_limit_or_a_refused_key_stops_at_the_first_call(
    vault: Path, error: Exception, reason: str
) -> None:
    """The second call would meet the same answer, so it is not made."""
    _write(vault, "river")
    model = _Model(place_error=error)

    result = _reflect(vault, model)

    assert (result["status"], result["reason"]) == ("refused", reason)
    assert len(model.prompts) == 1


def test_a_long_entry_is_placed_by_its_opening(vault: Path) -> None:
    """The longest entry a reflection may read still fits the placing prompt."""
    _write(vault, "river", body=PASSAGE)
    model = _Model()

    _reflect(vault, model, content=f"{ENTRY} " + "and more of the day " * 520)

    assert pool_prompt_within_cap(model.prompts[0])
    assert len(model.prompts[0]) < len(model.reflection)


def test_an_entry_over_the_cap_is_refused_with_no_call_at_all(vault: Path) -> None:
    """Nothing is dialled for an entry that cannot be read whole."""
    _write(vault, "river")
    model = _Model()

    result = _reflect(vault, model, content="a very long day " * 5_000)

    assert (result["status"], result["reason"]) == ("refused", "prompt_too_long")
    assert model.prompts == []
    assert model.tiers == []


def test_the_placing_prompt_offers_only_the_vocabulary() -> None:
    """Every choice is spelled out, ``unclassified`` is not one of them."""
    prompt = build_position_prompt("the entry")

    assert prompt.startswith(_PLACING)
    assert "- dosage: medicine, toxic, ambiguous\n" in prompt
    assert "unclassified" not in prompt
    assert prompt.endswith("ENTRY:\nthe entry")


def test_a_placed_answer_is_read_through_any_wrapping() -> None:
    """Prose or a fence around the JSON does not lose it."""
    answer = (
        '```json\n{"frequency": "F3", "phase": "rising", "dosage": null, '
        '"mode": "express", "orientation": "do", "voice_register": "raw"}\n```'
    )

    assert parse_position(answer) == Position(
        frequency="F3",
        phase="rising",
        mode="express",
        orientation="do",
        voice_register="raw",
    )


# ---- what reaches the model ----


def test_the_prompt_says_which_note_it_is_and_why(vault: Path) -> None:
    """Number, title, day, relation and passage, same place first."""
    _write(vault, "river", body=PASSAGE, day=4)
    _write(vault, "stone", dosage="medicine", body="I held my ground.", day=2)
    model = _Model()

    _reflect(vault, model)

    assert (
        "- [1] Note river (2026-03-04, from the same place as this entry)\n"
        f"  {PASSAGE}\n\n"
        "- [2] Note stone (2026-03-02, from the same place on its other side)\n"
        "  I held my ground."
    ) in model.reflection
    assert '"past_words"' in model.reflection


def test_with_no_past_notes_the_prompt_says_nothing_of_them(vault: Path) -> None:
    """The way to point at a past note is explained only when there is one."""
    model = _Model()

    _reflect(vault, model)

    assert "past_words" not in model.reflection


def test_the_entrys_place_sets_the_tone(vault: Path) -> None:
    """Frequency, phase, stance and register skills follow the entry."""
    _write(vault, "river")
    model = _Model(
        place='{"frequency": "F3", "phase": "rising", "mode": "express", '
        '"orientation": "do", "voice_register": "raw"}'
    )

    result = _reflect(vault, model)

    for line in (
        "## The tone this entry calls for",
        "- Frequency: Declarative first-person with heat behind it.",
        "- Phase: Energy is gathering.",
        "- Stance: Writing to enact a frequency",
        "- Register: Write in a raw register.",
    ):
        assert line in model.reflection
    assert result["voice"] == "higher_self", "a tone alone is not the owner's voice"


def test_the_owners_own_skills_for_that_place_are_switched_on(vault: Path) -> None:
    """An owner's frequency or stance skill is used where it fits, only there."""
    skills = vault / "creek-skills"
    for folder, name, text in (
        ("frequencies", "F3", "I write power as standing still."),
        ("frequencies", "F9", "I write unity as weather."),
        ("modes", "express-do", "I tell you what I did."),
    ):
        (skills / folder).mkdir(parents=True, exist_ok=True)
        (skills / folder / f"{name}.SKILL.md").write_text(text, encoding="utf-8")
    _write(vault, "river")
    model = _Model(
        place='{"frequency": "F3", "phase": "rising", "mode": "express", '
        '"orientation": "do"}'
    )

    result = _reflect(vault, model)

    assert result["voice"] == "owner"
    assert "I write power as standing still." in model.reflection
    assert "I tell you what I did." in model.reflection
    assert "I write unity as weather." not in model.reflection


def test_a_caller_that_cannot_read_voice_gets_no_tone(vault: Path) -> None:
    """Below the voice minor the style is not even looked for."""
    _write(vault, "river", body=PASSAGE)
    model = _Model()

    _reflect(vault, model, apply_owner_voice=False)

    assert "The tone this entry calls for" not in model.reflection
    assert PASSAGE in model.reflection


# ---- privacy ----


@pytest.mark.parametrize("tier", list(PrivacyTier))
@pytest.mark.parametrize("ceiling", list(TierCeiling))
def test_a_note_reaches_the_model_exactly_when_its_level_is_admitted(
    vault: Path, tier: PrivacyTier, ceiling: TierCeiling
) -> None:
    """The ceiling admits or it does not, and the routing tier always dominates.

    Not even a title of an unadmitted note reaches the prompt, and whatever was
    admitted is never more sensitive than the tier the model was asked for at.
    """
    _write(vault, "river", tier=tier, body=PASSAGE)
    model = _Model()

    _reflect(vault, model, privacy_tier_ceiling=ceiling)

    admitted = tier in admitted_tiers(ceiling, None)
    assert (PASSAGE in model.reflection) is admitted
    assert ("Note river" in model.reflection) is admitted
    if admitted:
        assert all(
            tier_sensitivity(asked) >= tier_sensitivity(tier) for asked in model.tiers
        )


def test_an_open_entry_is_read_beside_open_notes_only(vault: Path) -> None:
    """The entry's own level caps its past notes, whatever the caller may read."""
    _write(vault, "entry", tier=PrivacyTier.OPEN, body=ENTRY)
    _write(vault, "private", tier=PrivacyTier.PERSONAL, body=PASSAGE)
    _write(vault, "public", tier=PrivacyTier.OPEN, body="Everyone knows this one.")
    model = _Model()

    _reflect(vault, model, entry_ref="frag-entry")

    assert "Everyone knows this one." in model.reflection
    assert PASSAGE not in model.reflection


def test_an_unclassified_entry_ranks_with_personal() -> None:
    """The one equivalence every ceiling uses holds here too."""
    tiers = admitted_tiers(TierCeiling.ALL, PrivacyTier.UNCLASSIFIED)

    assert tiers == {PrivacyTier.OPEN, PrivacyTier.PERSONAL, PrivacyTier.UNCLASSIFIED}


# ---- what a note may say about the past ----


def test_a_note_can_point_at_the_past_note_it_draws_on(vault: Path) -> None:
    """The reference carries what a reader needs to find the note again."""
    _write(vault, "river", body=PASSAGE, day=4)
    words = "The world kept its shape without me."
    model = _Model(_reply(past=1, past_words=words))

    (note,) = _reflect(vault, model)["notes"]

    assert note["past_note"] == {
        "id": "frag-river",
        "title": "Note river",
        "written_on": "2026-03-04",
        "relation": "same_place",
        "quote": words,
    }


@pytest.mark.parametrize(
    "claim",
    [
        {"past": 1, "past_words": "The world fell apart without me."},
        {"past": 2, "past_words": "The world kept its shape"},
        {"past": 0, "past_words": "The world kept its shape"},
        {"past": True, "past_words": "The world kept its shape"},
        {"past": "1", "past_words": "The world kept its shape"},
        {"past": 1, "past_words": ""},
        {"past": 1},
    ],
)
def test_a_reference_that_cannot_be_checked_is_dropped(
    vault: Path, claim: dict[str, Any]
) -> None:
    """The note stays; the claim about the past does not."""
    _write(vault, "river", body=PASSAGE)

    (note,) = _reflect(vault, _Model(_reply(**claim)))["notes"]

    assert note == {"quote": QUOTE, "kind": "pattern", "note": "It costs you."}


@pytest.mark.parametrize(
    ("body", "kept"),
    [
        ('You once wrote "the world kept its shape without me".', True),
        ("You once wrote “I went quiet for a week.”", True),
        ('You once wrote "the world ended when I went quiet".', False),
        ('A small "yes" can weigh a lot.', True),
    ],
)
def test_words_the_writer_never_wrote_are_never_quoted_as_theirs(
    vault: Path, body: str, kept: bool
) -> None:
    """A phrase in quotation marks must be in the entry or a past note."""
    _write(vault, "river", body=PASSAGE)

    result = _reflect(vault, _Model(_reply(note=body)))

    assert bool(result["notes"]) is kept


# ---- what it costs ----


def test_a_reflection_opens_only_the_notes_it_uses(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sixty notes in the vault, three opened, and the folder never walked."""
    for number in range(30):
        _write(vault, f"toxic-{number}", day=1 + number % 28)
        _write(vault, f"medicine-{number}", dosage="medicine", day=1 + number % 28)
    with open_index(vault):
        pass
    opened: list[Path] = []
    load = index_module._load_fragment

    def spy(path: Path) -> Any:
        opened.append(path)
        return load(path)

    monkeypatch.setattr(index_module, "_load_fragment", spy)
    monkeypatch.setattr(VaultIndex, "refresh", _never)
    monkeypatch.setattr(VaultIndex, "iter", _never)
    model = _Model()

    _reflect(vault, model, warmer=IndexWarmer(run=lambda _work: None))

    assert len(opened) == MAX_PAST_NOTES
    assert model.reflection.count("(2026-03-") == MAX_PAST_NOTES


def _never(*_args: object, **_kwargs: object) -> None:
    """Stand in for a read of the whole vault."""
    msg = "a reflection read the whole vault"
    raise AssertionError(msg)


# ---- an index that is not ready ----


def _unbuilt(vault: Path) -> None:
    """Leave the vault without an index."""
    assert not index_path(vault).exists()


def _outdated(vault: Path) -> None:
    """Leave an index from another schema version."""
    with open_index(vault) as index:
        index._connection.execute("PRAGMA user_version = 4")


def _stale(vault: Path) -> None:
    """Leave an index a failed write marked stale."""
    with open_index(vault):
        pass
    index_module._mark_stale(index_path(vault))


@pytest.mark.parametrize("leave", [_unbuilt, _outdated, _stale])
def test_nobody_waits_for_an_index_that_is_not_ready(
    vault: Path, leave: Callable[[Path], None]
) -> None:
    """The reflection answers now and says so; the next one has its past notes."""
    _write(vault, "river", body=PASSAGE)
    leave(vault)
    waiting: list[Callable[[], None]] = []
    warmer = IndexWarmer(run=waiting.append)

    first = _Model()
    result = _reflect(vault, first, warmer=warmer)
    _reflect(vault, _Model(), warmer=warmer)

    assert result["status"] == "ok"
    assert result["past_notes_unavailable"] is True
    assert len(first.prompts) == 1
    assert len(waiting) == 1, "a second rebuild was started beside the first"

    waiting.pop()()
    second = _Model()
    result = _reflect(vault, second, warmer=warmer)

    assert "past_notes_unavailable" not in result
    assert PASSAGE in second.reflection


def test_a_ready_index_is_rechecked_now_and_then(vault: Path) -> None:
    """A note written outside Creek is found without a reflection paying for it."""
    _write(vault, "river")
    with open_index(vault):
        pass
    now = [0.0]
    runs: list[int] = []

    def run(work: Callable[[], None]) -> None:
        runs.append(1)
        work()

    warmer = IndexWarmer(run=run, clock=lambda: now[0])
    for moment in (0.0, RECHECK_SECONDS - 1, RECHECK_SECONDS):
        now[0] = moment
        _reflect(vault, _Model(), warmer=warmer)

    # Each reflection reads the index twice; only the first and last moments
    # were due, and only once each.
    assert len(runs) == 2


def test_index_upkeep_waits_until_no_reflection_is_being_answered(vault: Path) -> None:
    """A check that comes due mid-reflection starts once, after the last answer.

    On a vault with a sixteenth of a core, a look at every file started beside a
    reflection takes the CPU the person is waiting on.
    """
    _write(vault, "river")
    with open_index(vault):
        pass
    runs: list[Path] = []

    def run(work: Callable[[], None]) -> None:
        runs.append(vault)
        work()

    warmer = IndexWarmer(run=run)

    with warmer.answering():
        with warmer.answering():
            _reflect(vault, _Model(), warmer=warmer)
            assert runs == []
        assert runs == [], "one reflection was still being answered"
    assert runs == [vault]

    with warmer.answering():
        pass
    assert runs == [vault], "nothing new was due"


def test_upkeep_that_was_due_still_runs_when_a_reflection_fails(vault: Path) -> None:
    """An answer that ends in an error does not strand the upkeep behind it."""
    runs: list[int] = []
    warmer = IndexWarmer(run=lambda work: (runs.append(1), work())[1])
    msg = "the model is down"

    with pytest.raises(RuntimeError, match=msg), warmer.answering():
        warmer.rebuild(vault)
        raise RuntimeError(msg)

    assert runs == [1]


def test_held_upkeep_that_cannot_start_does_not_cost_the_answer(
    vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """No thread to spare is logged by type; the reflection still stands."""

    def run(_work: Callable[[], None]) -> None:
        msg = "VAULT-SECRET-4c19"
        raise RuntimeError(msg)

    warmer = IndexWarmer(run=run)
    with warmer.answering():
        warmer.rebuild(vault)

    assert "RuntimeError" in caplog.text
    assert "VAULT-SECRET-4c19" not in caplog.text


def test_an_index_that_breaks_mid_read_costs_only_the_past_notes(
    vault: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The failure is named by type, never by its message."""
    _write(vault, "river", body=PASSAGE)

    def broken(*_args: object, **_kwargs: object) -> None:
        msg = "VAULT-SECRET-4c19"
        raise sqlite3.OperationalError(msg)

    monkeypatch.setattr(VaultIndex, "own_in_cell", broken)

    with caplog.at_level(logging.WARNING):
        result = _reflect(vault, _Model())

    assert result["status"] == "ok"
    assert result["past_notes_unavailable"] is True
    assert "OperationalError" in caplog.text
    assert "VAULT-SECRET-4c19" not in caplog.text


def test_the_warmer_survives_a_refresh_that_fails(
    vault: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed background refresh is logged by type and can be tried again."""

    def broken(_self: VaultIndex) -> int:
        msg = "VAULT-SECRET-4c19"
        raise OSError(msg)

    attempts: list[int] = []

    def run(work: Callable[[], None]) -> None:
        attempts.append(1)
        work()

    warmer = IndexWarmer(run=run)
    monkeypatch.setattr(VaultIndex, "refresh", broken)
    warmer.rebuild(vault)
    warmer.rebuild(vault)

    assert len(attempts) == 2
    assert "OSError" in caplog.text
    assert "VAULT-SECRET-4c19" not in caplog.text


def test_a_warmer_that_cannot_start_can_be_asked_again(vault: Path) -> None:
    """A thread that will not start does not lock the warmer for good."""
    outcomes: list[Exception | None] = [RuntimeError("no more threads"), None]
    started: list[int] = []

    def run(work: Callable[[], None]) -> None:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        started.append(1)
        work()

    warmer = IndexWarmer(run=run)
    with pytest.raises(RuntimeError, match="no more threads"):
        warmer.rebuild(vault)
    warmer.rebuild(vault)

    assert started == [1]


def test_the_production_warmer_works_off_the_callers_thread(vault: Path) -> None:
    """The default runs on a daemon thread and leaves a ready index behind."""
    import threading

    _write(vault, "river")
    warmer = IndexWarmer()
    before = set(threading.enumerate())
    warmer.rebuild(vault)
    for thread in set(threading.enumerate()) - before:
        assert thread.daemon
        thread.join(timeout=30)

    assert index_path(vault).is_file()


# ---- the prompt cap and the pages the notes belong to ----


def _seeds_of(seen: list[list[str]]) -> Callable[..., RelatedCompiled]:
    """Return a compiled lookup that records the seeds it is handed."""

    def record(seeds: list[str], *_args: object) -> RelatedCompiled:
        seen.append(list(seeds))
        return RelatedCompiled([], [], [])

    return record


def test_a_past_note_that_does_not_fit_is_counted_and_selects_nothing(
    vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The entry comes first: notes give way from the least related end (#1923).

    A dropped note was never read by the model, so it may neither be pointed at
    nor select a page as related.
    """
    _write(vault, "river", body="r" * 690, day=9)
    _write(vault, "stone", dosage="medicine", body="s" * 690)
    entry = f"{ENTRY} " + "and more of the day " * 460
    seen: list[list[str]] = []
    model = _Model(_reply(past=2, past_words="s" * 20))

    with caplog.at_level(logging.INFO, logger="creek_mcp.tools.reflect"):
        result = _reflect(vault, model, content=entry, related_lookup=_seeds_of(seen))

    assert "r" * 690 in model.reflection
    assert "s" * 690 not in model.reflection
    assert result["grounding_dropped"] == 1
    assert seen == [["frag-river"]]
    assert "past_note" not in result["notes"][0]
    assert "kept=1 dropped=1" in caplog.text
    assert "river" not in caplog.text


def test_the_entrys_own_id_leads_the_seeds(vault: Path) -> None:
    """Its own pages stay related, ahead of its past notes' pages."""
    _write(vault, "entry", body=ENTRY)
    _write(vault, "river", body=PASSAGE)
    seen: list[list[str]] = []

    result = _reflect(
        vault, _Model(), entry_ref="frag-entry", related_lookup=_seeds_of(seen)
    )

    assert seen == [["frag-entry", "frag-river"]]
    assert "grounding_dropped" not in result


def test_a_past_note_brings_the_practice_it_became(vault: Path) -> None:
    """A page compiled from a past note is related, through the real lookup."""
    _write(vault, "river", body=PASSAGE)
    page = vault / "04-Praxis" / "Rest.md"
    page.parent.mkdir()
    page.write_text(
        "---\ntype: praxis\nid: prax-1\ntitle: Rest first\npraxis_type: practice\n"
        "status: active\nderived_from:\n  - frag-river\n---\n\nRest first.\n",
        encoding="utf-8",
    )

    result = _reflect(vault, _Model())

    assert [row["title"] for row in result["related_praxis"]] == ["Rest first"]
