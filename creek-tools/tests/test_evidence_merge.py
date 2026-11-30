"""The evidence merge the model's verdict layers over what a fragment carries (#1331).

A classification pass merges its verdict onto the fragment: an axis it
determined wins, an axis it was silent about keeps whatever the fragment
already carried. :func:`creek.classify.evidence.layer_determined_over` is the
single implementation, and the model's single-pick parse
(``creek.classify.llm.parsing._apply_voice``) uses it for the voice block.

**Why it is a privacy matter.**
:meth:`~creek.classify.privacy.PrivacyClassifier._is_high_confidence_confessional`
escalates to ``INTIMATE`` only when ``voice_register`` is ``confessional``
**and** ``confidence`` is ``conviction``. A model answer that supplies one
half must not destroy the half already on disk, or the escalation that should
fire never does: a fail-open, not a lowered tier.

These tests moved here from ``test_rules_preserves_evidence.py`` when #2157
deleted the keyword classifier that file was mainly about; the classes below
pinned live, model-path behaviour and are kept unchanged.
"""

from __future__ import annotations

from typing import Final
from unittest.mock import patch

import pytest

from creek.classify.evidence import layer_determined_over
from creek.classify.llm import LLMClassifier
from creek.classify.privacy import PrivacyClassifier
from creek.config import LLMConfig
from creek.models import (
    Authorship,
    Color,
    Confidence,
    Dosage,
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    Mode,
    Orientation,
    Phase,
    PrivacyTier,
    SourcePlatform,
    VoiceClassification,
    VoiceRegister,
    WavelengthClassification,
)

_FRAGMENT_ID: Final[str] = "frag-1331-evidence-merge"
"""Stable id for the seeded fragment."""

_TITLE: Final[str] = "A quiet note"
"""A neutral title."""

_DESCRIPTOR: Final[str] = "Social Anxiety"
"""The persisted wavelength descriptor, a free-text axis."""

_INERT_BODY: Final[str] = "A plain paragraph about gardening tools and afternoon light."
"""A body carrying no escalation cue of its own, so ``INTIMATE`` can only
come from the confessional+conviction rule."""


def _seeded_fragment(
    *,
    voice: VoiceClassification | None = None,
    frequency: FrequencyClassification | None = None,
) -> Fragment:
    """Build a fragment already carrying a full classification.

    The wavelength block is populated on all six axes and the voice block on
    both, so any axis that comes back at its default after a classification pass was
    destroyed by that pass rather than never set.

    Args:
        voice: Voice block to persist; defaults to ``analytical`` +
            ``conviction`` — an ``ESSAY``/``SELF`` fragment that is *not*
            INTIMATE, but that holds the ``conviction`` half of the trigger.
        frequency: Frequency block to persist; defaults to an empty one.

    Returns:
        The seeded :class:`~creek.models.Fragment`.
    """
    if voice is None:
        voice = VoiceClassification(
            voice_register=VoiceRegister.ANALYTICAL,
            confidence=Confidence.CONVICTION,
        )
    if frequency is None:
        frequency = FrequencyClassification()
    return Fragment(
        id=_FRAGMENT_ID,
        title=_TITLE,
        source=FragmentSource(platform=SourcePlatform.ESSAY, author=Authorship.SELF),
        frequency=frequency,
        wavelength=WavelengthClassification(
            phase=Phase.RISING,
            mode=Mode.EXPRESS,
            orientation=Orientation.FEEL,
            dosage=Dosage.MEDICINE,
            color=Color.GREEN,
            descriptor=_DESCRIPTOR,
        ),
        voice=voice,
    )


def _assert_voice(
    fragment: Fragment,
    *,
    register: VoiceRegister,
    confidence: Confidence,
) -> None:
    """Assert both voice axes of a seeded fragment.

    Args:
        fragment: The fragment to inspect.
        register: The expected voice register.
        confidence: The expected confidence stance.
    """
    assert fragment.voice.voice_register == register
    assert fragment.voice.confidence == confidence


class TestTheMergePrimitive:
    """``layer_determined_over`` and the invariant that makes it sound."""

    @pytest.mark.parametrize(
        ("model", "label"),
        [
            (FrequencyClassification, "frequency"),
            (WavelengthClassification, "wavelength"),
            (VoiceClassification, "voice"),
        ],
    )
    def test_every_default_is_a_not_determined_sentinel(
        self,
        model: type[FrequencyClassification]
        | type[WavelengthClassification]
        | type[VoiceClassification],
        label: str,
    ) -> None:
        """A default-constructed block dumps to ``{}`` under ``exclude_defaults``.

        The executable form of the precondition the whole merge rests on. If a
        future field lands with a default that is a real value rather than an
        absence — the way ``Fragment.voice_weight`` defaults to ``1.0`` — this
        goes red here instead of silently teaching every classifier pass to
        stamp that default over prior evidence again.

        Args:
            model: The classification block under test.
            label: Human-readable name, so a failure names the block.
        """
        assert model().model_dump(exclude_defaults=True) == {}, label

    def test_a_wholly_undetermined_verdict_changes_nothing(self) -> None:
        """A pass that decided nothing leaves every axis on record intact."""
        prior = WavelengthClassification(
            phase=Phase.RISING,
            mode=Mode.EXPRESS,
            orientation=Orientation.FEEL,
            dosage=Dosage.MEDICINE,
            color=Color.GREEN,
            descriptor=_DESCRIPTOR,
        )
        merged = layer_determined_over(
            prior=prior,
            determined=WavelengthClassification(),
        )
        assert merged.model_dump() == prior.model_dump()

    def test_determined_axes_win_and_silent_axes_defer(self) -> None:
        """The two halves of the rule, on one call."""
        merged = layer_determined_over(
            prior=VoiceClassification(
                voice_register=VoiceRegister.ANALYTICAL,
                confidence=Confidence.CONVICTION,
            ),
            determined=VoiceClassification(
                voice_register=VoiceRegister.CONFESSIONAL,
            ),
        )
        assert merged.voice_register == VoiceRegister.CONFESSIONAL
        assert merged.confidence == Confidence.CONVICTION

    def test_neither_operand_is_mutated(self) -> None:
        """The merge is pure — callers may reuse both inputs afterwards."""
        prior = VoiceClassification(
            voice_register=VoiceRegister.ANALYTICAL,
            confidence=Confidence.CONVICTION,
        )
        determined = VoiceClassification(voice_register=VoiceRegister.CONFESSIONAL)

        layer_determined_over(prior=prior, determined=determined)

        assert prior.voice_register == VoiceRegister.ANALYTICAL
        assert prior.confidence == Confidence.CONVICTION
        assert determined.voice_register == VoiceRegister.CONFESSIONAL
        assert determined.confidence is None

    def test_it_is_correct_over_a_mixed_str_and_enum_prior(self) -> None:
        """``use_enum_values=True`` leaves a prior part ``str``, part enum.

        The classification models set ``use_enum_values=True``, so a field
        passed to the constructor is stored as its plain ``str`` while a
        defaulted field keeps the enum member. A prior is therefore a mix of
        the two depending on how it was built, and any merge that compared
        values by hand would have to be right on both. This one performs no
        comparison at all — pinned here so that stays true.
        """
        prior = WavelengthClassification(phase=Phase.RISING, descriptor=_DESCRIPTOR)
        assert isinstance(prior.phase, str)
        assert isinstance(prior.orientation, Orientation)

        merged = layer_determined_over(
            prior=prior,
            determined=WavelengthClassification(mode=Mode.EXPRESS),
        )
        assert merged.phase == Phase.RISING
        assert merged.mode == Mode.EXPRESS
        assert merged.descriptor == _DESCRIPTOR
        assert merged.orientation == Orientation.UNCLASSIFIED


class TestSinglePickLLMVoiceMerge:
    """The same fail-open, one layer on: ``_apply_voice`` (#1331)."""

    @staticmethod
    def _classify(response: str, fragment: Fragment) -> Fragment:
        """Drive ``LLMClassifier.classify`` over a canned response.

        Args:
            response: The YAML the provider is made to return.
            fragment: The fragment to classify.

        Returns:
            The classified fragment.
        """
        classifier = LLMClassifier(config=LLMConfig())
        classifier._available = True
        with patch.object(LLMClassifier, "_invoke_llm", return_value=response):
            return classifier.classify(fragment)

    def test_a_response_silent_on_confidence_keeps_the_persisted_one(self) -> None:
        """A partial ``voice:`` block must not null the other axis.

        Before #1331 the single-pick parse rebuilt the voice block from the
        answer alone, so this returned ``confidence=None`` and the fragment
        silently failed to escalate.
        """
        result = self._classify(
            "voice:\n  voice_register: confessional\n",
            _seeded_fragment(),
        )
        _assert_voice(
            result,
            register=VoiceRegister.CONFESSIONAL,
            confidence=Confidence.CONVICTION,
        )
        assert (
            PrivacyClassifier().classify_tier(result, content=_INERT_BODY)
            == PrivacyTier.INTIMATE
        )

    def test_a_response_with_no_voice_block_is_still_a_no_op(self) -> None:
        """No ``voice:`` key means no verdict — not a wholly-default merge.

        The early return matters to the caller: ``_apply_classification``
        reads an empty ``updates`` dict as "this run marked nothing", so
        writing a merged-but-unchanged block would be a lie about provenance.
        """
        result = self._classify(
            "frequency:\n  primary: F6\n",
            _seeded_fragment(),
        )
        _assert_voice(
            result,
            register=VoiceRegister.ANALYTICAL,
            confidence=Confidence.CONVICTION,
        )
        assert result.frequency.primary == Frequency.F6

    def test_what_the_model_did_say_still_wins(self) -> None:
        """The merge must not stop the model from changing its mind."""
        result = self._classify(
            "voice:\n  voice_register: playful\n  confidence: musing\n",
            _seeded_fragment(),
        )
        _assert_voice(
            result,
            register=VoiceRegister.PLAYFUL,
            confidence=Confidence.MUSING,
        )
