"""Per-tier classification routing (#666).

`creek classify --method llm` must route each fragment's classification by its
privacy tier: an Intimate fragment is classified by a LOCAL provider (via the
ModelRouter Intimate-never-cloud chokepoint, #647) even when the classification
stage is a cloud model, while non-Intimate fragments use the configured model.

These tests assert on which provider classified which fragment (not just a
returned string), so a regression that lets Intimate content reach a cloud
provider fails the guard. The LLM is faked — no network, no real provider.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from creek.classify.classify_engine import (
    RequestScopedClassifier,
    build_tier_classifiers,
    run_classify,
)
from creek.classify.llm import LLMClassificationResult
from creek.classify.llm.router import IntimateRoutingError
from creek.classify.privacy_filter import PrivacyTierOverride
from creek.config import CreekConfig, LLMConfig, LLMRoutingConfig
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from tests.canned_model import CannedProvider
from tests.helpers import write_fragment_file, write_raw_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

    from creek.classify.classify_engine import ClassifySummary

_BODY = "a reflection worth keeping with enough words to classify cleanly"


@dataclass
class _Call:
    provider: str
    fragment_id: str


class _FakeClassifier:
    """Records which provider classified which fragment; no real LLM call."""

    def __init__(self, config: LLMConfig, **_kwargs: object) -> None:
        """Capture the resolved config (its ``provider`` is what we assert on)."""
        self.config = config
        self.asked = False

    @property
    def available(self) -> bool:
        """Always reachable — the availability gate is not under test here."""
        return True

    def classify_with_reasoning(
        self, fragment: Fragment, content: str
    ) -> LLMClassificationResult:
        """Record ``(provider, fragment id)`` and echo the fragment back."""
        _ = content
        _CALLS.append(_Call(provider=self.config.provider, fragment_id=fragment.id))
        self.asked = True
        return LLMClassificationResult(fragment=fragment, reasoning="")


_CALLS: list[_Call] = []


@pytest.fixture(autouse=True)
def _fake_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Swap the engine's LLMClassifier for the recording fake; reset the log."""
    _CALLS.clear()
    monkeypatch.setattr("creek.classify.classify_engine.LLMClassifier", _FakeClassifier)


def _config(*, classification: dict[str, str], default: dict[str, str]) -> CreekConfig:
    """A CreekConfig whose router resolves the given classification + default."""
    return CreekConfig(
        llm=LLMRoutingConfig(
            default=LLMConfig(**default),
            classification=LLMConfig(**classification),
        )
    )


def _write(vault: Path, frag_id: str, tier: PrivacyTier) -> None:
    """Write a classifiable fragment at *tier* under the vault."""
    write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=frag_id,
            title=frag_id,
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            privacy_tier=tier,
        ),
        body=_BODY,
    )


def _provider_for(fragment_id: str) -> str:
    """The provider that classified *fragment_id* (asserts exactly one call)."""
    hits = [c.provider for c in _CALLS if c.fragment_id == fragment_id]
    assert len(hits) == 1, f"expected one classify call for {fragment_id}, got {hits}"
    return hits[0]


_CLOUD = {"provider": "anthropic", "model": "claude-haiku-4-5"}
_LOCAL = {"provider": "ollama", "model": "qwen3:8b"}


class TestPerTierRouting:
    """Intimate goes local; non-Intimate uses the configured cloud model."""

    def test_intimate_local_nonintimate_cloud(self, tmp_path: Path) -> None:
        """One run: only Intimate goes local; Open + Unclassified use the cloud."""
        vault = tmp_path / "vault"
        _write(vault, "frag-intimateaaa", PrivacyTier.INTIMATE)
        _write(vault, "frag-openbbbbbbb", PrivacyTier.OPEN)
        # UNCLASSIFIED is not INTIMATE, so it routes with the non-Intimate cloud
        # provider (same path as OPEN) — pin that contract explicitly.
        _write(vault, "frag-unclassifd", PrivacyTier.UNCLASSIFIED)

        run_classify(
            vault_path=vault,
            config=_config(classification=_CLOUD, default=_LOCAL),
            method="llm",
            force=True,
        )

        assert _provider_for("frag-intimateaaa") == "ollama"  # redirected local
        assert _provider_for("frag-openbbbbbbb") == "anthropic"  # configured cloud
        assert _provider_for("frag-unclassifd") == "anthropic"  # not Intimate → cloud

    def test_local_classification_is_backward_compatible(self, tmp_path: Path) -> None:
        """A local classification stage classifies every tier with that provider."""
        vault = tmp_path / "vault"
        _write(vault, "frag-intimateccc", PrivacyTier.INTIMATE)
        _write(vault, "frag-personalddd", PrivacyTier.PERSONAL)

        run_classify(
            vault_path=vault,
            config=_config(classification=_LOCAL, default=_LOCAL),
            method="llm",
            force=True,
        )

        assert _provider_for("frag-intimateccc") == "ollama"
        assert _provider_for("frag-personalddd") == "ollama"


class TestNoLocalBackend:
    """All-cloud config: the Intimate failure is deferred to actual Intimate work."""

    def test_intimate_fragment_raises_when_no_local_backend(
        self, tmp_path: Path
    ) -> None:
        """An Intimate fragment with cloud classification + cloud default raises."""
        vault = tmp_path / "vault"
        _write(vault, "frag-intimateeee", PrivacyTier.INTIMATE)

        with pytest.raises(IntimateRoutingError):
            run_classify(
                vault_path=vault,
                config=_config(classification=_CLOUD, default=_CLOUD),
                method="llm",
                force=True,
            )

    def test_no_intimate_fragments_still_classifies(self, tmp_path: Path) -> None:
        """All-cloud config with no Intimate content runs fine (error deferred)."""
        vault = tmp_path / "vault"
        _write(vault, "frag-openeeeeeee", PrivacyTier.OPEN)

        run_classify(
            vault_path=vault,
            config=_config(classification=_CLOUD, default=_CLOUD),
            method="llm",
            force=True,
        )

        assert _provider_for("frag-openeeeeeee") == "anthropic"


_POOL = {"provider": "pool", "model": "creek-pool"}

_OPEN_ID = "frag-openopen"
_PERSONAL_ID = "frag-personal"
_UNCLASSIFIED_ID = "frag-unclassif"
_UNMARKED_ID = "frag-unmarked1"
_INTIMATE_ID = "frag-intimate1"


def _asked() -> dict[str, str]:
    """Which provider was shown each fragment."""
    return {call.fragment_id: call.provider for call in _CALLS}


def _run(
    vault: Path,
    classification: dict[str, str],
    ceiling: PrivacyTierOverride | None,
    *,
    force: bool = False,
) -> ClassifySummary:
    """Run one ``llm`` pass over *vault* at *ceiling*, with a local default."""
    return run_classify(
        vault_path=vault,
        config=_config(classification=classification, default=_LOCAL),
        method="llm",
        force=force,
        ceiling=ceiling,
    )


class TestCeilingGate:
    """A declared ceiling keeps a more private fragment on the device (#1748)."""

    @pytest.fixture(name="vault")
    def _vault(self, tmp_path: Path) -> Path:
        """One fragment per recorded tier, and one with no tier at all."""
        vault = tmp_path / "vault"
        _write(vault, _OPEN_ID, PrivacyTier.OPEN)
        _write(vault, _PERSONAL_ID, PrivacyTier.PERSONAL)
        _write(vault, _UNCLASSIFIED_ID, PrivacyTier.UNCLASSIFIED)
        _write(vault, _INTIMATE_ID, PrivacyTier.INTIMATE)
        write_raw_fragment_file(
            vault,
            "01-Fragments/Notes",
            _UNMARKED_ID,
            _UNMARKED_ID,
            body=_BODY,
            privacy_tier=None,
        )
        return vault

    @pytest.mark.parametrize("off_device", [_CLOUD, _POOL], ids=["cloud", "pool"])
    def test_a_recorded_tier_above_the_ceiling_never_leaves(
        self, vault: Path, off_device: dict[str, str]
    ) -> None:
        """Only the marked ``personal`` note is withheld, and it is counted."""
        summary = _run(vault, off_device, PrivacyTierOverride.OPEN)

        provider = off_device["provider"]
        assert _asked() == {
            _OPEN_ID: provider,
            _UNCLASSIFIED_ID: provider,
            _UNMARKED_ID: provider,
            _INTIMATE_ID: "ollama",
        }
        assert summary.withheld_above_ceiling == 1
        assert summary.classified == 4
        assert summary.llm_call_failed == 0

    def test_a_local_classifier_is_shown_every_tier(self, vault: Path) -> None:
        """Nothing leaves the device, so there is nothing to withhold."""
        summary = _run(vault, _LOCAL, PrivacyTierOverride.OPEN)

        assert len(_asked()) == 5
        assert set(_asked().values()) == {"ollama"}
        assert summary.withheld_above_ceiling == 0
        assert summary.classified == 5

    @pytest.mark.parametrize(
        "ceiling",
        [
            None,
            PrivacyTierOverride.PERSONAL,
            PrivacyTierOverride.INTIMATE,
            PrivacyTierOverride.ALL,
        ],
    )
    def test_no_ceiling_or_a_wide_enough_one_withholds_nothing(
        self, vault: Path, ceiling: PrivacyTierOverride | None
    ) -> None:
        """``None`` is the CLI's, and must behave as before; intimate stays local."""
        summary = _run(vault, _CLOUD, ceiling)

        assert _asked()[_PERSONAL_ID] == "anthropic"
        assert _asked()[_INTIMATE_ID] == "ollama"
        assert summary.withheld_above_ceiling == 0

    def test_a_withheld_fragment_waits_for_an_allowed_pass(self, vault: Path) -> None:
        """It is written no verdict and no stamp, so the next pass finds it."""
        note = next((vault / "01-Fragments").rglob(f"*{_PERSONAL_ID}*.md"))
        before = note.read_text(encoding="utf-8")

        _run(vault, _CLOUD, PrivacyTierOverride.OPEN)
        assert note.read_text(encoding="utf-8") == before
        _CALLS.clear()

        summary = _run(vault, _CLOUD, PrivacyTierOverride.PERSONAL)
        assert _asked() == {_PERSONAL_ID: "anthropic"}
        assert summary.classified == 1

    def test_a_settled_fragment_is_preserved_not_withheld(self, vault: Path) -> None:
        """The count is of fragments the pass would have sent, no others."""
        _run(vault, _CLOUD, PrivacyTierOverride.PERSONAL)
        _CALLS.clear()

        resumed = _run(vault, _CLOUD, PrivacyTierOverride.OPEN)
        assert (resumed.withheld_above_ceiling, resumed.preserved_llm) == (0, 5)
        assert _asked() == {}

        # ``force`` re-asks the model. By now the pass has recorded ``personal``
        # on the two fragments that had no tier, so they are withheld as well.
        forced = _run(vault, _CLOUD, PrivacyTierOverride.OPEN, force=True)
        assert forced.withheld_above_ceiling == 3
        assert _asked() == {_OPEN_ID: "anthropic", _INTIMATE_ID: "ollama"}

    def test_the_free_passes_still_land_on_a_withheld_fragment(
        self, tmp_path: Path
    ) -> None:
        """A hashtag is read off the text on the device; no model is asked."""
        write_raw_fragment_file(
            tmp_path,
            "01-Fragments/Notes",
            _PERSONAL_ID,
            _PERSONAL_ID,
            body="a walk by the sea #tides",
            privacy_tier="personal",
        )

        summary = _run(tmp_path, _CLOUD, PrivacyTierOverride.OPEN)

        assert (summary.withheld_above_ceiling, summary.tags_extracted) == (1, 1)
        assert _asked() == {}


def test_for_tier_withholds_only_a_recorded_tier() -> None:
    """``None`` means withheld; a tier the pass just filled in is not recorded."""
    config = _config(classification=_CLOUD, default=_LOCAL)
    gated = build_tier_classifiers(config, ceiling=PrivacyTierOverride.OPEN)
    ungated = build_tier_classifiers(config)

    assert gated.for_tier(PrivacyTier.PERSONAL) is None
    assert gated.for_tier(PrivacyTier.PERSONAL, recorded=False) is gated.non_intimate
    assert gated.for_tier(PrivacyTier.UNCLASSIFIED) is gated.non_intimate
    assert gated.for_tier(PrivacyTier.OPEN) is gated.non_intimate
    assert gated.for_tier(PrivacyTier.INTIMATE) is gated.intimate
    assert ungated.for_tier(PrivacyTier.PERSONAL) is ungated.non_intimate


def test_a_writers_own_cloud_key_is_held_to_the_ceiling_too() -> None:
    """The request-scoped provider is off the device like any other vendor."""
    writer = RequestScopedClassifier(
        provider=CannedProvider(),
        config=LLMConfig(**_CLOUD),
        intimate_route_serves=True,
    )
    config = _config(classification=_LOCAL, default=_LOCAL)

    gated = build_tier_classifiers(config, writer, PrivacyTierOverride.OPEN)

    assert gated.for_tier(PrivacyTier.PERSONAL) is None
    assert gated.for_tier(PrivacyTier.OPEN) is gated.non_intimate
    assert gated.for_tier(PrivacyTier.INTIMATE) is gated.intimate
