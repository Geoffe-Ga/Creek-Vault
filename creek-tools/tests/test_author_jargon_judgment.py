"""The desk's unglossed-jargon check is judged by the model (#2162).

Epic #2155: model or nothing. ``creek.generate.jargon`` used to call a bespoke
term glossed when an em-dash, a parenthesis, a ``which is`` clause or one of
its seed words sat within ninety characters of its first mention, and
unglossed otherwise. That window is not a gloss: "Ultraviolet (2019)" is not
an explanation, and a gloss two sentences later is one. The detector and its
tests are deleted. The check now asks
:meth:`creek.generate.liminal_judge.LiminalJudge.unglossed` about every
registered term, on the paradox check's routes, per-tier admission and
strict-JSON verdicts. With no model it reports the check "not run" beside the
draft; it never passes or fails the draft on its words.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from creek.author.checks import (
    JARGON_JUDGMENT_FAILED_REASON,
    JARGON_MODEL_UNAVAILABLE_REASON,
)
from creek.author.models import (
    EvidenceBundle,
    EvidenceClaim,
    ReflectionResult,
    UnjudgedCheck,
)
from creek.author.reflection import ReflectionNode
from creek.generate.liminal_judge import GLOSS_TERM_BATCH, LiminalJudgmentRefusedError
from creek.generate.ontology_glossary import iter_ontology_terms
from creek.models import PrivacyTier
from tests.generate.voice_model import (
    FakeVoiceModel,
    install_configured_model,
    liminal_judge,
)
from tests.helpers import write_raw_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

_NOTES = "01-Fragments/Notes"
_MISSING = "A newcomer is not told what Ultraviolet means."
_UNAVAILABLE = UnjudgedCheck(
    dimension="unglossed_jargon", reason=JARGON_MODEL_UNAVAILABLE_REASON
)
_FAILED = UnjudgedCheck(
    dimension="unglossed_jargon", reason=JARGON_JUDGMENT_FAILED_REASON
)
_BODY = "The whole arc climbs toward Ultraviolet and then settles."


@pytest.fixture(autouse=True)
def _isolate_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear any leaked ``CREEK_CONFIG`` so tests use the vault's defaults."""
    monkeypatch.delenv("CREEK_CONFIG", raising=False)


def _seed(vault: Path, tier: str | None = "open") -> None:
    """Write the cited fragment at *tier*."""
    write_raw_fragment_file(vault, _NOTES, "frag-a", "Note frag-a", privacy_tier=tier)


def _evidence() -> EvidenceBundle:
    """Grounded evidence citing ``frag-a``, with no paradox to judge."""
    return EvidenceBundle(
        claims=[EvidenceClaim(claim="a claim", source_fragments=["frag-a"])]
    )


def _ultraviolet_unglossed(_draft: str, term: str) -> str | None:
    """A model that says only Ultraviolet goes unglossed."""
    return _MISSING if term.startswith("Ultraviolet") else None


def _review(vault: Path | None, body: str = _BODY) -> ReflectionResult:
    """Review *body* with the default node."""
    return ReflectionNode().review(body, _evidence(), vault=vault)


def test_a_model_yes_flags_the_term_in_its_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model's "unglossed" is a MID finding naming the term and its reason."""
    _seed(tmp_path)
    model = FakeVoiceModel(gloss=_ultraviolet_unglossed)
    install_configured_model(monkeypatch, model)

    result = _review(tmp_path)

    assert result.decision == "REVISE"
    assert result.unjudged == []
    [finding] = result.findings
    assert finding.dimension == "unglossed_jargon"
    assert finding.severity == "MID"
    assert "'Ultraviolet'" in finding.message
    assert finding.message.endswith(_MISSING)


def test_every_registered_term_is_asked_with_the_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No surface-form pre-filter decides which terms the model sees."""
    _seed(tmp_path)
    model = FakeVoiceModel()
    install_configured_model(monkeypatch, model)

    _review(tmp_path)

    [prompt] = model.glossing_prompts
    assert _BODY in prompt
    terms = iter_ontology_terms()
    assert prompt.count("\nTerm ") == len(terms)
    for term in terms:
        assert term.label in prompt
        assert term.gloss_seed in prompt


def test_a_model_no_passes_whatever_the_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Glossed per the model, with no em-dash or seed word nearby: no finding."""
    _seed(tmp_path)
    install_configured_model(monkeypatch, FakeVoiceModel())

    result = _review(tmp_path)

    assert result.decision == "PASS"
    assert result.findings == []
    assert result.unjudged == []


def test_no_model_reports_the_check_not_run_and_never_falls_back(
    tmp_path: Path,
) -> None:
    """No route: an unglossed term neither fails nor passes on its words."""
    _seed(tmp_path)

    result = _review(tmp_path)

    assert result.decision == "PASS"
    assert result.findings == []
    assert result.unjudged == [_UNAVAILABLE]


def test_no_vault_reports_the_check_not_run() -> None:
    """Without a vault there is no model routing to ask."""
    result = _review(None)

    assert result.findings == []
    assert result.unjudged == [_UNAVAILABLE]


@pytest.mark.parametrize(
    "answer",
    [
        "not json at all",
        '{"verdicts": []}',
        '{"verdicts": [{"term": 1}]}',
        '{"verdicts": [{"term": 1, "unglossed": "yes", "reason": ""}]}',
    ],
)
def test_a_malformed_answer_is_a_refusal_never_a_no(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """An answer that is not the strict JSON asked for judges nothing."""
    _seed(tmp_path)
    install_configured_model(monkeypatch, FakeVoiceModel(answer=answer))

    result = _review(tmp_path)

    assert result.findings == []
    assert result.unjudged == [_FAILED]


def test_a_failed_call_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider error leaves the check not run, not passed."""
    _seed(tmp_path)
    install_configured_model(monkeypatch, FakeVoiceModel(error=RuntimeError("down")))

    result = _review(tmp_path)

    assert result.findings == []
    assert result.unjudged == [_FAILED]


@pytest.mark.parametrize("tier", ["privat", "intimate"], ids=["unreadable", "intimate"])
def test_a_draft_standing_on_intimate_text_never_reaches_a_cloud_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str | None
) -> None:
    """The draft carries its cited text, so a cloud route must admit its tier."""
    _seed(tmp_path, tier)
    model = FakeVoiceModel(gloss=_ultraviolet_unglossed)
    install_configured_model(monkeypatch, model, provider_name="anthropic")

    result = _review(tmp_path)

    assert model.glossing_prompts == []
    assert result.unjudged == [_UNAVAILABLE]


def test_an_open_draft_may_reach_a_cloud_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The negative half: an open draft is judged off-device."""
    _seed(tmp_path)
    model = FakeVoiceModel(gloss=_ultraviolet_unglossed)
    install_configured_model(monkeypatch, model, provider_name="anthropic")

    result = _review(tmp_path)

    assert result.unjudged == []
    assert len(result.findings) == 1


def test_one_judge_serves_both_model_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The routes are resolved once per review, not once per check."""
    _seed(tmp_path)
    calls: list[object] = []
    model = FakeVoiceModel()

    def route(_cfg: object, _admit: object) -> object:
        calls.append(_cfg)
        from creek.link.cluster_names import NamingRoute

        return NamingRoute(provider=model, provider_name="ollama")

    from creek.link import cluster_names

    monkeypatch.setattr(cluster_names, "_configured_route", route)

    _review(tmp_path)

    assert len(calls) == 1


def test_the_judge_batches_terms_and_maps_answers_back() -> None:
    """More terms than one prompt carries: every one judged, in order."""
    terms = iter_ontology_terms()
    many = [*terms, *terms][: GLOSS_TERM_BATCH + 2]
    model = FakeVoiceModel(
        gloss=lambda _d, t: "missing" if t.startswith(many[-1].label) else None
    )

    answer = liminal_judge(model).unglossed(
        "draft", many, frozenset({PrivacyTier.OPEN})
    )

    assert len(model.glossing_prompts) == 2
    assert answer.judged == frozenset(range(len(many)))
    assert len(many) - 1 in answer.unglossed


def test_the_judge_refuses_when_no_route_may_see_the_draft() -> None:
    """A draft on intimate text with only a cloud route is never sent."""
    model = FakeVoiceModel()

    with pytest.raises(LiminalJudgmentRefusedError) as raised:
        liminal_judge(model, provider_name="anthropic").unglossed(
            "draft", iter_ontology_terms(), frozenset({PrivacyTier.INTIMATE})
        )

    assert raised.value.unavailable is True
    assert model.prompts == []
