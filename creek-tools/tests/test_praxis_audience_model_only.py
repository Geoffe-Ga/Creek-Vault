"""Praxis and audience come from the model verdict only (#2158, epic #2155).

Owner decision, 2026-11-25: "I'd rather fail than pass on keywords and
rules." Before #2158 a regex signal table stamped ``praxis_potential:
explicit`` on any body with a checkbox or two first-person commitments, and a
weighted platform/tier/structure score stamped ``audience``. Both ran on every
classify pass and on ``creek process``, with or without a model.

These tests pin the replacement: the model's ``praxis`` section and its
``voice.audience`` axis are the only writers, and with no model both stay
unset. The model is a :class:`~tests.canned_model.CannedProvider`, so the real
prompt, parser and merges run and every verdict is fixed by the test.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import frontmatter
import pytest

from creek.classify.classify_engine import run_classify
from creek.classify.llm.orchestrator import LLMClassifier
from creek.classify.llm.prompts import CLASSIFICATION_PROMPT
from creek.config import (
    CreekConfig,
    LLMConfig,
    LLMRoutingConfig,
    VoiceAudienceWeightingConfig,
)
from creek.generate.ai_style.fingerprint import _audience_factor
from creek.ingest.base import IngestedFragment
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    PraxisPotential,
    PrivacyTier,
    SourcePlatform,
)
from creek.pipeline import Pipeline, PipelineResult
from tests.canned_model import CannedProvider, install_canned_provider
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

_SIGNAL_BODY: Final[str] = (
    "- [ ] buy milk\nFrom now on I call Sam on Sundays. I will keep it up.\n"
)
"""A body the deleted regex table scored ``explicit`` three times over."""

_ESSAY_BODY: Final[str] = "# On attention\n\n" + "A long deliberate essay. " * 80
"""A body the deleted audience score read as ``audience-facing``."""

_EXPLICIT: Final[str] = "praxis:\n  potential: explicit\n  type: habit\n"
_NONE: Final[str] = "praxis:\n  potential: none\n"


def _config() -> CreekConfig:
    """A local-provider config, so no cloud consent is involved."""
    return CreekConfig(
        llm=LLMRoutingConfig(
            default=LLMConfig(provider="ollama", model="qwen3:8b"),
            classification=LLMConfig(provider="ollama", model="qwen3:8b"),
        )
    )


def _fragment(
    title: str, platform: SourcePlatform = SourcePlatform.MARKDOWN
) -> Fragment:
    """An unclassified, owner-authored, ``open`` fragment titled *title*."""
    return Fragment(
        id=f"frag-{title}",
        title=title,
        source=FragmentSource(platform=platform, author=Authorship.SELF),
        privacy_tier=PrivacyTier.OPEN,
    )


def _seed(vault: Path, fragment: Fragment, body: str) -> Path:
    """Write *fragment* into a scaffolded vault and return its file."""
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    return write_fragment_file(vault=vault, fragment=fragment, body=body)


def _meta(path: Path) -> dict[str, object]:
    """Return *path*'s frontmatter."""
    return dict(frontmatter.load(path).metadata)


def _praxis_pages(vault: Path) -> list[Path]:
    """Every page under ``04-Praxis``, sorted."""
    root = vault / "04-Praxis"
    return sorted(root.rglob("*.md")) if root.is_dir() else []


# --------------------------------------------------------------------------- #
# Praxis
# --------------------------------------------------------------------------- #


def test_keyword_praxis_language_is_not_praxis_when_the_model_says_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decoy: every deleted regex fires, the model says ``none``, no page."""
    install_canned_provider(monkeypatch, CannedProvider({"groceries": _NONE}))
    md = _seed(tmp_path, _fragment("groceries"), _SIGNAL_BODY)

    summary = run_classify(
        vault_path=tmp_path, config=_config(), method="llm", force=False
    )

    assert summary.classified == 1
    assert _meta(md)["praxis_potential"] == PraxisPotential.NONE.value
    assert summary.praxis_marked == 0
    assert summary.praxis_written == 0
    assert _praxis_pages(tmp_path) == []


def test_a_model_explicit_verdict_is_counted_and_filed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body with no commitment language is praxis because the model says so.

    ``praxis_marked`` counts the model's raise: before #2158 it was measured
    after the model call, so it counted only what the regex table added.
    """
    install_canned_provider(monkeypatch, CannedProvider({"walk": _EXPLICIT}))
    md = _seed(tmp_path, _fragment("walk"), "The river was loud today.\n")

    summary = run_classify(
        vault_path=tmp_path, config=_config(), method="llm", force=False
    )

    assert _meta(md)["praxis_potential"] == PraxisPotential.EXPLICIT.value
    assert summary.praxis_marked == 1
    assert summary.praxis_written == 1
    assert len(_praxis_pages(tmp_path)) == 1


def test_a_model_silent_about_praxis_leaves_it_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``praxis`` section is no verdict, whatever the body says."""
    install_canned_provider(monkeypatch, CannedProvider())
    md = _seed(tmp_path, _fragment("silent"), _SIGNAL_BODY)

    summary = run_classify(
        vault_path=tmp_path, config=_config(), method="llm", force=False
    )

    assert _meta(md)["praxis_potential"] == PraxisPotential.NONE.value
    assert summary.praxis_marked == 0
    assert _praxis_pages(tmp_path) == []


def test_a_model_silent_on_praxis_writes_no_praxis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model answer with no ``praxis`` section is no praxis verdict at all.

    The body is full of commitment language; nothing reads it but the model.
    """
    install_canned_provider(monkeypatch, CannedProvider())
    md = _seed(tmp_path, _fragment("norules"), _SIGNAL_BODY)

    summary = run_classify(
        vault_path=tmp_path, config=_config(), method="llm", force=False
    )

    assert _meta(md)["praxis_potential"] == PraxisPotential.NONE.value
    assert summary.praxis_marked == 0
    assert _praxis_pages(tmp_path) == []


def test_creek_process_without_a_model_writes_no_praxis_or_audience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek process`` with no model stamps neither axis from keywords."""
    pipeline = Pipeline(_config())
    monkeypatch.setattr(pipeline, "_model_available", lambda: False)
    item = IngestedFragment(
        fragment=_fragment("process", SourcePlatform.ESSAY), body=_SIGNAL_BODY
    )

    classified = pipeline._run_classification([item], tmp_path, PipelineResult())

    assert len(classified) == 1
    assert classified[0].fragment.praxis_potential == PraxisPotential.NONE.value
    assert classified[0].fragment.audience is None


# --------------------------------------------------------------------------- #
# Audience
# --------------------------------------------------------------------------- #


def test_the_prompt_asks_the_model_for_the_audience_axis() -> None:
    """The schema names ``audience`` under ``voice`` with its three values."""
    assert "  audience: <audience>\n" in CLASSIFICATION_PROMPT
    for value in ("audience-facing", "private", "mixed"):
        assert value in CLASSIFICATION_PROMPT


@pytest.mark.parametrize("audience", ["audience-facing", "private", "mixed"])
def test_the_model_audience_verdict_is_written(audience: str) -> None:
    """Each of the three values the model can answer lands on the fragment."""
    section = f"voice:\n  voice_register: analytical\n  audience: {audience}\n"
    provider = CannedProvider({"essay": section})
    classifier = LLMClassifier(LLMConfig(provider="ollama"), provider=provider)

    result = classifier.classify(_fragment("essay"), content=_ESSAY_BODY)

    assert result.audience == audience


@pytest.mark.parametrize(
    "section",
    [
        "",
        "voice:\n  voice_register: analytical\n",
        "voice:\n  audience: public\n",
        "voice:\n  audience: [private]\n",
    ],
    ids=["no-voice", "silent", "off-vocabulary", "not-a-string"],
)
def test_no_usable_audience_verdict_leaves_the_axis_unset(section: str) -> None:
    """A silent or malformed answer is no verdict; nothing is guessed."""
    provider = CannedProvider({"essay": section})
    classifier = LLMClassifier(LLMConfig(provider="ollama"), provider=provider)

    result = classifier.classify(
        _fragment("essay", SourcePlatform.ESSAY), content=_ESSAY_BODY
    )

    assert result.audience is None


def test_a_silent_model_keeps_a_recorded_audience() -> None:
    """Silence is not a verdict, so it never erases one the model gave before."""
    provider = CannedProvider({"essay": "voice:\n  voice_register: analytical\n"})
    classifier = LLMClassifier(LLMConfig(provider="ollama"), provider=provider)
    recorded = _fragment("essay").model_copy(update={"audience": "private"})

    assert classifier.classify(recorded, content=_ESSAY_BODY).audience == "private"


def test_an_engine_pass_writes_the_model_audience_and_never_a_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine persists the model's answer; the essay is not scored."""
    install_canned_provider(
        monkeypatch,
        CannedProvider({"letter": "voice:\n  audience: private\n"}),
    )
    essay = _seed(tmp_path, _fragment("essay", SourcePlatform.ESSAY), _ESSAY_BODY)
    letter = _seed(tmp_path, _fragment("letter", SourcePlatform.ESSAY), _ESSAY_BODY)

    run_classify(vault_path=tmp_path, config=_config(), method="llm", force=False)

    assert _meta(essay)["audience"] is None
    assert _meta(letter)["audience"] == "private"


def test_a_model_silent_on_audience_writes_no_audience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The essay platform no longer votes ``audience-facing`` on its own."""
    install_canned_provider(monkeypatch, CannedProvider())
    md = _seed(tmp_path, _fragment("essay", SourcePlatform.ESSAY), _ESSAY_BODY)

    run_classify(vault_path=tmp_path, config=_config(), method="llm", force=False)

    assert _meta(md)["audience"] is None


def test_a_new_fragment_has_no_audience() -> None:
    """Unset is the default, not ``mixed``: ``mixed`` is a verdict now."""
    assert _fragment("new").audience is None


def test_an_unrecognised_recorded_audience_reads_as_unset() -> None:
    """A corrupt value fails closed to unknown, never to a verdict."""
    fragment = Fragment.model_validate(
        {**_fragment("x").model_dump(mode="json"), "audience": "everyone"}
    )

    assert fragment.audience is None


@pytest.mark.parametrize(
    "metadata",
    [{}, {"audience": None}, {"audience": "everyone"}],
    ids=["absent", "null", "off-vocabulary"],
)
def test_voice_weighting_treats_an_unset_audience_as_unknown(
    metadata: dict[str, object],
) -> None:
    """Unknown multiplies by ``1.0``: never weighed as ``private``.

    Every multiplier but audience's is held fixed and set to ``1.0`` so the
    factor *is* the audience multiplier.
    """
    weighting = VoiceAudienceWeightingConfig(
        privacy_tier_authority={"open": 1.0},
        representativeness_authority={"self": 1.0},
        platform_authority={},
    )
    base: dict[str, object] = {"privacy_tier": "open", "representativeness": "self"}

    def factor(extra: dict[str, object]) -> float:
        return _audience_factor({**base, **extra}, "markdown", weighting)

    assert factor(metadata) == 1.0
    assert factor({"audience": "private"}) < 1.0
    assert factor({"audience": "audience-facing"}) > 1.0
