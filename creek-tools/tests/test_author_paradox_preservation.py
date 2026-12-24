"""The desk's paradox-preservation check is judged by the model (#2250).

Epic #2155: model or nothing. ``creek.author.checks`` used to call a paradox
preserved when the draft carried a contrast word (``but``, ``yet``,
``however`` ...) and shared a four-letter word with the paradox's
description, or used every such word. That list and the overlap test are
deleted, and so are the three ``tests/test_reflection.py`` tests that pinned
only them: a stray "but" is not a kept tension. The check now asks
:meth:`creek.generate.liminal_judge.LiminalJudge.flattened`, on the paradox
report's routes, per-tier admission and strict-JSON verdicts, with the same
provider admission test the ontology agent uses (#2235). With no model it
reports the check unjudged; it never passes or fails the draft on words.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from creek.author.checks import (
    PRESERVATION_JUDGMENT_FAILED_REASON,
    PRESERVATION_MODEL_UNAVAILABLE_REASON,
)
from creek.author.conductor import Conductor, build_default_conductor
from creek.author.models import (
    AuthoredDraft,
    EvidenceBundle,
    EvidenceClaim,
    OntologyAnalysis,
    OntologyParadox,
    ReflectionResult,
    UnjudgedCheck,
    unjudged_warnings,
)
from creek.author.reflection import ReflectionNode
from creek.author.voice import VoiceAgent
from creek.cli import _emit_author_result
from creek.compile.provenance import ProvenanceEntry
from creek.generate.liminal_judge import (
    TENSION_BATCH,
    LiminalJudgmentRefusedError,
    Tension,
)
from creek.link import cluster_names
from creek.models import PrivacyTier
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.author import _draft_response
from tests.generate.voice_model import (
    FakeVoiceModel,
    install_configured_model,
    liminal_judge,
)
from tests.helpers import write_raw_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

    from creek.classify.llm.base import LLMProvider

_NOTES = "01-Fragments/Notes"
_DESCRIPTION = "Solitude nourishes while crowds drain."
_LEFT_OUT = "The draft leaves out that crowds drain."
_UNAVAILABLE = UnjudgedCheck(
    dimension="paradox_preservation", reason=PRESERVATION_MODEL_UNAVAILABLE_REASON
)
_FAILED = UnjudgedCheck(
    dimension="paradox_preservation", reason=PRESERVATION_JUDGMENT_FAILED_REASON
)

_REAL_CONFIGURED_ROUTE = cluster_names._configured_route
"""The route builder, captured before the suite-wide fixture stubs it out."""


@pytest.fixture(autouse=True)
def _isolate_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear any leaked ``CREEK_CONFIG`` so tests use the vault's defaults."""
    monkeypatch.delenv("CREEK_CONFIG", raising=False)


def _seed(vault: Path, tiers: dict[str, str | None] | None = None) -> None:
    """Write the cited and paradox fragments, each at its given tier."""
    chosen = tiers or {"frag-a": "open", "frag-b": "open"}
    for frag_id, tier in chosen.items():
        write_raw_fragment_file(
            vault, _NOTES, frag_id, f"Note {frag_id}", privacy_tier=tier
        )


def _evidence(*paradoxes: OntologyParadox) -> EvidenceBundle:
    """Grounded evidence citing ``frag-a``, carrying *paradoxes*."""
    return EvidenceBundle(
        claims=[EvidenceClaim(claim="a claim", source_fragments=["frag-a"])],
        ontology=OntologyAnalysis(paradoxes=paradoxes),
    )


def _paradox(description: str = _DESCRIPTION) -> OntologyParadox:
    """A model-found paradox between ``frag-a`` and ``frag-b``."""
    return OntologyParadox(fragment_ids=("frag-a", "frag-b"), description=description)


def _paradox_unjudged(result: ReflectionResult) -> list[UnjudgedCheck]:
    """The paradox check's unjudged entries; the jargon check (#2162) has its own."""
    return [c for c in result.unjudged if c.dimension == "paradox_preservation"]


def _flatten_all(_draft: str, _tension: str) -> str | None:
    """A model that says the draft flattened every tension."""
    return _LEFT_OUT


def _review(
    vault: Path | None, evidence: EvidenceBundle, body: str = "Solitude feeds me."
) -> ReflectionResult:
    """Review *body* against *evidence* with the default node."""
    return ReflectionNode().review(body, evidence, vault=vault)


def test_a_model_yes_flags_the_flattened_paradox_in_its_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model's "flattened" is a MID finding carrying its reason."""
    _seed(tmp_path)
    model = FakeVoiceModel(flatten=_flatten_all)
    install_configured_model(monkeypatch, model)

    result = _review(tmp_path, _evidence(_paradox()))

    assert result.decision == "REVISE"
    assert _paradox_unjudged(result) == []
    [finding] = result.findings
    assert finding.dimension == "paradox_preservation"
    assert finding.severity == "MID"
    assert _DESCRIPTION in finding.message
    assert finding.message.endswith(_LEFT_OUT)
    [prompt] = model.preservation_prompts
    assert "Solitude feeds me." in prompt
    assert f"Tension 1\n{_DESCRIPTION}" in prompt


def test_a_model_no_raises_no_finding_whatever_the_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No contrast word and no shared word: the model's "kept" still passes."""
    _seed(tmp_path)
    model = FakeVoiceModel()
    install_configured_model(monkeypatch, model)

    result = _review(tmp_path, _evidence(_paradox()), body="Alone, I am fed.")

    assert result.decision == "PASS"
    assert result.findings == []
    assert _paradox_unjudged(result) == []
    assert len(model.preservation_prompts) == 1


def test_no_model_reports_the_check_unjudged_and_never_falls_back(
    tmp_path: Path,
) -> None:
    """No route: a one-sided body neither fails nor passes on its words."""
    _seed(tmp_path)

    result = _review(
        tmp_path,
        _evidence(_paradox()),
        body="Solitude is purely nourishing and good for everyone always.",
    )

    assert result.decision == "PASS"
    assert result.findings == []
    assert _paradox_unjudged(result) == [_UNAVAILABLE]


def test_no_vault_reports_the_check_unjudged() -> None:
    """Without a vault there is no model routing to ask."""
    result = _review(None, _evidence(_paradox()))

    assert _paradox_unjudged(result) == [_UNAVAILABLE]
    assert result.findings == []


@pytest.mark.parametrize(
    "answer",
    [
        "not json at all",
        '{"verdicts": []}',
        '{"verdicts": [{"tension": 1}]}',
        '{"verdicts": [{"tension": 2, "flattened": true, "reason": ""}]}',
        '{"verdicts": [{"tension": 1, "flattened": "yes", "reason": ""}]}',
    ],
)
def test_a_malformed_answer_is_a_refusal_never_a_no(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """An answer that is not the strict JSON asked for judges nothing."""
    _seed(tmp_path)
    install_configured_model(monkeypatch, FakeVoiceModel(answer=answer))

    result = _review(tmp_path, _evidence(_paradox()))

    assert result.findings == []
    assert _paradox_unjudged(result) == [_FAILED]


def test_a_failed_call_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider error leaves the check unjudged, not passed."""
    _seed(tmp_path)
    install_configured_model(monkeypatch, FakeVoiceModel(error=RuntimeError("down")))

    result = _review(tmp_path, _evidence(_paradox()))

    assert _paradox_unjudged(result) == [_FAILED]


def test_no_paradox_asks_nothing_and_reports_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing to judge: no model call, no unjudged entry."""
    _seed(tmp_path)
    model = FakeVoiceModel(flatten=_flatten_all)
    install_configured_model(monkeypatch, model)

    result = _review(tmp_path, _evidence())

    assert _paradox_unjudged(result) == []
    assert model.preservation_prompts == []


@pytest.mark.parametrize(
    "tiers",
    [
        {"frag-a": "privat", "frag-b": "open"},
        {"frag-a": "open", "frag-b": "intimate"},
        {"frag-a": "open"},
    ],
    ids=["unreadable-cited", "intimate-paradox-side", "missing-paradox-side"],
)
def test_a_draft_standing_on_intimate_text_never_reaches_a_cloud_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tiers: dict[str, str | None]
) -> None:
    """An unreadable tier, an intimate side or an unknown id fails closed."""
    _seed(tmp_path, tiers)
    model = FakeVoiceModel(flatten=_flatten_all)
    install_configured_model(monkeypatch, model, provider_name="anthropic")

    result = _review(tmp_path, _evidence(_paradox()))

    assert model.preservation_prompts == []
    assert _paradox_unjudged(result) == [_UNAVAILABLE]


def test_an_open_draft_may_reach_a_cloud_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The negative half: open text on every side is judged off-device."""
    _seed(tmp_path)
    model = FakeVoiceModel(flatten=_flatten_all)
    install_configured_model(monkeypatch, model, provider_name="anthropic")

    result = _review(tmp_path, _evidence(_paradox()))

    assert _paradox_unjudged(result) == []
    assert len(result.findings) == 1


def test_an_unreadable_note_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A note whose tier cannot be read may be one of them: intimate."""
    _seed(tmp_path)
    (tmp_path / _NOTES / "broken.md").write_text("---\n: [\n---\nx\n", "utf-8")
    model = FakeVoiceModel(flatten=_flatten_all)
    install_configured_model(monkeypatch, model, provider_name="anthropic")

    result = _review(tmp_path, _evidence(_paradox()))

    assert model.preservation_prompts == []
    assert _paradox_unjudged(result) == [_UNAVAILABLE]


def test_a_paradox_no_route_may_see_is_unjudged_beside_the_judged_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One cloud route: the open paradox is judged, the intimate one is not."""
    _seed(tmp_path, {"frag-a": "open", "frag-b": "open", "frag-c": "intimate"})
    model = FakeVoiceModel(flatten=_flatten_all)
    install_configured_model(monkeypatch, model, provider_name="anthropic")
    secret = OntologyParadox(fragment_ids=("frag-a", "frag-c"), description="Hidden.")

    result = _review(tmp_path, _evidence(_paradox(), secret))

    [finding] = result.findings
    assert _DESCRIPTION in finding.message
    assert _paradox_unjudged(result) == [_UNAVAILABLE]
    assert "Hidden." not in model.preservation_prompts[0]


def test_the_admit_test_gates_the_configured_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider the caller's admit test refuses is never asked."""
    _seed(tmp_path)
    model = FakeVoiceModel(flatten=_flatten_all)
    monkeypatch.setattr(cluster_names, "_configured_route", _REAL_CONFIGURED_ROUTE)
    monkeypatch.setattr(cluster_names, "build_provider", lambda _cfg: model)
    evidence = _evidence(_paradox())

    refused = ReflectionNode(admit=lambda _p: False).review(
        "x", evidence, vault=tmp_path
    )
    admitted = ReflectionNode(admit=lambda _p: True).review(
        "x", evidence, vault=tmp_path
    )

    assert _paradox_unjudged(refused) == [_UNAVAILABLE]
    assert _paradox_unjudged(admitted) == []
    assert len(admitted.findings) == 1


def test_the_admit_test_is_threaded_from_the_conductor() -> None:
    """The ontology agent's admit test is the reflection node's too."""

    def admit(_provider: LLMProvider) -> bool:
        return True

    conductor = build_default_conductor(max_rounds=1, paradox_admit=admit)

    assert isinstance(conductor.reflection, ReflectionNode)
    assert conductor.reflection.admit is admit


def test_the_conductor_carries_the_last_rounds_unjudged_checks(
    tmp_path: Path,
) -> None:
    """An unjudged check rides on the draft without moving its verdict."""

    class _Unjudged:
        def review(self, *_args: object, **_kwargs: object) -> ReflectionResult:
            return ReflectionResult(decision="PASS", unjudged=[_UNAVAILABLE])

    conductor = Conductor(
        specialists=[], voice=VoiceAgent(), reflection=_Unjudged(), max_rounds=2
    )

    draft = conductor.run(medium="research", query="q", vault=tmp_path)

    assert draft.verdict == "PASS"
    assert draft.rounds == 1
    assert draft.unjudged == [_UNAVAILABLE]


def _draft(*unjudged: UnjudgedCheck) -> AuthoredDraft:
    """A grounded draft carrying *unjudged*."""
    return AuthoredDraft(
        medium="research",
        query="q",
        body="A drafted paragraph.",
        provenance=[
            ProvenanceEntry(
                claim_id="claim-001",
                claim_excerpt="a claim",
                fragment_ids=["frag-a"],
                compiled_at=datetime(2026, 12, 2, tzinfo=UTC),
                compile_method="llm",
            )
        ],
        verdict="PASS",
        rounds=1,
        unjudged=list(unjudged),
    )


_WARNING = (
    "The paradox_preservation check was not run: "
    f"{PRESERVATION_MODEL_UNAVAILABLE_REASON}."
)


def test_an_unjudged_check_is_a_warning_naming_only_its_dimension() -> None:
    """One warning per unjudged check; none when every check ran."""
    assert unjudged_warnings(_draft(_UNAVAILABLE)) == [_WARNING]
    assert unjudged_warnings(_draft()) == []


def test_the_cli_prints_the_warning_and_the_body(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The CLI says the check was not run, and still prints the draft."""
    _emit_author_result(_draft(_UNAVAILABLE))
    out = " ".join(capsys.readouterr().out.split())

    assert _WARNING in out
    assert "A drafted paragraph." in out


def test_the_mcp_envelope_lists_the_warning() -> None:
    """``creek.author`` carries the warning in its ``warnings`` list."""
    judged = _draft_response(_draft(), tier_ceiling=TierCeiling.OPEN)
    unjudged = _draft_response(_draft(_UNAVAILABLE), tier_ceiling=TierCeiling.OPEN)

    assert judged["warnings"] == []
    assert unjudged["warnings"] == [_WARNING]


def test_the_judge_batches_tensions_and_maps_answers_back() -> None:
    """More tensions than one prompt carries: every one judged, in order."""
    open_tiers = frozenset({PrivacyTier.OPEN})
    tensions = [
        Tension(description=f"Tension number {i}.", tiers=open_tiers)
        for i in range(TENSION_BATCH + 2)
    ]
    model = FakeVoiceModel(
        flatten=lambda _d, t: "left out" if t.endswith("13.") else None
    )

    answer = liminal_judge(model).flattened("draft", tensions)

    assert len(model.preservation_prompts) == 2
    assert answer.judged == frozenset(range(TENSION_BATCH + 2))
    assert answer.flattened == {13: "left out"}


def test_the_judge_refuses_when_no_route_may_see_any_tension() -> None:
    """Every tension intimate, one cloud route: unavailable, nothing asked."""
    model = FakeVoiceModel()
    tension = Tension(description="d", tiers=frozenset({PrivacyTier.INTIMATE}))

    with pytest.raises(LiminalJudgmentRefusedError) as caught:
        liminal_judge(model, provider_name="anthropic").flattened("x", [tension])

    assert caught.value.unavailable is True
    assert model.preservation_prompts == []
