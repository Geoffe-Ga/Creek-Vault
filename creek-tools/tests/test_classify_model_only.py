"""An ``llm`` classification pass is model-only (#2156, epic #2155).

Owner decision, 2026-11-25: "I'd rather fail than pass on keywords and
rules." Every assertion here is about what an ``llm`` pass may write when the
model did not, or could not, produce the verdict:

* every eligible fragment goes to the model — the rule classifier's keyword
  confidence no longer short-circuits the call;
* a failed call leaves the fragment's previous classification untouched (and
  an unclassified fragment unclassified), counts it as failed, and never
  writes a rules verdict or a ``rules`` stamp;
* the privacy-tier gate is not a model judgment and keeps escalating on its
  own triggers, whether one call failed or the whole pass refused.

The model is faked at the engine's classifier seam, so every outcome is
deterministic.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import frontmatter
import pytest

from creek.classify import classify_engine
from creek.classify.classify_engine import (
    ClassifyOutcome,
    ClassifySummary,
    LLMProviderUnavailableError,
    run_classify,
)
from creek.classify.constants import (
    CLASSIFICATION_METHOD_KEY,
    CLASSIFICATION_PROVIDER_KEY,
)
from creek.classify.llm.orchestrator import LLMClassificationResult
from creek.config import CreekConfig, LLMConfig, LLMRoutingConfig
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    PrivacyTier,
    SourcePlatform,
)
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

_CONFIDENT_BODY: Final[str] = (
    "Power dominance control conquest force aggression bold rage warrior"
)
"""A body the rule classifier scores above any floor (F3 keywords only)."""

_RECOVERY_BODY: Final[str] = (
    "ninety days of sobriety today and the walk home felt shorter, "
    "my relapse last spring is still close enough to touch"
)
"""Prose the privacy heuristic reads as intimate on its own regex triggers."""

_MODEL_FREQUENCY: Final[Frequency] = Frequency.F7
"""What the fake model answers, deliberately not what the keywords say (F3)."""


class _Calls:
    """Records every fragment id the fake model was shown."""

    seen: list[str]

    def __init__(self) -> None:
        self.seen = []


def _answering(calls: _Calls) -> type:
    """Return a classifier class whose calls all succeed with F7.

    Args:
        calls: Where each call's fragment id is recorded.

    Returns:
        A stand-in for :class:`~creek.classify.llm.orchestrator.LLMClassifier`.
    """

    class _Answering:
        def __init__(self, config: LLMConfig, **_: object) -> None:
            self.config = config

        @property
        def available(self) -> bool:
            return True

        def classify_with_reasoning(
            self, fragment: Fragment, content: str
        ) -> LLMClassificationResult:
            del content
            calls.seen.append(fragment.id)
            answered = fragment.model_copy(
                update={
                    "frequency": fragment.frequency.model_copy(
                        update={"primary": _MODEL_FREQUENCY}
                    )
                }
            )
            return LLMClassificationResult(fragment=answered, reasoning="model")

    return _Answering


def _failing(calls: _Calls) -> type:
    """Return a classifier class that is reachable but whose every call fails.

    Args:
        calls: Where each call's fragment id is recorded.

    Returns:
        A stand-in whose calls return ``succeeded=False``.
    """

    class _Failing:
        def __init__(self, config: LLMConfig, **_: object) -> None:
            self.config = config

        @property
        def available(self) -> bool:
            return True

        def classify_with_reasoning(
            self, fragment: Fragment, content: str
        ) -> LLMClassificationResult:
            del content
            calls.seen.append(fragment.id)
            return LLMClassificationResult(
                fragment=fragment, reasoning="", succeeded=False
            )

    return _Failing


class _Unreachable:
    """A classifier whose provider fails its availability probe."""

    def __init__(self, config: LLMConfig, **_: object) -> None:
        self.config = config

    @property
    def available(self) -> bool:
        return False

    def classify_with_reasoning(
        self, fragment: Fragment, content: str
    ) -> LLMClassificationResult:  # pragma: no cover - must never be called
        del fragment, content
        msg = "an unreachable classifier was called"
        raise AssertionError(msg)


def _config(*, threshold: float = 0.0) -> CreekConfig:
    """A local-provider config whose rule-confidence floor every verdict clears.

    Args:
        threshold: ``classification.confidence_threshold``. ``0.0`` is the
            setting that used to make the rule classifier stand in for the
            model on every fragment; it must no longer matter to ``llm``.

    Returns:
        The config.
    """
    config = CreekConfig(
        llm=LLMRoutingConfig(
            default=LLMConfig(provider="ollama", model="qwen3:8b"),
            classification=LLMConfig(provider="ollama", model="qwen3:8b"),
        )
    )
    config.classification.confidence_threshold = threshold
    return config


def _seed(
    vault: Path,
    fragment_id: str,
    body: str,
    *,
    method: str | None = None,
    frequency: Frequency = Frequency.UNCLASSIFIED,
) -> Path:
    """Write one fragment and return its path.

    Args:
        vault: Vault root.
        fragment_id: The fragment's id.
        body: Its markdown body.
        method: A prior ``classification_method`` stamp, or ``None``.
        frequency: The primary frequency already on disk.

    Returns:
        The fragment file.
    """
    fragment = Fragment(
        id=fragment_id,
        title=fragment_id,
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    fragment = fragment.model_copy(
        update={
            "frequency": fragment.frequency.model_copy(update={"primary": frequency})
        }
    )
    return write_fragment_file(vault=vault, fragment=fragment, body=body, method=method)


def _meta(path: Path) -> dict[str, object]:
    """Return *path*'s frontmatter."""
    return dict(frontmatter.load(path).metadata)


def _frequency(path: Path) -> object:
    """Return the primary frequency recorded in *path*'s frontmatter."""
    recorded = _meta(path)["frequency"]
    assert isinstance(recorded, dict)
    return recorded["primary"]


# --------------------------------------------------------------------------- #
# Every eligible fragment goes to the model
# --------------------------------------------------------------------------- #


def test_a_rule_confident_fragment_still_goes_to_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keyword confidence above the floor no longer stands in for the model."""
    calls = _Calls()
    monkeypatch.setattr(classify_engine, "LLMClassifier", _answering(calls))
    md = _seed(tmp_path, "frag-00000confid1", _CONFIDENT_BODY)

    summary = run_classify(
        vault_path=tmp_path, config=_config(), method="llm", force=False
    )

    assert calls.seen == ["frag-00000confid1"]
    assert summary.classified == 1
    assert summary.llm_call_failed == 0
    assert _meta(md)[CLASSIFICATION_METHOD_KEY] == "llm"
    assert _frequency(md) == _MODEL_FREQUENCY.value


def test_the_model_is_not_handed_the_rule_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fragment the model classifies is the one on disk, not a rules pass's.

    Before #2156 the model was given the rule classifier's verdict to override,
    so every axis it was silent about was written with the keyword answer under
    an ``llm`` stamp.
    """
    shown: list[Frequency] = []

    class _Recording:
        def __init__(self, config: LLMConfig, **_: object) -> None:
            self.config = config

        @property
        def available(self) -> bool:
            return True

        def classify_with_reasoning(
            self, fragment: Fragment, content: str
        ) -> LLMClassificationResult:
            del content
            shown.append(fragment.frequency.primary)
            return LLMClassificationResult(fragment=fragment, reasoning="")

    monkeypatch.setattr(classify_engine, "LLMClassifier", _Recording)
    md = _seed(tmp_path, "frag-00000silent1", _CONFIDENT_BODY)

    run_classify(vault_path=tmp_path, config=_config(), method="llm", force=False)

    assert shown == [Frequency.UNCLASSIFIED]
    assert _frequency(md) == Frequency.UNCLASSIFIED.value


def test_rules_sufficed_and_its_counter_are_gone() -> None:
    """No outcome or summary field can say "the rules stood in for the model"."""
    assert {outcome.name for outcome in ClassifyOutcome} == {
        "CLASSIFIED",
        "LLM_FAILED",
    }
    assert "skipped_high_confidence" not in ClassifySummary.__dataclass_fields__


# --------------------------------------------------------------------------- #
# A failed call writes no verdict
# --------------------------------------------------------------------------- #


def test_a_failed_call_leaves_an_unclassified_fragment_unclassified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No rules verdict, no ``rules`` stamp, no provider stamp; counted failed."""
    calls = _Calls()
    monkeypatch.setattr(classify_engine, "LLMClassifier", _failing(calls))
    md = _seed(tmp_path, "frag-00000failed1", _CONFIDENT_BODY)

    summary = run_classify(
        vault_path=tmp_path, config=_config(), method="llm", force=False
    )

    assert calls.seen == ["frag-00000failed1"]
    assert summary.total == 1
    assert summary.classified == 0
    assert summary.llm_call_failed == 1
    meta = _meta(md)
    assert CLASSIFICATION_METHOD_KEY not in meta
    assert CLASSIFICATION_PROVIDER_KEY not in meta
    assert _frequency(md) == Frequency.UNCLASSIFIED.value


def test_a_failed_call_leaves_a_previous_classification_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fragment a previous pass classified keeps that verdict and its stamp."""
    calls = _Calls()
    monkeypatch.setattr(classify_engine, "LLMClassifier", _failing(calls))
    md = _seed(
        tmp_path,
        "frag-00000prior01",
        _CONFIDENT_BODY,
        method="rules",
        frequency=Frequency.F5,
    )
    before = _meta(md)

    summary = run_classify(
        vault_path=tmp_path, config=_config(), method="llm", force=False
    )

    assert summary.llm_call_failed == 1
    assert summary.classified == 0
    after = _meta(md)
    assert after[CLASSIFICATION_METHOD_KEY] == "rules"
    assert _frequency(md) == Frequency.F5.value
    assert after.get("classified_at") == before.get("classified_at")


def test_a_failed_call_still_tiers_an_intimate_fragment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The privacy gate is not a model judgment: it still escalates on failure."""
    calls = _Calls()
    monkeypatch.setattr(classify_engine, "LLMClassifier", _failing(calls))
    md = _seed(tmp_path, "frag-00000recov01", _RECOVERY_BODY)
    assert _meta(md)["privacy_tier"] == PrivacyTier.UNCLASSIFIED.value

    summary = run_classify(
        vault_path=tmp_path, config=_config(), method="llm", force=False
    )

    assert summary.llm_call_failed == 1
    assert summary.privacy_tiers_assigned == 1
    meta = _meta(md)
    assert meta["privacy_tier"] == PrivacyTier.INTIMATE.value
    assert CLASSIFICATION_METHOD_KEY not in meta


# --------------------------------------------------------------------------- #
# A refused pass still runs the privacy gate
# --------------------------------------------------------------------------- #


def test_a_refused_pass_still_tiers_an_intimate_fragment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No model at all: the pass refuses, classifies nothing, and still tiers.

    Before #2156 a managed vault ran ``rules`` here, and that pass is what
    gave an untiered fragment its tier. With the fallback gone, the refusal
    itself must keep the escalate-only gate running, or recovery prose would
    sit at ``unclassified`` — readable at a ``personal`` ceiling — for as long
    as the vault has no model.
    """
    monkeypatch.setattr(classify_engine, "LLMClassifier", _Unreachable)
    recovery = _seed(tmp_path, "frag-00000recov02", _RECOVERY_BODY)
    confident = _seed(tmp_path, "frag-00000confid2", _CONFIDENT_BODY)

    with pytest.raises(LLMProviderUnavailableError):
        run_classify(vault_path=tmp_path, config=_config(), method="llm", force=False)

    assert _meta(recovery)["privacy_tier"] == PrivacyTier.INTIMATE.value
    for md in (recovery, confident):
        meta = _meta(md)
        assert CLASSIFICATION_METHOD_KEY not in meta
        assert _frequency(md) == Frequency.UNCLASSIFIED.value


def test_a_refused_pass_never_lowers_a_recorded_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal's tier pass is the ordinary escalate-only one, nothing more."""
    monkeypatch.setattr(classify_engine, "LLMClassifier", _Unreachable)
    md = write_fragment_file(
        vault=tmp_path,
        fragment=Fragment(
            id="frag-00000tiered1",
            title="tiered",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            privacy_tier=PrivacyTier.INTIMATE,
        ),
        body=_CONFIDENT_BODY,
    )
    before = md.read_bytes()

    with pytest.raises(LLMProviderUnavailableError):
        run_classify(vault_path=tmp_path, config=_config(), method="llm", force=False)

    assert md.read_bytes() == before


def test_the_refusal_tier_pass_logs_a_count_never_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreadable fragment fails the tier pass quietly: a count, no path."""
    monkeypatch.setattr(classify_engine, "LLMClassifier", _Unreachable)
    recovery = _seed(tmp_path, "frag-00000recov03", _RECOVERY_BODY)
    broken = tmp_path / "01-Fragments" / "Notes" / "broken.md"
    broken.write_text("---\n: : not yaml [\n---\nbody\n", encoding="utf-8")
    caplog.set_level("WARNING", logger=classify_engine.__name__)

    with pytest.raises(LLMProviderUnavailableError):
        run_classify(vault_path=tmp_path, config=_config(), method="llm", force=False)

    assert _meta(recovery)["privacy_tier"] == PrivacyTier.INTIMATE.value
    messages = [
        r.getMessage() for r in caplog.records if r.name == classify_engine.__name__
    ]
    assert "classify refusal's tier pass failed on 1 fragment(s)" in messages
    assert all(str(tmp_path) not in message for message in messages)


def test_tier_without_classifying_tolerates_a_vault_with_no_fragments(
    tmp_path: Path,
) -> None:
    """A refused pass over an empty vault writes nothing and raises nothing."""
    classify_engine.tier_without_classifying(vault_path=tmp_path, force=False)

    assert not (tmp_path / "01-Fragments").exists()


def test_tier_without_classifying_tiers_only_the_named_scope(tmp_path: Path) -> None:
    """A scoped refusal tiers the fragments it names and opens no other."""
    named = _seed(tmp_path, "frag-00000recov04", _RECOVERY_BODY)
    other = _seed(tmp_path, "frag-00000recov05", _RECOVERY_BODY)

    classify_engine.tier_without_classifying(
        vault_path=tmp_path, force=False, fragment_ids=["frag-00000recov04"]
    )

    assert _meta(named)["privacy_tier"] == PrivacyTier.INTIMATE.value
    assert _meta(other)["privacy_tier"] == PrivacyTier.UNCLASSIFIED.value
