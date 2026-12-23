"""An Intimate or unreadable tier sends a fragment to the review queue (#1489)."""

from __future__ import annotations

from creek.classify.review import ReviewQueueGenerator
from creek.models import (
    Confidence,
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    PrivacyTier,
    SourcePlatform,
    VoiceClassification,
)


class TestReviewQueueIntegration:
    """INTIMATE fragments are flagged for review automatically."""

    def test_intimate_fragment_needs_review(self) -> None:
        """INTIMATE always needs human review even with full classification."""
        generator = ReviewQueueGenerator()
        frag = Fragment(
            id="frag-000000000018",
            title="Personal note",
            source=FragmentSource(platform=SourcePlatform.JOURNAL),
            frequency=FrequencyClassification(primary=Frequency.F5),
            voice=VoiceClassification(confidence=Confidence.SETTLED),
            privacy_tier=PrivacyTier.INTIMATE,
        )
        assert generator.needs_review(frag) is True

    def test_public_classified_fragment_does_not_need_review(self) -> None:
        """A fully-classified PUBLIC fragment is not flagged."""
        generator = ReviewQueueGenerator()
        frag = Fragment(
            id="frag-000000000017",
            title="Published essay",
            source=FragmentSource(platform=SourcePlatform.ESSAY),
            frequency=FrequencyClassification(primary=Frequency.F3),
            voice=VoiceClassification(confidence=Confidence.SETTLED),
            privacy_tier=PrivacyTier.OPEN,
        )
        assert generator.needs_review(frag) is False

    def test_an_unrecognised_tier_still_needs_review(self) -> None:
        """A tier the enum does not know must fail closed to review (#1489).

        Every other ``needs_review`` branch is deliberately neutralised —
        ``ESSAY`` is outside the default ``human_review_sources``, the
        frequency is classified, and ``SETTLED`` is not a low-confidence
        level — so the tier is the only thing left that can flag this
        fragment. Without that isolation the assertion would pass on the
        confidence branch and prove nothing about the tier reader.

        ``model_construct`` plants the tier without validation, the way a
        hand-edited vault note would.
        """
        generator = ReviewQueueGenerator()
        frag = Fragment.model_construct(
            id="frag-000000000019",
            title="Hand-edited note",
            source=FragmentSource(platform=SourcePlatform.ESSAY),
            frequency=FrequencyClassification(primary=Frequency.F3),
            voice=VoiceClassification(confidence=Confidence.SETTLED),
            privacy_tier="super-secret",
        )
        assert generator.needs_review(frag) is True
