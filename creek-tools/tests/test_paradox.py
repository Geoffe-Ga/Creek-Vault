"""Tests for creek.generate.paradox — Paradox Preservation (Section 10.2).

Since #2160 (epic #2155) a paradox is a model's finding: candidate pairs are
fragments whose cached embeddings lie close, and a model (a deterministic fake
here) says which contradict and names the tension. The four label rules and
their tests — opposite phase, opposite confidence on a shared thread,
medicine-versus-toxic dosage, the title contradiction keywords, the
exhaustive-scan equivalence and the bounded-candidate scaling test of those
rules — were deleted with them. The note writer's tests stay.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.generate.liminal_judge import LiminalJudgmentRefusedError, Passage
from creek.generate.paradox import (
    REFLECTION_PROMPT,
    Paradox,
    ParadoxDetector,
    recorded_paradox_pairs,
)
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    PrivacyTier,
    SourcePlatform,
)
from tests.generate.voice_model import FakeVoiceModel, liminal_judge

if TYPE_CHECKING:
    from pathlib import Path

    from creek.models import FragmentLevel


def _passage(
    fid: str,
    body: str,
    *,
    tier: PrivacyTier = PrivacyTier.PERSONAL,
    level: FragmentLevel = "document",
    primary: Frequency = Frequency.F2,
) -> Passage:
    """One fragment with its body."""
    return Passage(
        fragment=Fragment(
            id=fid,
            title=f"Title {fid}",
            source=FragmentSource(platform=SourcePlatform.JOURNAL),
            frequency=FrequencyClassification(primary=primary),
            privacy_tier=tier,
            level=level,
        ),
        body=body,
    )


def _vec(*values: float) -> list[float]:
    """A small embedding vector."""
    return list(values)


def _tension(first: str, second: str) -> str | None:
    """Contradict where one passage affirms and the other denies."""
    if "YES" in first and "NO" in second:
        return "Holds and denies solitude."
    return None


# ---- Candidate pairs ----


class TestCandidatePairs:
    """Embedding similarity picks the pairs a model is shown."""

    def test_close_vectors_pair_and_far_ones_do_not(self) -> None:
        """Only pairs above the threshold are candidates."""
        passages = [_passage("a", "x"), _passage("b", "y"), _passage("c", "z")]
        embeddings = {"a": _vec(1, 0), "b": _vec(0.99, 0.05), "c": _vec(0, 1)}

        pairs = ParadoxDetector().candidate_pairs(passages, embeddings)

        assert [(a.fragment.id, b.fragment.id) for a, b, _ in pairs] == [("a", "b")]
        assert pairs[0][2] > 0.99

    def test_a_fragment_without_a_vector_is_never_a_candidate(self) -> None:
        """No vector, no pair: nothing is guessed from labels."""
        passages = [_passage("a", "x"), _passage("b", "y")]

        assert ParadoxDetector().candidate_pairs(passages, {"a": _vec(1, 0)}) == []

    def test_cross_level_pairs_are_dropped_unless_asked_for(self) -> None:
        """FEAT-025: a paragraph against its own section is structure."""
        passages = [
            _passage("a", "x", level="document"),
            _passage("b", "y", level="paragraph"),
        ]
        embeddings = {"a": _vec(1, 0), "b": _vec(1, 0)}
        detector = ParadoxDetector()

        assert detector.candidate_pairs(passages, embeddings) == []
        assert (
            len(detector.candidate_pairs(passages, embeddings, cross_level=True)) == 1
        )


# ---- Model judgment ----


class TestDetectParadoxes:
    """A pair is a paradox only where the model says so."""

    def test_the_models_contradiction_becomes_a_paradox(self) -> None:
        """Tension, model, shared frequencies and excerpts are recorded."""
        passages = [
            _passage("a", "YES solitude", tier=PrivacyTier.OPEN),
            _passage("b", "NO solitude", tier=PrivacyTier.PERSONAL),
        ]
        embeddings = {"a": _vec(1, 0), "b": _vec(1, 0)}
        model = FakeVoiceModel(contradict=_tension)

        (paradox,) = ParadoxDetector().detect_paradoxes(
            passages, embeddings=embeddings, judge=liminal_judge(model)
        )

        assert paradox.fragment_ids == ["a", "b"]
        assert paradox.tension == "Holds and denies solitude."
        assert paradox.judged_by == "fake-voice"
        assert paradox.privacy_tier == "personal"
        assert paradox.frequencies == ["F2"]
        assert paradox.excerpts == ["Title a", "Title b"]

    def test_a_pair_the_model_does_not_call_contradictory_is_dropped(self) -> None:
        """Close vectors alone make no paradox."""
        passages = [_passage("a", "YES"), _passage("b", "also YES")]
        embeddings = {"a": _vec(1, 0), "b": _vec(1, 0)}

        found = ParadoxDetector().detect_paradoxes(
            passages,
            embeddings=embeddings,
            judge=liminal_judge(FakeVoiceModel(contradict=_tension)),
        )

        assert found == []

    def test_an_intimate_pair_never_reaches_a_cloud_route(self) -> None:
        """Its bodies are not sent; the pair is counted unseen."""
        passages = [
            _passage("a", "YES", tier=PrivacyTier.INTIMATE),
            _passage("b", "NO SECRET"),
            _passage("c", "YES open", tier=PrivacyTier.OPEN),
        ]
        embeddings = {"a": _vec(1, 0), "b": _vec(1, 0), "c": _vec(0, 1)}
        model = FakeVoiceModel(contradict=_tension)
        judge = liminal_judge(model, provider_name="anthropic")

        with pytest.raises(LiminalJudgmentRefusedError) as caught:
            ParadoxDetector().detect_paradoxes(
                passages, embeddings=embeddings, judge=judge
            )
        assert caught.value.unavailable
        assert model.prompts == []
        assert judge.unseen == 1

    @pytest.mark.parametrize(
        ("tiers", "expected"),
        [
            ((PrivacyTier.OPEN, PrivacyTier.OPEN), "open"),
            ((PrivacyTier.OPEN, PrivacyTier.UNCLASSIFIED), "unclassified"),
            ((PrivacyTier.UNCLASSIFIED, PrivacyTier.PERSONAL), "personal"),
            ((PrivacyTier.PERSONAL, PrivacyTier.INTIMATE), "intimate"),
        ],
    )
    def test_the_note_carries_the_more_sensitive_tier(
        self, tiers: tuple[PrivacyTier, PrivacyTier], expected: str
    ) -> None:
        """#1506: the paradox is never less sensitive than its sources."""
        passages = [
            _passage("a", "YES", tier=tiers[0]),
            _passage("b", "NO", tier=tiers[1]),
        ]
        embeddings = {"a": _vec(1, 0), "b": _vec(1, 0)}

        (paradox,) = ParadoxDetector().detect_paradoxes(
            passages,
            embeddings=embeddings,
            judge=liminal_judge(FakeVoiceModel(contradict=_tension)),
        )

        assert paradox.privacy_tier == expected


class TestCreateParadoxNote:
    """Tests for ``ParadoxDetector.create_paradox_note``."""

    @pytest.fixture()
    def paradox(self) -> Paradox:
        """Build a sample Paradox referencing two fragments on F2."""
        return Paradox(
            fragment_ids=["frag-a", "frag-b"],
            tension="Solitude is held as refuge and as exile.",
            judged_by="fake-voice",
            privacy_tier="personal",
            frequencies=["F2"],
            excerpts=["Solitude as refuge", "Solitude as exile"],
            detected_date=date(2026, 4, 12),
        )

    def test_note_written_to_liminal_paradoxes(
        self,
        paradox: Paradox,
        tmp_path: Path,
    ) -> None:
        """The note is written under 10-Liminal/Paradoxes/."""
        detector = ParadoxDetector()
        note_path = detector.create_paradox_note(paradox, tmp_path)

        assert note_path.exists()
        assert note_path.parent == tmp_path / "10-Liminal" / "Paradoxes"

    def test_frontmatter_contains_required_fields(
        self,
        paradox: Paradox,
        tmp_path: Path,
    ) -> None:
        """Frontmatter carries type, fragment links, frequencies, date."""
        detector = ParadoxDetector()
        note_path = detector.create_paradox_note(paradox, tmp_path)
        post = frontmatter.load(str(note_path))

        assert post["type"] == "paradox"
        assert post["fragments"] == ["frag-a", "frag-b"]
        assert post["frequencies"] == ["F2"]
        assert post["detected_date"] == "2026-04-12"
        assert post["detection_method"] == "model"
        assert post["judged_by"] == "fake-voice"
        assert post["privacy_tier"] == "personal"

    @pytest.mark.parametrize(
        ("tension", "written"),
        [
            pytest.param(
                "Solitude is held as refuge and as exile.",
                "Solitude is held as refuge and as exile.",
                id="plain-tension-unchanged",
            ),
            pytest.param(
                "You should act now: solitude is refuge and exile.",
                "one option is to act when it feels right: "
                "solitude is refuge and exile.",
                id="directive-tension-softened",
            ),
        ],
    )
    def test_body_states_the_models_tension(
        self,
        paradox: Paradox,
        tmp_path: Path,
        tension: str,
        written: str,
    ) -> None:
        """The Observed Tension is the model's sentence, directive-guarded (#2237).

        It passes through the same Section 12.4 guard a decision's reason
        does: a plain sentence is written as the model gave it, directive and
        urgency phrasing is softened.
        """
        paradox.tension = tension
        body = frontmatter.load(
            str(ParadoxDetector().create_paradox_note(paradox, tmp_path))
        ).content

        assert f"## Observed Tension\n\n{written}\n" in body

    def test_paradox_tag_is_applied(
        self,
        paradox: Paradox,
        tmp_path: Path,
    ) -> None:
        """The ``paradox`` tag plus relevant frequency tags are set."""
        detector = ParadoxDetector()
        note_path = detector.create_paradox_note(paradox, tmp_path)
        post = frontmatter.load(str(note_path))

        tags = post["tags"]
        assert "paradox" in tags
        assert "f2" in tags

    def test_body_links_to_both_fragments(
        self,
        paradox: Paradox,
        tmp_path: Path,
    ) -> None:
        """Both fragment IDs appear as wikilinks in the body."""
        detector = ParadoxDetector()
        note_path = detector.create_paradox_note(paradox, tmp_path)
        body = frontmatter.load(str(note_path)).content

        assert "[[frag-a]]" in body
        assert "[[frag-b]]" in body

    def test_body_contains_both_excerpts(
        self,
        paradox: Paradox,
        tmp_path: Path,
    ) -> None:
        """Both fragment excerpts appear in the body."""
        detector = ParadoxDetector()
        note_path = detector.create_paradox_note(paradox, tmp_path)
        body = frontmatter.load(str(note_path)).content

        assert "Solitude as refuge" in body
        assert "Solitude as exile" in body

    def test_body_includes_reflection_prompt(
        self,
        paradox: Paradox,
        tmp_path: Path,
    ) -> None:
        """The reflection prompt is present, inviting integration not resolution."""
        detector = ParadoxDetector()
        note_path = detector.create_paradox_note(paradox, tmp_path)
        body = frontmatter.load(str(note_path)).content

        assert REFLECTION_PROMPT in body

    def test_body_contains_no_resolution_language(
        self,
        paradox: Paradox,
        tmp_path: Path,
    ) -> None:
        """The body never prescribes a resolution or renders judgment."""
        detector = ParadoxDetector()
        note_path = detector.create_paradox_note(paradox, tmp_path)
        text = note_path.read_text(encoding="utf-8").lower()

        forbidden = [
            "resolve",
            "resolution",
            "should",
            "must",
            "correct",
            "incorrect",
            "right answer",
            "wrong answer",
            "fix this",
        ]
        for term in forbidden:
            assert term not in text, f"paradox note leaked judgment: {term!r}"

    def test_idempotent_for_same_paradox(
        self,
        paradox: Paradox,
        tmp_path: Path,
    ) -> None:
        """Writing the same paradox twice produces a single stable file."""
        detector = ParadoxDetector()
        first = detector.create_paradox_note(paradox, tmp_path)
        second = detector.create_paradox_note(paradox, tmp_path)

        assert first == second
        files = list((tmp_path / "10-Liminal" / "Paradoxes").glob("*.md"))
        assert len(files) == 1


class TestIntimateParadoxIsRedacted:
    """An ``intimate`` paradox keeps its fragments' words off the note (#1506)."""

    _WORDS = ("Solitude as refuge", "Solitude as exile", "held as refuge")
    """The two excerpts, and a phrase of the model's tension."""

    @staticmethod
    def _paradox(tier: str) -> Paradox:
        """Build one paradox at *tier*."""
        return Paradox(
            fragment_ids=["frag-a", "frag-b"],
            tension="Solitude is held as refuge and as exile.",
            privacy_tier=tier,
            excerpts=["Solitude as refuge", "Solitude as exile"],
            detected_date=date(2026, 4, 12),
        )

    def test_the_words_move_to_the_stub_and_the_note_points_at_it(
        self, tmp_path: Path
    ) -> None:
        """The note keeps the links and the prompt; the stub holds the full body."""
        note = ParadoxDetector().create_paradox_note(
            self._paradox("intimate"), tmp_path
        )
        text = note.read_text(encoding="utf-8")
        post = frontmatter.loads(text)

        assert not [words for words in self._WORDS if words in text]
        assert post["privacy_tier"] == "intimate"
        assert "[[frag-a]]" in post.content
        assert "[[frag-b]]" in post.content
        assert REFLECTION_PROMPT in post.content

        pointer = post["saved_from"]["intimate_body_pointer"]
        assert pointer == f"10-Liminal/Compost/intimate-stubs/{note.name}"
        stub = frontmatter.load(str(tmp_path / pointer))
        assert stub["privacy_tier"] == "intimate"
        assert all(words in stub.content for words in self._WORDS)

    @pytest.mark.parametrize("tier", ["open", "unclassified", "personal"])
    def test_a_lower_tier_is_written_whole_and_leaves_no_stub(
        self, tmp_path: Path, tier: str
    ) -> None:
        """Only ``intimate`` is diverted; the common path is unchanged."""
        note = ParadoxDetector().create_paradox_note(self._paradox(tier), tmp_path)
        post = frontmatter.load(str(note))

        assert all(words in post.content for words in self._WORDS)
        assert post["privacy_tier"] == tier
        assert "saved_from" not in post.metadata
        assert not (tmp_path / "10-Liminal" / "Compost").exists()

    def test_a_failed_stub_leaves_no_note_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stub is written first, so no note can point at a missing one."""

        def _full_disk(*_args: object) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("creek.generate.paradox.atomic_write_text", _full_disk)

        with pytest.raises(OSError, match="No space left"):
            ParadoxDetector().create_paradox_note(self._paradox("intimate"), tmp_path)

        assert not list((tmp_path / "10-Liminal" / "Paradoxes").glob("*.md"))


def test_recorded_pairs_lists_each_note_pair_sorted(tmp_path: Path) -> None:
    """The lint check's reader: one sorted pair per distinct recorded pair."""
    detector = ParadoxDetector()
    for ids in (["b", "a"], ["c", "d"]):
        detector.create_paradox_note(
            Paradox(fragment_ids=ids, tension="t", detected_date=date(2026, 1, 1)),
            tmp_path,
        )

    assert recorded_paradox_pairs(tmp_path) == [("a", "b"), ("c", "d")]
