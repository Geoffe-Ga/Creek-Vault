"""The model's half of the decisions and paradox reports (#2160).

The decision title keywords, the frequency/confidence pattern, the fixed
confidences and the four paradox label rules are deleted (epic #2155). These
tests pin what replaced them, :mod:`creek.generate.liminal_judge`, with a fake
provider standing in for the network call only.
"""

from __future__ import annotations

import pytest

from creek.config import CreekConfig
from creek.generate.liminal_judge import (
    DECISION_BATCH,
    LIMINAL_JUDGMENT_FAILED_REASON,
    LIMINAL_MODEL_UNAVAILABLE_REASON,
    PAIR_BATCH,
    LiminalJudge,
    LiminalJudgmentRefusedError,
    Passage,
    liminal_judge_from_config,
)
from creek.link.cluster_names import NamingRoute
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from tests.generate.voice_model import (
    FakeVoiceModel,
    install_configured_model,
    liminal_judge,
)


def _passage(
    frag_id: str, body: str, tier: PrivacyTier = PrivacyTier.PERSONAL
) -> Passage:
    """One candidate passage."""
    return Passage(
        fragment=Fragment(
            id=frag_id,
            title=frag_id,
            source=FragmentSource(platform=SourcePlatform.JOURNAL),
            privacy_tier=tier,
        ),
        body=body,
    )


def _deciding(note: str) -> str | None:
    """Decide wherever the note says DECIDE."""
    return "Whether to move cities." if "DECIDE" in note else None


def _refusal(
    judge: LiminalJudge, passages: list[Passage]
) -> LiminalJudgmentRefusedError:
    """Return the refusal judging *passages* raises."""
    with pytest.raises(LiminalJudgmentRefusedError) as caught:
        judge.decisions(passages)
    return caught.value


# ---- Decisions ----


def test_only_the_models_yeses_are_decisions_with_its_reason() -> None:
    """A note is a decision only where the model says so, in its words."""
    model = FakeVoiceModel(decide=_deciding)
    passages = [_passage("a", "I must DECIDE now."), _passage("b", "A walk.")]

    verdicts = liminal_judge(model).decisions(passages)

    assert [(v.fragment_ids, v.reason, v.model) for v in verdicts] == [
        (("a",), "Whether to move cities.", "fake-voice")
    ]
    assert "Note 1\nTitle: a\nI must DECIDE now." in model.decision_prompts[0]


def test_decisions_are_asked_in_batches() -> None:
    """More passages than one batch holds are asked in several calls."""
    model = FakeVoiceModel(decide=_deciding)
    passages = [
        _passage(f"f{i:02d}", f"Body {i} DECIDE") for i in range(DECISION_BATCH + 1)
    ]

    verdicts = liminal_judge(model).decisions(passages)

    assert len(model.decision_prompts) == 2
    assert len(verdicts) == DECISION_BATCH + 1


def test_nothing_to_judge_asks_nothing() -> None:
    """No passage, no call, and no refusal."""
    model = FakeVoiceModel()

    assert liminal_judge(model).decisions([]) == []
    assert liminal_judge(model).contradictions([]) == []
    assert model.prompts == []


@pytest.mark.parametrize(
    "answer",
    [
        "no json",
        '{"verdicts": "yes"}',
        '{"verdicts": [{"note": 1, "kind": "yes", "reason": ""}]}',
        '{"verdicts": [{"note": 1, "kind": "deciding"}, {"note": 1, "kind": "other"}]}',
        '{"verdicts": [{"note": 2, "kind": "deciding"}]}',
        '{"verdicts": []}',
        '{"verdicts": [["note", 1]]}',
        '{"verdicts": [{"note": true, "kind": "deciding"}]}',
    ],
)
def test_an_unusable_answer_refuses(answer: str) -> None:
    """A malformed, partial or repeated answer is a failed judgment, not a no."""
    refusal = _refusal(
        liminal_judge(FakeVoiceModel(answer=answer)), [_passage("a", "Body.")]
    )

    assert not refusal.unavailable
    assert refusal.reason == LIMINAL_JUDGMENT_FAILED_REASON


def test_a_reason_is_folded_to_one_line_and_a_non_string_reads_empty() -> None:
    """Reasons are one clean line; a missing one is empty, not a crash."""
    answer = (
        '{"verdicts": [{"note": 1, "kind": "deciding", "reason": "Two\\n  lines"},'
        ' {"note": 2, "kind": "deciding", "reason": 7}]}'
    )
    verdicts = liminal_judge(FakeVoiceModel(answer=answer)).decisions(
        [_passage("a", "x"), _passage("b", "y")]
    )

    assert [v.reason for v in verdicts] == ["Two lines", ""]


def test_a_failed_call_refuses() -> None:
    """A provider error is a failed judgment."""
    refusal = _refusal(
        liminal_judge(FakeVoiceModel(error=RuntimeError("down"))), [_passage("a", "x")]
    )

    assert not refusal.unavailable


def test_no_route_refuses_as_unavailable() -> None:
    """A judge with no route guesses nothing."""
    refusal = _refusal(LiminalJudge.of(), [_passage("a", "x")])

    assert refusal.unavailable
    assert refusal.reason == LIMINAL_MODEL_UNAVAILABLE_REASON


def test_an_intimate_passage_never_reaches_a_cloud_route() -> None:
    """It is left out and counted; the rest are asked."""
    model = FakeVoiceModel(decide=_deciding)
    judge = liminal_judge(model, provider_name="anthropic")
    passages = [
        _passage("a", "DECIDE open"),
        _passage("b", "SECRET DECIDE", tier=PrivacyTier.INTIMATE),
    ]

    verdicts = judge.decisions(passages)

    assert [v.fragment_ids for v in verdicts] == [("a",)]
    assert judge.unseen == 1
    assert all("SECRET" not in prompt for prompt in model.prompts)


def test_only_unseeable_passages_refuse_as_unavailable() -> None:
    """When no route may see any candidate, nothing is asked."""
    model = FakeVoiceModel()
    judge = liminal_judge(model, provider_name="anthropic")

    refusal = _refusal(judge, [_passage("b", "x", tier=PrivacyTier.INTIMATE)])

    assert refusal.unavailable
    assert model.prompts == []


def test_each_passage_goes_to_the_first_route_that_may_see_it() -> None:
    """A local route takes the INTIMATE passage the cloud route may not see."""
    cloud, local = FakeVoiceModel(decide=_deciding), FakeVoiceModel(decide=_deciding)
    judge = LiminalJudge.of(
        NamingRoute(provider=cloud, provider_name="anthropic"),
        NamingRoute(provider=local, provider_name="ollama"),
    )

    verdicts = judge.decisions(
        [_passage("a", "DECIDE"), _passage("b", "DECIDE", tier=PrivacyTier.INTIMATE)]
    )

    assert sorted(v.fragment_ids for v in verdicts) == [("a",), ("b",)]
    assert len(cloud.prompts) == len(local.prompts) == 1
    assert "Note 1\nTitle: b\nDECIDE" in local.prompts[0]


def test_the_configured_routes_are_the_vaults_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no configured model the judge refuses; with one it asks it."""
    assert _refusal(
        liminal_judge_from_config(CreekConfig()), [_passage("a", "x")]
    ).unavailable

    model = FakeVoiceModel(decide=_deciding)
    install_configured_model(monkeypatch, model)

    verdicts = liminal_judge_from_config(CreekConfig()).decisions(
        [_passage("a", "DECIDE")]
    )

    assert [v.fragment_ids for v in verdicts] == [("a",)]


# ---- Contradictions ----


def _tension(first: str, second: str) -> str | None:
    """Contradict where one passage affirms and the other denies."""
    if "YES" in first and "NO" in second:
        return "Holds and denies the same thing."
    return None


def test_only_the_models_contradictions_are_paradoxes() -> None:
    """A pair is a paradox only where the model says so, in its words."""
    model = FakeVoiceModel(contradict=_tension)
    pairs = [
        (_passage("a", "YES it is"), _passage("b", "NO it is not")),
        (_passage("c", "YES"), _passage("d", "also YES")),
    ]

    verdicts = liminal_judge(model).contradictions(pairs)

    assert [(v.fragment_ids, v.reason) for v in verdicts] == [
        (("a", "b"), "Holds and denies the same thing.")
    ]
    assert "Passage A: YES it is\nPassage B: NO it is not" in model.prompts[0]


def test_pairs_are_asked_in_batches_and_need_one_route_for_both() -> None:
    """A pair with an INTIMATE member skips a cloud route entirely."""
    model = FakeVoiceModel(contradict=_tension)
    judge = liminal_judge(model, provider_name="anthropic")
    pairs = [
        (_passage(f"a{i}", "YES"), _passage(f"b{i}", "NO"))
        for i in range(PAIR_BATCH + 1)
    ]
    pairs.append((_passage("x", "YES"), _passage("y", "NO", tier=PrivacyTier.INTIMATE)))

    verdicts = judge.contradictions(pairs)

    assert len(verdicts) == PAIR_BATCH + 1
    assert len(model.contradiction_prompts) == 2
    assert judge.unseen == 1
