"""Audience-weighted voice authority for the voice pipeline.

Public-facing (``OPEN``) fragments carry more authority over the voice proxy
than ``PERSONAL`` ones; ``INTIMATE`` stays excluded; and the
``representativeness`` field shapes the multiplier too.

Since #2161 the multiplier no longer ranks exemplars: a model chooses them and
is told each candidate's audience. It weights only a profile's measured
citation density. The five tests that pinned the multiplier's effect on the
hand-weighted ranking (open over personal, self over aspirational, uniform
tiers keeping the confidence order, the profile favouring open work, the
generator's ``_rank_exemplars``) were deleted with that ranking.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.config import VoiceAudienceWeightingConfig
from creek.generate.voice import (
    VoiceExemplarCollector,
    audience_authority,
)
from creek.models import (
    Confidence,
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    Mode,
    Phase,
    PrivacyTier,
    SourcePlatform,
    VoiceClassification,
    VoiceRegister,
    WavelengthClassification,
)

if TYPE_CHECKING:
    from pathlib import Path


def _fragment(
    *,
    frag_id: str,
    privacy: PrivacyTier = PrivacyTier.PERSONAL,
    representativeness: str = "self",
    confidence: Confidence = Confidence.SETTLED,
    register: VoiceRegister = VoiceRegister.ANALYTICAL,
) -> Fragment:
    """Build a fully-classified Fragment with the given audience attributes."""
    return Fragment(
        id=frag_id,
        title=frag_id,
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        created=datetime(2026, 1, 15, 12, 0, 0),
        ingested=datetime(2026, 1, 15, 12, 0, 0),
        frequency=FrequencyClassification(primary=Frequency.F5),
        wavelength=WavelengthClassification(phase=Phase.RISING, mode=Mode.EXPRESS),
        voice=VoiceClassification(voice_register=register, confidence=confidence),
        privacy_tier=privacy,
        representativeness=representativeness,  # type: ignore[arg-type]
    )


def _write(vault: Path, fragment: Fragment, *, body: str) -> None:
    """Persist *fragment* with *body* under ``01-Fragments/Writing``."""
    target = vault / "01-Fragments" / "Writing" / f"{fragment.id}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(content=body, **fragment.model_dump(mode="json"))
    target.write_text(frontmatter.dumps(post), encoding="utf-8")


# --- audience_authority helper ----------------------------------------------


def test_open_outranks_personal_authority() -> None:
    """An OPEN fragment carries more authority than a PERSONAL one."""
    weighting = VoiceAudienceWeightingConfig()
    open_frag = _fragment(frag_id="o", privacy=PrivacyTier.OPEN)
    personal = _fragment(frag_id="p", privacy=PrivacyTier.PERSONAL)
    assert audience_authority(open_frag, weighting) > audience_authority(
        personal,
        weighting,
    )


def test_intimate_authority_is_zero() -> None:
    """INTIMATE carries zero authority (excluded from the proxy)."""
    weighting = VoiceAudienceWeightingConfig()
    intimate = _fragment(frag_id="i", privacy=PrivacyTier.INTIMATE)
    assert audience_authority(intimate, weighting) == 0.0


def test_representativeness_orders_authority() -> None:
    """self > endorsed > aspirational > reference for equal privacy tier."""
    weighting = VoiceAudienceWeightingConfig()
    authorities = [
        audience_authority(
            _fragment(frag_id=rep, privacy=PrivacyTier.OPEN, representativeness=rep),
            weighting,
        )
        for rep in ("self", "endorsed", "aspirational", "reference")
    ]
    assert authorities == sorted(authorities, reverse=True)
    assert len(set(authorities)) == 4


def test_disabled_weighting_is_uniform() -> None:
    """When weighting is disabled every fragment has authority 1.0."""
    weighting = VoiceAudienceWeightingConfig(enabled=False)
    open_frag = _fragment(frag_id="o", privacy=PrivacyTier.OPEN)
    intimate = _fragment(frag_id="i", privacy=PrivacyTier.INTIMATE)
    assert audience_authority(open_frag, weighting) == 1.0
    assert audience_authority(intimate, weighting) == 1.0


# --- collector ranking ------------------------------------------------------


def test_intimate_excluded_from_collection(tmp_path: Path) -> None:
    """INTIMATE fragments are still gated out of collection by default."""
    vault = tmp_path / "vault"
    intimate = _fragment(frag_id="frag-intimate", privacy=PrivacyTier.INTIMATE)
    _write(vault, intimate, body="word " * 300)

    collector = VoiceExemplarCollector()
    buckets = collector.collect_exemplars(vault)

    assert all(intimate.id not in [f.id for f in frags] for frags in buckets.values())


def test_audience_weighting_config_defaults() -> None:
    """The config exposes graduated, documented default multipliers."""
    cfg = VoiceAudienceWeightingConfig()
    assert cfg.enabled is True
    assert cfg.privacy_tier_authority["open"] > cfg.privacy_tier_authority["personal"]
    assert cfg.privacy_tier_authority["intimate"] == 0.0
    assert (
        cfg.representativeness_authority["self"]
        > cfg.representativeness_authority["reference"]
    )


@pytest.mark.parametrize("rep", ["self", "endorsed", "aspirational", "reference"])
def test_authority_is_positive_for_open_representativeness(rep: str) -> None:
    """Every representativeness keeps OPEN authority strictly positive."""
    weighting = VoiceAudienceWeightingConfig()
    frag = _fragment(frag_id=rep, privacy=PrivacyTier.OPEN, representativeness=rep)
    assert audience_authority(frag, weighting) > 0.0
