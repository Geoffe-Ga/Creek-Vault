"""Shared weighted-classification model for the holonic classifier holarchy.

Public surface:

- :class:`WeightedDimension` — frozen generic dataclass holding a
  ``(value, weight)`` pair for a single ontology-dimension entry.
- :class:`WeightedFragmentClassification` — Pydantic model that lives
  on :class:`creek.models.Fragment.weighted`. Pydantic so it round-
  trips through vault YAML frontmatter via
  ``Fragment.model_dump(mode="json")`` / ``Fragment.model_validate``
  without bespoke serialiser plumbing.
- Parser helpers (:func:`_coerce_weight`, :func:`_parse_enum_value`,
  :func:`_parse_dimension`, :func:`_load_yaml_dict`) and the
  :data:`_ALLOWED_TOP_LEVEL_KEYS` set are shared between this module
  and :mod:`creek.classify.prompt`.

The legacy single-pick fields on :class:`creek.models.Fragment`
(``frequency``, ``wavelength``, ``voice``) remain authoritative for
downstream consumers (compile, lint, voice-skill generation). When
``weighted`` is populated, the two stay synchronised via the
:meth:`WeightedFragmentClassification.from_single_pick` and
:meth:`WeightedFragmentClassification.to_legacy` adapters — or, on a
real classification run,
:meth:`WeightedFragmentClassification.merge_onto`, which layers the
collapse over the fragment instead of replacing it.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Generic, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict

from creek.classify.evidence import layer_determined_over

# Import :func:`_strip_code_fences` from its defining submodule rather
# than the :mod:`creek.classify.llm` package surface. The package's
# ``__init__.py`` re-exports happen *after* every submodule loads, but
# this module is itself imported during ``creek.models`` finalisation
# while ``creek.classify.llm`` is still partially loaded — the package
# re-export isn't yet visible. Going to ``parsing.py`` directly side-
# steps the cycle without leaking the layering.
from creek.classify.llm.parsing import (
    _TEXTURE_LIST_KEY,
    _TEXTURE_SECTION_KEY,
    _merge_textures,
    _parse_emotional_texture,
    _split_reasoning_and_yaml,
    _strip_code_fences,
)
from creek.classify.llm.prompts import (
    _COLOR_BLOCK,
    _FREQUENCY_BLOCK,
    _FREQUENCY_COLOR_BLOCK,
    _TEXTURE_BLOCK,
    _sanitise_for_prompt,
)
from creek.models import (
    Color,
    Confidence,
    Dosage,
    Frequency,
    FrequencyClassification,
    Mode,
    Orientation,
    Phase,
    VoiceClassification,
    VoiceRegister,
    WavelengthClassification,
)

if TYPE_CHECKING:
    from creek.classify.llm.orchestrator import LLMClassifier
    from creek.ingest.base import IngestedFragment
    from creek.models import Fragment, FragmentLevel

logger = logging.getLogger(__name__)

__all__ = [
    "WEIGHTED_CLASSIFICATION_TEMPLATE",
    "WeightedClassificationResult",
    "WeightedDimension",
    "WeightedFragmentClassification",
    "build_weighted_classification_prompt",
    "classify_weighted",
    "parse_weighted_yaml",
]


_DimT = TypeVar("_DimT", bound=StrEnum)


@dataclass(frozen=True)
class WeightedDimension(Generic[_DimT]):
    """A single ontology-dimension value paired with a detection weight.

    Used inside :class:`WeightedFragmentClassification` and
    :class:`creek.classify.prompt.PromptOntology` to model "this
    fragment activates Phase ``rising`` at strength 0.7 and Phase
    ``bottoming_out`` at strength 0.4." Weights live in
    ``[0.0, 1.0]``; the parser clamps any out-of-range value so a
    misbehaving LLM cannot inject negative or super-unit weights into
    downstream consumers.

    Attributes:
        value: The dimension's canonical enum member.
        weight: Detection strength in ``[0.0, 1.0]``.
    """

    value: _DimT
    weight: float


# YAML top-level keys accepted by :func:`_load_yaml_dict`. Shared
# between the prompt-ontology detector and the fragment-level
# classifier so the schema is enforced from one place. ``reasoning``
# is populated outside the YAML path (via :func:`_split_reasoning_and_yaml`)
# and therefore is not a permitted top-level YAML key here.
#
# This set is the SEC-004 injection boundary: it is what stops a model —
# or a prompt injection riding in on fragment text — from writing an
# arbitrary :class:`~creek.models.Fragment` field, ``privacy_tier`` above
# all, straight out of an LLM response. Widening it is always a deliberate
# act; #1309 added exactly one key, ``confidences``, and #1208 added
# exactly one more, ``texture``. Like every other member both are named
# after the *dimension* rather than the Fragment field they eventually
# feed (``voice.confidence``, ``emotional_texture``) — the field names
# themselves stay rejected at top level, which is the property that makes
# this boundary worth anything.
_ALLOWED_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "frequencies",
        "phases",
        "modes",
        "orientations",
        "dosages",
        "voice_registers",
        "confidences",
        _TEXTURE_SECTION_KEY,
        "overall_confidence",
    },
)


# Per-aspect weight applied to legacy ``secondary`` frequencies when
# :meth:`WeightedFragmentClassification.from_single_pick` widens a
# Fragment's legacy classification into weighted form. Chosen so the
# primary's 1.0 weight clearly dominates after sorting while leaving
# the secondaries above the 0.05 LLM template floor (PR #359) so
# downstream composition does not silently drop them.
_LEGACY_SECONDARY_WEIGHT: float = 0.5

# Per-aspect weight applied to non-secondary legacy fields (phase,
# mode, orientation, dosage, voice register) when widening: each is a
# single canonical pick at full conviction.
_LEGACY_SINGLE_WEIGHT: float = 1.0


def _coerce_weight(value: object) -> float:
    """Coerce a YAML-loaded weight value into ``[0.0, 1.0]``.

    A non-numeric value is treated as zero rather than raising — the
    parser is intentionally lenient on per-entry weights so one bad
    entry cannot drop the whole detection. The clamp keeps downstream
    composition arithmetic stable (negative weights would invert
    rankings; weights > 1 would amplify a single dimension over the
    others without bound).

    Args:
        value: Raw YAML scalar; expected to be a float-like number.

    Returns:
        A float in ``[0.0, 1.0]``.
    """
    if isinstance(value, bool):
        return 0.0
    if not isinstance(value, (int, float)):
        return 0.0
    weight = float(value)
    if not math.isfinite(weight):
        # NaN slips past both clamp branches because NaN comparisons
        # always return False, and ±inf would amplify rankings without
        # bound. Both collapse to zero so downstream composition stays
        # finite.
        return 0.0
    if weight < 0.0:
        return 0.0
    if weight > 1.0:
        return 1.0
    return weight


def _parse_enum_value(value: object, enum_type: type[_DimT]) -> _DimT | None:
    """Resolve a YAML scalar to a :class:`StrEnum` member, or ``None``.

    Used by :func:`_parse_dimension` to skip unknown values silently
    rather than raise — the LLM may emit a value that doesn't map to
    a canonical enum member (a typo, an outdated alias), and the
    detector's job is to return what it can rather than abort.

    Args:
        value: Raw YAML scalar.
        enum_type: The target :class:`StrEnum` subclass.

    Returns:
        The matching enum member, or ``None`` if no match exists.
    """
    if value is None:
        return None
    val_str = str(value).lower().strip()
    if not val_str:
        return None
    for member in enum_type:
        if member.value.lower() == val_str:
            return member
    return None


def _parse_dimension(
    data: dict[str, object],
    key: str,
    enum_type: type[_DimT],
) -> tuple[WeightedDimension[_DimT], ...]:
    """Parse a single dimension's list of ``{value, weight}`` entries.

    Tolerates the common failure modes the LLM produces in practice:

    * the dimension key is missing entirely (return empty tuple);
    * the dimension's value is not a list (return empty tuple);
    * an individual entry lacks a ``value`` field or has an unknown
      value (drop the entry);
    * an individual entry lacks a ``weight`` field (admit at zero so
      the caller still sees the model picked it).

    Entries are returned sorted by weight descending so the heaviest
    signal sits at index 0; ties preserve the LLM's YAML response order
    because :py:meth:`list.sort` is stable.

    Args:
        data: Parsed top-level YAML dict.
        key: Top-level key for this dimension (``"frequencies"`` etc.).
        enum_type: Target :class:`StrEnum` subclass for the dimension.

    Returns:
        Tuple of weighted entries, sorted by weight descending.
    """
    raw = data.get(key)
    if not isinstance(raw, list):
        return ()
    parsed: list[WeightedDimension[_DimT]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        enum_value = _parse_enum_value(entry.get("value"), enum_type)
        if enum_value is None:
            continue
        weight = _coerce_weight(entry.get("weight"))
        parsed.append(WeightedDimension(value=enum_value, weight=weight))
    parsed.sort(key=lambda wd: wd.weight, reverse=True)
    return tuple(parsed)


def _parse_texture_section(data: dict[str, object]) -> list[str]:
    """Parse the ``texture.emotional`` list out of a weighted response (#1208).

    A thin adapter over
    :func:`creek.classify.llm.parsing._parse_emotional_texture` rather
    than a second implementation: the single-pick path has produced this
    axis since #878, and two copies of the sanitiser would let the
    :data:`~creek.classify.llm.parsing._MAX_TEXTURES` and
    :data:`~creek.classify.llm.parsing._MAX_TEXTURE_CHARS` caps — and the
    lowercase / whitespace-to-hyphen normalisation — drift apart between
    the paths. They must not: texture consumers (the wavelength report's
    cloud; the temporal linker until #2159) count exact string matches,
    so a fragment classified by one path and one classified by the other
    only ever agree if they spell a shared texture identically.

    Args:
        data: Parsed top-level YAML dict.

    Returns:
        Up to :data:`~creek.classify.llm.parsing._MAX_TEXTURES` sanitised
        tags. Empty when the section is missing or not a mapping — the
        model said nothing about the axis, which
        :meth:`WeightedFragmentClassification.merge_onto` reads as
        "add nothing", never as "clear what is recorded".
    """
    section = data.get(_TEXTURE_SECTION_KEY)
    if not isinstance(section, dict):
        return []
    return _parse_emotional_texture(section.get(_TEXTURE_LIST_KEY))


def _load_yaml_dict(yaml_text: str) -> dict[str, object]:
    """Parse the YAML payload and assert the documented shape.

    Shared schema validator for the weighted-classification YAML
    surface — used by both the prompt-ontology detector and the
    fragment-level classifier. Mirrors the role
    :func:`creek.classify.llm.parsing.validate_response` plays for the
    single-pick fragment classifier. Strips markdown fences first so
    a model that nests its YAML inside ```yaml ... ``` round-trips
    correctly. Rejects multi-document payloads (a classic
    LLM-output-spoofing vector) and any top-level keys outside
    :data:`_ALLOWED_TOP_LEVEL_KEYS`.

    Args:
        yaml_text: The YAML body extracted from the LLM response.

    Returns:
        The parsed dict.

    Raises:
        ValueError: On multi-document payloads, non-dict roots, or
            unexpected top-level keys.
    """
    text = _strip_code_fences(yaml_text)
    try:
        docs = list(yaml.safe_load_all(text))
    except yaml.YAMLError as exc:
        msg = f"Invalid YAML in weighted-classification response: {exc}"
        raise ValueError(msg) from exc
    if len(docs) > 1:
        msg = f"multi-document YAML response rejected ({len(docs)} documents)"
        raise ValueError(msg)
    parsed: object = docs[0] if docs else None
    if not isinstance(parsed, dict):
        msg = f"Expected YAML dict, got {type(parsed).__name__}"
        # TRY004 would have us raise TypeError, but ValueError matches
        # the documented schema-validation contract on this helper and
        # on every caller; switching to TypeError would break the
        # documented Raises section without functional benefit.
        raise ValueError(msg)  # noqa: TRY004
    keys = {str(k) for k in parsed}
    extras = keys - _ALLOWED_TOP_LEVEL_KEYS
    if extras:
        msg = (
            "unexpected top-level keys in weighted-classification response: "
            f"{sorted(extras)}"
        )
        raise ValueError(msg)
    return {str(k): v for k, v in parsed.items()}


class WeightedFragmentClassification(BaseModel):
    """Weighted ontology profile attached to a :class:`Fragment`.

    Mirrors :class:`creek.classify.prompt.PromptOntology` minus the
    ``prompt`` field, plus :attr:`confidences` — author stance is
    undefined for an operator-supplied essay seed, so the prompt-level
    twin deliberately stops one dimension short (see
    :func:`creek.classify.prompt.parse_prompt_ontology_response`).
    Each dimension is a tuple of :class:`WeightedDimension` entries
    sorted weight-descending so the heaviest signal sits at index 0.

    Every dimension defaults to the empty tuple, which is what lets a
    profile written by an older release round-trip: a ``weighted:``
    frontmatter block persisted before :attr:`confidences` existed
    still validates, and reads back as "the model said nothing about
    author stance" (#1309).

    Lives on :attr:`Fragment.weighted` as ``WeightedFragmentClassification |
    None``; ``None`` means "no weighted detection ran" (legacy
    fragments). When set, the legacy single-pick fields
    (:attr:`Fragment.frequency`, :attr:`Fragment.wavelength`,
    :attr:`Fragment.voice`) can be derived from the top weighted pick
    per dimension via :meth:`to_legacy`, or merged over a fragment's
    existing classification via :meth:`merge_onto`; the reverse
    widening lives in :meth:`from_single_pick`.

    Pydantic BaseModel rather than a frozen dataclass (the
    :class:`PromptOntology` shape) so the field plugs into
    :class:`Fragment` without bespoke serialiser plumbing — the
    Pydantic v2 default of round-tripping ``tuple[<dataclass>, ...]``
    through ``model_dump(mode="json")`` / ``model_validate`` is
    sufficient.
    """

    model_config = ConfigDict(frozen=True)

    frequencies: tuple[WeightedDimension[Frequency], ...] = ()
    phases: tuple[WeightedDimension[Phase], ...] = ()
    modes: tuple[WeightedDimension[Mode], ...] = ()
    orientations: tuple[WeightedDimension[Orientation], ...] = ()
    dosages: tuple[WeightedDimension[Dosage], ...] = ()
    voice_registers: tuple[WeightedDimension[VoiceRegister], ...] = ()
    confidences: tuple[WeightedDimension[Confidence], ...] = ()
    emotional_texture: tuple[str, ...] = ()
    """Free-form texture tags this response named (issue #1208).

    The one dimension here that is *not* weighted, because the axis is
    not a pick from a vocabulary: ``emotional_texture`` is free-form
    tags naming how a fragment feels, seeded by
    :data:`~creek.classify.llm.prompts.EMOTIONAL_TEXTURE_VOCABULARY`
    but not bounded by it. Sanitised and capped by
    :func:`~creek.classify.llm.parsing._parse_emotional_texture`, the
    same function the single-pick path uses, so the two paths cannot
    normalise the same tag differently — which they must not, since the
    consumer that pays for the axis
    (the wavelength report's texture cloud) counts exact spellings
    across fragments classified by either path.

    Like every other dimension here this holds *this response's* verdict,
    not the fragment's accumulated record; :meth:`merge_onto` unions the
    two.
    """
    overall_confidence: float = 0.0
    reasoning: str = ""

    @classmethod
    def from_single_pick(
        cls,
        fragment: Fragment,
    ) -> WeightedFragmentClassification:
        """Widen a legacy single-pick :class:`Fragment` into weighted form.

        Each non-``UNCLASSIFIED`` legacy field becomes a single
        :class:`WeightedDimension` entry; the primary frequency gets
        weight 1.0 and each secondary frequency gets
        :data:`_LEGACY_SECONDARY_WEIGHT`. ``UNCLASSIFIED`` fields are
        dropped so :meth:`to_legacy` can distinguish "unset" from
        "explicitly classified as unclassified".

        :attr:`VoiceClassification.confidence` round-trips since
        #1309: it widens onto :attr:`confidences` and collapses back
        out of it, so the author-stance evidence the INTIMATE privacy
        escalation reads survives a weighted pass.

        The following legacy state does **not** round-trip back via
        :meth:`to_legacy` (documented limitations):

        * :attr:`WavelengthClassification.color` is **not** carried
          across; :meth:`to_legacy` recomputes it from the top
          frequency via :data:`_FREQUENCY_TO_COLOR`.
        * :attr:`WavelengthClassification.descriptor` is a free-form
          string with no weighted analogue; :meth:`to_legacy` returns
          ``""``.

        Both limitations are properties of :meth:`to_legacy`, which is
        a *pure collapse* of this profile and knows nothing of the
        fragment it came from. On a real classification run the loss
        does not occur, because the engine goes through
        :meth:`merge_onto`, which layers the collapse over the
        fragment's existing classification and so leaves a descriptor
        (or any other field the profile is silent about) standing.

        Args:
            fragment: A Pydantic ``Fragment`` instance.

        Returns:
            A :class:`WeightedFragmentClassification` reflecting every
            non-``UNCLASSIFIED`` legacy field on the input.
        """
        frequencies = _widen_frequency(fragment.frequency)
        phases = _widen_single(fragment.wavelength.phase, Phase)
        modes = _widen_single(fragment.wavelength.mode, Mode)
        orientations = _widen_single(fragment.wavelength.orientation, Orientation)
        dosages = _widen_single(fragment.wavelength.dosage, Dosage)
        voice_registers = _widen_optional(fragment.voice.voice_register, VoiceRegister)
        confidences = _widen_optional(fragment.voice.confidence, Confidence)

        return cls(
            frequencies=frequencies,
            phases=phases,
            modes=modes,
            orientations=orientations,
            dosages=dosages,
            voice_registers=voice_registers,
            confidences=confidences,
        )

    def to_legacy(
        self,
    ) -> tuple[FrequencyClassification, WavelengthClassification, VoiceClassification]:
        """Collapse weighted tuples back into legacy single-pick form.

        The top entry per dimension becomes the legacy single pick;
        remaining frequencies become :attr:`FrequencyClassification.secondary`.
        Empty tuples collapse to ``UNCLASSIFIED`` so a default-empty
        :class:`WeightedFragmentClassification` round-trips to the
        same default-empty legacy classifications.

        This is a **pure collapse**: it sees only this profile, so
        every dimension the profile is silent about comes back as that
        field's "not determined" default. Assigning the result onto a
        fragment wholesale therefore erases whatever that fragment
        already knew — use :meth:`merge_onto` instead, which is the
        operation the classify engine actually performs (#1309).

        See :meth:`from_single_pick` for the documented limitations
        (color is recomputed; descriptor is dropped). Voice confidence
        is **not** among them any more: it collapses out of
        :attr:`confidences`, so the evidence the INTIMATE privacy
        escalation reads survives the weighted path exactly as it does
        the single-pick one.

        Returns:
            A 3-tuple of ``(FrequencyClassification,
            WavelengthClassification, VoiceClassification)`` ready to
            assign back onto a :class:`Fragment`.
        """
        primary, secondary = _split_frequencies(self.frequencies)
        phase = _top_value(self.phases, Phase.UNCLASSIFIED)
        mode = _top_value(self.modes, Mode.UNCLASSIFIED)
        orientation = _top_value(self.orientations, Orientation.UNCLASSIFIED)
        dosage = _top_value(self.dosages, Dosage.UNCLASSIFIED)
        voice_register = _top_value_optional(self.voice_registers)
        # No weight floor, deliberately: the single-pick path applies
        # none, so a floor here would make the weighted path *less*
        # likely to surface a confessional+conviction verdict than the
        # legacy one — the forbidden direction for a privacy control.
        confidence = _top_value_optional(self.confidences)
        color = _FREQUENCY_TO_COLOR.get(primary, Color.UNCLASSIFIED)

        return (
            FrequencyClassification(primary=primary, secondary=secondary),
            WavelengthClassification(
                phase=phase,
                mode=mode,
                orientation=orientation,
                dosage=dosage,
                color=color,
                descriptor="",
            ),
            VoiceClassification(
                voice_register=voice_register,
                confidence=confidence,
            ),
        )

    def merge_onto(self, fragment: Fragment) -> Fragment:
        """Layer this profile's derived legacy fields over a fragment.

        The operation the classify engine performs when a weighted run
        succeeds: persist the profile itself to
        :attr:`Fragment.weighted`, and update the legacy single-pick
        fields *only where the profile actually spoke*. Replacing them
        wholesale from :meth:`to_legacy` — which this method
        deliberately does not do — destroys the fragment's prior
        ``voice.confidence`` and ``wavelength.descriptor``/``mode``,
        which on the privacy path means erasing the very evidence the
        INTIMATE escalation reads (#1309).

        Precondition: this is only ever reached with a profile the model
        genuinely produced. Every soft-failure mode — whitespace-only
        body, provider unavailable, transport error, malformed YAML —
        returns before the call site is reached
        (:func:`~creek.classify.classify_engine._classify_one_weighted`,
        #1330/#1358). That is what licenses the rule below: a dimension
        this profile is silent about means "the model detected nothing
        here", never "the call died", so deferring to the fragment's
        prior evidence is always the right reading.

        The rule itself is no longer local to this method:
        :func:`~creek.classify.evidence.layer_determined_over` holds the
        single implementation, now shared with the rule classifier's own
        layering step (#1331), so the two paths cannot drift apart.

        Args:
            fragment: The fragment being classified, carrying whatever
                classification a previous run or the rule classifier
                already established.

        Returns:
            A copy of ``fragment`` with ``weighted`` set to this
            profile and its legacy classification merged, not replaced.
        """
        freq, wave, voice = self.to_legacy()
        # What makes this a merge rather than a replacement is THE
        # ``exclude_defaults`` INVARIANT, documented in full on
        # :func:`~creek.classify.evidence.layer_determined_over` — which
        # is now the one implementation this path and the rules path
        # (#1331) both call. Read it there before "simplifying" either
        # call site back into the defect.
        update: dict[str, object] = {
            "weighted": self,
            "wavelength": layer_determined_over(
                prior=fragment.wavelength,
                determined=wave,
            ),
            "voice": layer_determined_over(prior=fragment.voice, determined=voice),
            # Issue #1208: ``emotional_texture`` is a list, so it merges as a
            # UNION rather than through ``layer_determined_over`` — a
            # weighted run must never be able to delete a tag the
            # single-pick run or the operator recorded. The union is
            # ``_merge_textures``, the same function the single-pick path
            # calls, which preserves the recorded side verbatim and caps
            # only what a classification may *add*. A profile silent about
            # the axis contributes an empty candidate list, which is a
            # no-op rather than a clear.
            "emotional_texture": _merge_textures(
                fragment.emotional_texture.copy(),
                list(self.emotional_texture),
            ),
        }
        # THE FREQUENCY ASYMMETRY: frequency is replaced wholesale when
        # the profile has any frequencies (so stale secondaries from an
        # earlier verdict are cleared rather than accumulating), and
        # skipped entirely when it has none (so a signal-free profile
        # does not wipe the rule classifier's output). The asymmetry is
        # deliberate: ``FrequencyClassification.secondary`` is a list,
        # and a list cannot be merged field-wise the way the scalar
        # wavelength and voice axes can.
        if self.frequencies:
            update["frequency"] = freq
        return fragment.model_copy(update=update)


# ---- Adapter helpers -------------------------------------------------------


# Canonical frequency → Spiral-Dynamics colour mapping. Mirrored from
# the prompt-template constants in :mod:`creek.classify.llm.prompts`
# but kept local here to avoid pulling the whole prompt-building
# module into adapter code paths. ``test_weighted.py`` includes a
# sync test that asserts the two maps agree, so a rename in one place
# breaks the build at test time rather than silently drifting.
_FREQUENCY_TO_COLOR: dict[Frequency, Color] = {
    Frequency.F1: Color.BEIGE,
    Frequency.F2: Color.PURPLE,
    Frequency.F3: Color.RED,
    Frequency.F4: Color.BLUE,
    Frequency.F5: Color.ORANGE,
    Frequency.F6: Color.GREEN,
    Frequency.F7: Color.YELLOW,
    Frequency.F8: Color.TEAL,
    Frequency.F9: Color.ULTRAVIOLET,
    Frequency.F10: Color.CLEAR_LIGHT,
}


def _widen_frequency(
    legacy: FrequencyClassification,
) -> tuple[WeightedDimension[Frequency], ...]:
    """Widen a legacy frequency classification into weighted entries.

    The primary gets weight 1.0 (or is dropped if ``UNCLASSIFIED``);
    each non-``UNCLASSIFIED`` secondary gets
    :data:`_LEGACY_SECONDARY_WEIGHT`. Duplicates between primary and
    secondaries are deduplicated, preserving the primary's higher
    weight — legacy vaults occasionally list the primary in
    ``secondary`` too.

    Args:
        legacy: The Fragment's ``frequency`` field.

    Returns:
        A weight-descending tuple of weighted frequencies.
    """
    entries: list[WeightedDimension[Frequency]] = []
    seen: set[Frequency] = set()
    primary = _coerce_enum(legacy.primary, Frequency)
    if primary is not None and primary is not Frequency.UNCLASSIFIED:
        entries.append(WeightedDimension(value=primary, weight=_LEGACY_SINGLE_WEIGHT))
        seen.add(primary)
    for raw in legacy.secondary:
        member = _coerce_enum(raw, Frequency)
        if member is None or member is Frequency.UNCLASSIFIED or member in seen:
            continue
        entries.append(
            WeightedDimension(value=member, weight=_LEGACY_SECONDARY_WEIGHT),
        )
        seen.add(member)
    return tuple(entries)


def _widen_single(
    legacy: _DimT | str,
    enum_type: type[_DimT],
) -> tuple[WeightedDimension[_DimT], ...]:
    """Widen a single legacy enum field into a one-entry weighted tuple.

    ``UNCLASSIFIED`` collapses to the empty tuple so :meth:`to_legacy`
    can distinguish "unset" from "explicitly classified as
    unclassified". The legacy field arrives as either an enum member
    (when constructed through Python) or its string value (when
    loaded from YAML with ``use_enum_values=True``); both forms are
    accepted.

    Args:
        legacy: The legacy enum value, possibly serialised as a string.
        enum_type: The target :class:`StrEnum` subclass.

    Returns:
        A single-entry tuple at weight 1.0, or an empty tuple when
        the input is ``UNCLASSIFIED`` / unresolvable.
    """
    member = _coerce_enum(legacy, enum_type)
    unclassified = enum_type("unclassified")
    if member is None or member is unclassified:
        return ()
    return (WeightedDimension(value=member, weight=_LEGACY_SINGLE_WEIGHT),)


def _widen_optional(
    legacy: _DimT | str | None,
    enum_type: type[_DimT],
) -> tuple[WeightedDimension[_DimT], ...]:
    """Widen an optional legacy enum field into a one-entry weighted tuple.

    The counterpart to :func:`_widen_single` for the two
    :class:`VoiceClassification` axes — ``voice_register`` and
    ``confidence`` — whose enums have **no** ``UNCLASSIFIED`` member:
    absence is modelled as ``None`` instead. ``_widen_single`` cannot
    serve them because it calls ``enum_type("unclassified")``, which
    raises :class:`ValueError` on :class:`Confidence` and
    :class:`VoiceRegister`. ``None`` widens to the empty tuple so the
    round-trip distinguishes "no signal on this axis" from "explicitly
    the confessional register" / "explicitly conviction".

    Args:
        legacy: The legacy enum value, possibly serialised as a string
            (Pydantic's ``use_enum_values=True``) or absent (``None``).
        enum_type: The target :class:`StrEnum` subclass.

    Returns:
        A single-entry tuple at weight 1.0, or empty when the input is
        ``None`` / unresolvable.
    """
    if legacy is None:
        return ()
    member = _coerce_enum(legacy, enum_type)
    if member is None:
        return ()
    return (WeightedDimension(value=member, weight=_LEGACY_SINGLE_WEIGHT),)


def _coerce_enum(value: object, enum_type: type[_DimT]) -> _DimT | None:
    """Coerce a Pydantic-loaded legacy enum value back into the enum.

    Pydantic's ``ConfigDict(use_enum_values=True)`` on :class:`Fragment`
    means legacy enum fields come back as raw strings, not enum
    members, after a YAML round-trip. The widening helpers need the
    enum members to compare against ``UNCLASSIFIED`` and to anchor
    :class:`WeightedDimension`'s ``value`` field, so this helper
    normalises both forms.

    Args:
        value: An enum member or its string value.
        enum_type: The target :class:`StrEnum` subclass.

    Returns:
        The matching enum member, or ``None`` for inputs that do not
        round-trip cleanly (an unrelated string, an unrelated enum).
    """
    if isinstance(value, enum_type):
        return value
    if isinstance(value, str):
        try:
            return enum_type(value)
        except ValueError:
            return None
    return None


def _split_frequencies(
    weighted: tuple[WeightedDimension[Frequency], ...],
) -> tuple[Frequency, list[Frequency]]:
    """Split a weighted-frequency tuple into legacy ``(primary, secondary)``.

    The top entry by weight becomes the primary; the rest become
    secondaries in weight-descending order. An empty tuple collapses
    to ``(UNCLASSIFIED, [])``.

    Args:
        weighted: A weight-descending tuple of weighted frequencies.

    Returns:
        ``(primary, secondary)`` ready for
        :class:`FrequencyClassification`.
    """
    if not weighted:
        return Frequency.UNCLASSIFIED, []
    primary = weighted[0].value
    secondary = [entry.value for entry in weighted[1:]]
    return primary, secondary


def _top_value(
    weighted: tuple[WeightedDimension[_DimT], ...],
    default: _DimT,
) -> _DimT:
    """Return the highest-weight entry's value, or ``default`` when empty."""
    if not weighted:
        return default
    return weighted[0].value


def _top_value_optional(
    weighted: tuple[WeightedDimension[_DimT], ...],
) -> _DimT | None:
    """Return the highest-weight entry's value, or ``None`` when empty."""
    if not weighted:
        return None
    return weighted[0].value


# Fragment.weighted's forward reference is resolved at the bottom of
# :mod:`creek.models` via a late import of this module; we do not call
# ``Fragment.model_rebuild`` here ourselves so the rebuild has a single
# source of truth and the import dependency stays models → weighted
# rather than mutually recursive at runtime.


# ---- LLM-driven fragment classifier ----------------------------------------


WEIGHTED_CLASSIFICATION_TEMPLATE: str = (
    """\
You are an ontology-classification assistant for the Creek knowledge
organisation system. The writer has supplied a fragment of their own
content (an essay paragraph, a chat exchange, a journal entry) and
wants it placed on the Creek dimensions — but **with weights** in
[0.0, 1.0] per detected value rather than a single canonical pick.
A fragment that legitimately spans multiple frequencies, multiple
phases, or multiple registers should emit multiple weighted entries.

DIMENSIONS:

1. **Frequencies** (APTITUDE F1-F10):
__FREQUENCY_BLOCK__

2. **Wavelength Phase**: rising, peaking, withdrawal, diminishing, \
bottoming_out, restoration

3. **Engagement Mode**: inhabit, express, collaborate, integrate, absorb

4. **Orientation**: do, feel, do_feel

5. **Dosage**: medicine, toxic, ambiguous

6. **Voice Register**: confessional, analytical, playful, prophetic, \
instructional, raw, conversational

7. **Confidence**: musing, exploring, forming, settled, conviction
   — the AUTHOR'S STANCE TOWARD THEIR OWN CLAIM, as evidenced in the
   text. Score how firmly the writer holds what they are saying
   ("maybe I'm just tired" is musing; "this is who I am" is
   conviction). This is NOT your certainty about the classification —
   see ``overall_confidence`` below for that.

8. **Emotional Texture**: up to three short tags naming how this
   fragment *feels*, not what it is about. This dimension is NOT
   weighted — emit a plain list of tags. Prefer this seed vocabulary,
   so that tags recur across fragments instead of being unique to each
   one: __TEXTURE_BLOCK__. A free-form tag is allowed when none of
   these fit, but reach for the seed list first. Where the fragment
   holds an unresolved contradiction, do NOT resolve it — tag it
   ``paradox``. Omit the section entirely rather than inventing a tag
   for a fragment with no clear texture.

Wavelength Color (Spiral Dynamics) is anchored to the primary
frequency for downstream visualisation only — you do not need to
score it here. Canonical vocabulary, for reference: __COLOR_BLOCK__.
The canonical frequency→color mapping is:
__FREQUENCY_COLOR_BLOCK__

PROTOCOL:

Step 1 — Reason briefly. Walk through which frequencies the fragment
activates and why, then phases, modes, orientation, dosage, register,
and the author's confidence in their own claim. Two to four sentences.

Step 2 — Emit your classification as YAML inside a fenced ```yaml ... ```
block. Only list dimension values you genuinely detect; omit entries
that would have weight < 0.05 rather than padding the YAML. Use this
exact schema (no extra top-level keys):

```yaml
frequencies:
  - value: F3
    weight: 0.8
  - value: F5
    weight: 0.4
phases:
  - value: rising
    weight: 0.6
modes:
  - value: express
    weight: 0.5
orientations:
  - value: do_feel
    weight: 0.7
dosages:
  - value: toxic
    weight: 0.6
  - value: medicine
    weight: 0.3
voice_registers:
  - value: analytical
    weight: 0.5
confidences:
  - value: exploring
    weight: 0.6
texture:
  emotional: [wonder, restlessness]
overall_confidence: 0.7
```

``overall_confidence`` is your honest self-rating of the whole
classification. Calibrate to the FEAT-017 threshold of {threshold:.2f}
— above it means "I would stand behind this classification", below
means "I would defer to a human." Per-dimension weights below this
threshold will be ignored by downstream composition by default.

``overall_confidence`` and ``confidences`` are DIFFERENT QUANTITIES
and must be scored independently: ``overall_confidence`` is how sure
YOU are of this classification, while ``confidences`` is how sure the
AUTHOR is of what they wrote. A hesitant author described with total
certainty is a high ``overall_confidence`` on a ``musing``
``confidences`` entry, and a confident author you can barely read is
the reverse. Never copy one into the other: downstream, a
``conviction`` stance can permanently reclassify a fragment as
private, and that decision is never revisited.

FRAGMENT LEVEL: {level}
FRAGMENT TITLE: {title}

FRAGMENT CONTENT:
{content}
""".replace("__FREQUENCY_BLOCK__", _FREQUENCY_BLOCK)
    .replace("__COLOR_BLOCK__", _COLOR_BLOCK)
    .replace("__FREQUENCY_COLOR_BLOCK__", _FREQUENCY_COLOR_BLOCK)
    .replace("__TEXTURE_BLOCK__", _TEXTURE_BLOCK)
)
"""LLM prompt template for fragment-level weighted classification.

Placeholders:

- ``{threshold}``: ``LLMConfig.unclassified_threshold`` shown to the
  model so it calibrates its self-reported overall confidence
  honestly against the same FEAT-017 floor the single-pick fragment
  classifier uses.
- ``{level}``: the fragment's :class:`FragmentLevel`; surfaces
  whether the model is looking at a sentence-sized atom or a
  whole-document parent so it can scale conviction accordingly.
- ``{title}``: the (sanitised) fragment title.
- ``{content}``: the (sanitised) fragment body.

The Frequency / Colour / Frequency→Colour / emotional-texture blocks
are pulled directly from :mod:`creek.classify.llm.prompts` (the shared
canonical source) so renames or re-glosses in one place reach both this
template and the :data:`creek.classify.prompt.PROMPT_ONTOLOGY_TEMPLATE`.
The texture block matters most for that: the axis's only consumer scores
exact string intersection between fragments, so a seed vocabulary that
differed between the two prompts would quietly stop the weighted path's
fragments from ever linking to the single-pick path's (#1208).
"""


def build_weighted_classification_prompt(
    body: str,
    *,
    title: str = "",
    level: FragmentLevel = "document",
    unclassified_threshold: float,
) -> str:
    """Build the LLM prompt for weighted-classification of a fragment.

    The fragment body and title are attacker-controlled (they originate
    from third-party messages, scraped material, ingested chat logs).
    Each is passed through
    :func:`creek.classify.llm.prompts._sanitise_for_prompt` to
    neutralise YAML-fence and HTML-comment injection and to cap the
    content length before substitution; see SEC-004 for the threat
    model. The threshold value is substituted into the template so
    the LLM calibrates its self-reported confidence against the same
    FEAT-017 floor the legacy single-pick classifier uses.

    Args:
        body: Raw fragment body text.
        title: Optional fragment title; empty string is acceptable.
        level: Structural level the fragment sits at — feeds into the
            prompt so the LLM can scale its conviction appropriately
            for an atom vs. a whole document.
        unclassified_threshold: ``LLMConfig.unclassified_threshold``
            value; shown to the model verbatim with two decimals.

    Returns:
        The fully-formatted prompt string, ready to send to a provider.
    """
    safe_title = _sanitise_for_prompt(title) if title else "(no title)"
    safe_body = _sanitise_for_prompt(body) if body.strip() else "(no content)"
    return WEIGHTED_CLASSIFICATION_TEMPLATE.format(
        threshold=unclassified_threshold,
        level=level,
        title=safe_title,
        content=safe_body,
    )


def parse_weighted_yaml(response: str) -> WeightedFragmentClassification:
    """Parse an LLM response into a :class:`WeightedFragmentClassification`.

    Splits reasoning from YAML, dispatches to per-dimension parsers,
    and assembles the result. This is the shared parser core used by
    both the prompt-ontology detector (which adds a ``prompt`` echo on
    top) and the fragment classifier (which uses the bare result).

    Args:
        response: Raw LLM response text. May include reasoning
            preamble + a fenced ```yaml ... ``` block; both layouts
            are tolerated.

    Returns:
        The parsed :class:`WeightedFragmentClassification`, with the
        reasoning preamble in its ``reasoning`` field and per-dimension
        weighted tuples sorted descending.

    Raises:
        ValueError: When the YAML payload is malformed, multi-document,
            or contains unexpected top-level keys.
    """
    reasoning, yaml_text = _split_reasoning_and_yaml(response)
    data = _load_yaml_dict(yaml_text)
    return WeightedFragmentClassification(
        frequencies=_parse_dimension(data, "frequencies", Frequency),
        phases=_parse_dimension(data, "phases", Phase),
        modes=_parse_dimension(data, "modes", Mode),
        orientations=_parse_dimension(data, "orientations", Orientation),
        dosages=_parse_dimension(data, "dosages", Dosage),
        voice_registers=_parse_dimension(data, "voice_registers", VoiceRegister),
        confidences=_parse_dimension(data, "confidences", Confidence),
        emotional_texture=tuple(_parse_texture_section(data)),
        overall_confidence=_coerce_weight(data.get("overall_confidence")),
        reasoning=reasoning,
    )


@dataclass(frozen=True)
class WeightedClassificationResult:
    """Outcome of a single weighted-profile classification call.

    Attributes:
        classification: The detected weighted ontology profile. When
            the call short-circuits (whitespace-only body, provider
            unavailable, transport error, unparseable payload), this is
            the empty :class:`WeightedFragmentClassification` default.
        succeeded: ``True`` when the LLM actually produced a weighted
            profile; ``False`` when the call short-circuited or failed
            and ``classification`` is the empty default. Lets the engine
            avoid stamping ``classification_method: llm`` on a failed
            call (#1330).
    """

    classification: WeightedFragmentClassification
    succeeded: bool = True


def classify_weighted(
    fragment: IngestedFragment,
    classifier: LLMClassifier,
) -> WeightedClassificationResult:
    """Classify a fragment, returning a weighted ontology profile.

    Fragment-level twin of
    :func:`creek.classify.prompt.detect_ontology`. Same dispatch path
    (:class:`creek.classify.llm.LLMClassifier`), same YAML schema, same
    parser core — only the framing differs. Returns one
    :class:`WeightedFragmentClassification` with tuples sorted
    descending, the model's reasoning preamble, and the model's
    self-reported overall confidence.

    That profile is wrapped in a :class:`WeightedClassificationResult`
    rather than handed back bare because an empty profile is
    indistinguishable from a genuine all-unclassified verdict: a caller
    that cannot tell the two apart stamps a provenance the run did not
    earn (#1330). So the wrapper reports ``succeeded=False`` when the
    provider is unavailable and when the call raises — and equally for
    a whitespace-only body, which short-circuits before the classifier is
    consulted: no LLM ran there either.

    The caller's *classifier* is used as it stands, never rebuilt from its
    configuration: it carries the provider a request-scoped pass must spend,
    and the verdict that a route may not serve this pass at all (#2362).

    Args:
        fragment: The fragment (paired with its body via
            :class:`IngestedFragment`) to classify.
        classifier: The classifier to ask. One that is unavailable is never
            dialled.

    Returns:
        The detected :class:`WeightedFragmentClassification` paired with
        whether an LLM actually produced it. When classification could
        not run the classification is empty (all-zeros) and
        ``succeeded`` is ``False``.

    Raises:
        RequestKeyRejectedError: When the vendor refuses the writer's
            request-scoped key. As on the single-pick path (#1877), every
            further call would be refused too, so it ends the run.
    """
    if not fragment.body.strip():
        return WeightedClassificationResult(
            classification=WeightedFragmentClassification(),
            succeeded=False,
        )

    config = classifier.config
    if not classifier.available:
        logger.warning(
            "LLM provider %r unavailable; returning empty weighted classification",
            config.provider,
        )
        return WeightedClassificationResult(
            classification=WeightedFragmentClassification(),
            succeeded=False,
        )

    # Import inside the function to avoid pulling the heavy classify
    # package into module-load time — :mod:`creek.classify.weighted`
    # is itself imported from :mod:`creek.models` to resolve the
    # ``Fragment.weighted`` forward reference, and a top-level import of
    # :mod:`creek.classify.llm.providers` would deepen the cycle past the
    # partial-load tolerance that today works.
    from creek.classify.llm.providers import (
        PROVIDER_CALL_FAILURES,
        RequestKeyRejectedError,
    )

    failures: tuple[type[Exception], ...] = (
        *PROVIDER_CALL_FAILURES,
        OSError,
        ValueError,
    )
    prompt = build_weighted_classification_prompt(
        body=fragment.body,
        title=fragment.fragment.title,
        level=fragment.fragment.level,
        unclassified_threshold=config.unclassified_threshold,
    )
    try:
        response = classifier.invoke_prompt(prompt)
        parsed = parse_weighted_yaml(response)
    except RequestKeyRejectedError:
        raise
    except failures as exc:
        # ValueError covers malformed YAML and schema violations from
        # the parser; the rest cover provider transport failures. Both
        # report ``succeeded=False`` so the caller can tell a failed call
        # from a genuine all-unclassified verdict and decide whether to
        # proceed without weighted guidance.
        logger.warning(
            "Weighted fragment classification failed (%s); returning empty result",
            type(exc).__name__,
        )
        return WeightedClassificationResult(
            classification=WeightedFragmentClassification(),
            succeeded=False,
        )
    return WeightedClassificationResult(classification=parsed)
