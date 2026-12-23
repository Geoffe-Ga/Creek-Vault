"""The tier a classify pass may write: a missing one, and nothing else.

:mod:`creek.classify.privacy_pass` is the pure policy the classify engine, the
``creek process`` pipeline and the in-place rewrite share. No vault, no I/O, no
model: every case here is a direct call.
"""

from __future__ import annotations

import pytest

from creek.classify.privacy_pass import assign_tier, escalate, needs_tier
from creek.models import (
    Confidence,
    Fragment,
    FragmentSource,
    PrivacyTier,
    SourcePlatform,
    VoiceClassification,
    VoiceRegister,
)


def _confession(tier: PrivacyTier) -> Fragment:
    """Build the fragment every removed rule would have raised to ``intimate``."""
    return Fragment(
        id="frag-passunit0001",
        title="Ninety days of sobriety",
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        privacy_tier=tier,
        voice=VoiceClassification(
            voice_register=VoiceRegister.CONFESSIONAL,
            confidence=Confidence.CONVICTION,
        ),
    )


class TestNeedsTier:
    """``needs_tier`` is true exactly when no deliberate tier is on disk."""

    def test_absent_privacy_tier_key_needs_a_tier(self) -> None:
        """Frontmatter with no ``privacy_tier`` key at all still owes a tier."""
        assert needs_tier({}) is True

    def test_explicit_unclassified_needs_a_tier(self) -> None:
        """An explicit ``unclassified`` is the pipeline default, not a decision."""
        assert needs_tier({"privacy_tier": "unclassified"}) is True

    @pytest.mark.parametrize("tier", ["open", "personal", "intimate"])
    def test_explicit_real_tier_does_not_need_one(self, tier: str) -> None:
        """A deliberate tier on disk is a decision the pass must not overwrite."""
        assert needs_tier({"privacy_tier": tier}) is False

    def test_other_keys_do_not_confuse_the_check(self) -> None:
        """Unrelated frontmatter keys never make a tiered fragment look untiered."""
        raw = {"type": "fragment", "id": "frag-x", "privacy_tier": "personal"}
        assert needs_tier(raw) is False


class TestEscalate:
    """``escalate`` returns the more restrictive of two tiers — the full matrix."""

    @pytest.mark.parametrize(
        ("current", "candidate", "expected"),
        [
            (PrivacyTier.OPEN, PrivacyTier.OPEN, PrivacyTier.OPEN),
            (PrivacyTier.OPEN, PrivacyTier.PERSONAL, PrivacyTier.PERSONAL),
            (PrivacyTier.OPEN, PrivacyTier.INTIMATE, PrivacyTier.INTIMATE),
            (PrivacyTier.PERSONAL, PrivacyTier.OPEN, PrivacyTier.PERSONAL),
            (PrivacyTier.PERSONAL, PrivacyTier.PERSONAL, PrivacyTier.PERSONAL),
            (PrivacyTier.PERSONAL, PrivacyTier.INTIMATE, PrivacyTier.INTIMATE),
            (PrivacyTier.INTIMATE, PrivacyTier.OPEN, PrivacyTier.INTIMATE),
            (PrivacyTier.INTIMATE, PrivacyTier.PERSONAL, PrivacyTier.INTIMATE),
            (PrivacyTier.INTIMATE, PrivacyTier.INTIMATE, PrivacyTier.INTIMATE),
        ],
    )
    def test_escalate_matrix(
        self,
        current: PrivacyTier,
        candidate: PrivacyTier,
        expected: PrivacyTier,
    ) -> None:
        """open < personal < intimate; the winner is always the stricter side."""
        assert escalate(current, candidate) is expected

    def test_escalate_is_symmetric_in_its_arguments(self) -> None:
        """Order of arguments cannot change which tier wins.

        A merge that is not symmetric would let the *caller's* argument
        order decide whether an intimate fragment is lowered — precisely
        the failure mode ``escalate`` exists to make impossible.
        """
        for left in (PrivacyTier.OPEN, PrivacyTier.PERSONAL, PrivacyTier.INTIMATE):
            for right in (PrivacyTier.OPEN, PrivacyTier.PERSONAL, PrivacyTier.INTIMATE):
                assert escalate(left, right) is escalate(right, left)


class TestAssignTier:
    """``assign_tier`` files the unmarked as personal and leaves every mark."""

    @pytest.mark.parametrize("raw", [{}, {"privacy_tier": "unclassified"}])
    def test_an_unmarked_fragment_is_personal_whatever_it_is_about(
        self, raw: dict[str, object]
    ) -> None:
        """A journal, a recovery word and a confessional voice raise nothing."""
        fragment = _confession(PrivacyTier.UNCLASSIFIED)

        result = assign_tier(fragment, raw)

        assert result.privacy_tier == PrivacyTier.PERSONAL
        assert result.voice_proxy_eligible is True
        assert fragment.privacy_tier == PrivacyTier.UNCLASSIFIED

    @pytest.mark.parametrize(
        "tier", [PrivacyTier.OPEN, PrivacyTier.PERSONAL, PrivacyTier.INTIMATE]
    )
    def test_a_recorded_tier_is_returned_untouched(self, tier: PrivacyTier) -> None:
        """The same object comes back, so no caller mistakes it for a change."""
        fragment = _confession(tier)

        assert assign_tier(fragment, {"privacy_tier": tier.value}) is fragment
