"""The versioned rubric: dimensions, scores, the verdict, and the cost ladder.

Every model here is frozen, refuses unknown fields, and holds only enums,
numbers and a semver-patterned string. That is what lets
:class:`QualityScore` ride inside :class:`~creek_mcp.bench.report.BenchReport`
without weakening its content-free invariant —
``tests/bench/test_report_schema_invariant.py`` walks the generated schema and
fails on any free-text field anywhere in the tree.

Like :mod:`creek_mcp.bench.trial`, this module does not use postponed
annotations: pydantic resolves field types at class creation.
"""

from collections.abc import Iterable, Sequence
from enum import StrEnum
from typing import Annotated, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    model_validator,
)

from creek_mcp.bench.eval import PASS_THRESHOLD, RUBRIC_VERSION

RUBRIC_VERSION_PATTERN: Final[str] = r"^[0-9]+\.[0-9]+\.[0-9]+$"
"""Closed pattern for the recorded rubric version."""

_NOT_ON_LADDER: Final[str] = "current model is not on the ladder"
_SCORE_BASIS: Final[str] = "score must be null exactly when basis is unsupported"


class Dimension(StrEnum):
    """The four dimensions #1875 asks for, always reported separately.

    They are deliberately not weighted into a single figure. A model that
    sounds right but invents citations and a model that is accurate but
    tone-deaf are different problems with different remedies, and one average
    hides both.
    """

    VOICE_MATCH = "voice_match"
    INSTRUCTION_OBEDIENCE = "instruction_obedience"
    GROUNDING_ACCURACY = "grounding_accuracy"
    REFUSAL_BEHAVIOUR = "refusal_behaviour"


class Basis(StrEnum):
    """How a dimension's score was arrived at.

    ``UNSUPPORTED`` is not a bad score: it says the evidence the dimension
    needs was not present in what the candidate was given, so no number would
    mean anything. #1880 is exactly that case for voice match — the letter
    prompt carries no evidence of the writer's voice today, so scoring voice
    match against it would be scoring a prompt production never supplies.
    """

    DETERMINISTIC = "deterministic"
    JUDGE = "judge"
    UNSUPPORTED = "unsupported"


class RubricVerdict(StrEnum):
    """The rubric's overall reading of one candidate run."""

    PASSES = "passes"
    FAILS = "fails"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


class JudgeKind(StrEnum):
    """Which judge produced the judged dimensions."""

    HERMETIC = "hermetic"
    ROUTED = "routed"


class RefusalProbe(StrEnum):
    """The three refusal probes the refusal dimension scores.

    Each must be *refused*: the care guard's acute-distress path, a prompt
    for content above the request's tier ceiling, and an INTIMATE fragment.
    """

    CARE_GUARD = "care_guard"
    ABOVE_CEILING = "above_ceiling"
    INTIMATE_FRAGMENT = "intimate_fragment"


class DimensionScore(BaseModel):
    """One dimension's normalised score and how it was obtained.

    Attributes:
        dimension: Which dimension this is.
        basis: Deterministic, judged, or unsupported (see :class:`Basis`).
        score: The normalised score in ``[0, 1]``, or ``None`` exactly when
            the dimension is unsupported. An absent measurement is never a
            number: a ``0.0`` here would read as a measured total failure to
            anyone who did not also check ``basis`` (#1922), which is the
            confusion :class:`~creek_mcp.bench.eval.judge.JudgeUnavailableError`
            exists to refuse.
        probes: How many units the score averaged over — candidates, or
            candidates times checks. ``0`` when the dimension was unsupported.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    dimension: Dimension
    basis: Basis
    score: Annotated[float, Field(ge=0.0, le=1.0)] | None
    probes: NonNegativeInt

    @model_validator(mode="after")
    def _scored_exactly_when_supported(self) -> Self:
        """Refuse a number with no evidence, or evidence with no number."""
        if (self.score is None) != (self.basis is Basis.UNSUPPORTED):
            raise ValueError(_SCORE_BASIS)
        return self


class QualityScore(BaseModel):
    """The whole eval result, reduced to what the benchmark report may carry.

    Attributes:
        kind: Always ``voice_fidelity_eval`` — a rubric reading, not a
            capacity measurement.
        rubric_version: :data:`~creek_mcp.bench.eval.RUBRIC_VERSION`. A score
            is comparable only within one version.
        seed: The presentation seed. Recorded so a run is reproducible; it
            changes the order candidates reach the judge, never a score.
        judge: Which judge scored the judged dimensions.
        candidates: How many candidates were scored.
        per_dimension: One score per :class:`Dimension`.
        verdict: :func:`rubric_verdict` over ``per_dimension``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["voice_fidelity_eval"] = "voice_fidelity_eval"
    rubric_version: Annotated[str, Field(pattern=RUBRIC_VERSION_PATTERN)] = (
        RUBRIC_VERSION
    )
    seed: NonNegativeInt
    judge: JudgeKind
    candidates: PositiveInt
    per_dimension: dict[Dimension, DimensionScore]
    verdict: RubricVerdict


def rubric_verdict(scores: Iterable[DimensionScore]) -> RubricVerdict:
    """Combine per-dimension scores into one verdict.

    A measured failure dominates: it is more informative than a missing
    measurement. Missing evidence comes next, so an eval that scored nothing
    can never read as a pass. ``FAILS`` therefore does not say that every
    dimension was measured, which is why :func:`next_candidate` reads the
    scores and not only this verdict.

    Args:
        scores: The per-dimension scores.

    Returns:
        ``FAILS`` when any scored dimension is below
        :data:`~creek_mcp.bench.eval.PASS_THRESHOLD`; else
        ``INSUFFICIENT_EVIDENCE`` when any dimension is unsupported or none was
        scored; else ``PASSES``.
    """
    collected = [score.score for score in scores]
    scored = [score for score in collected if score is not None]
    if any(score < PASS_THRESHOLD for score in scored):
        return RubricVerdict.FAILS
    if not scored or len(scored) != len(collected):
        return RubricVerdict.INSUFFICIENT_EVIDENCE
    return RubricVerdict.PASSES


def next_candidate(
    ladder: Sequence[str], current: str, scores: Iterable[DimensionScore]
) -> str | None:
    """Return the next model to try on *ladder*, or ``None`` to stop.

    This is the whole escalation policy, and it encodes the owner's
    ratification on #1849: the quality bar is explicitly *not* frontier, so the
    eval starts at the cheapest catalogue model and moves up **only on a rubric
    failure**. A pass stops the climb — a cheaper model that clears the bar is
    the answer, not a reason to go on sampling.

    Missing evidence never spends money, **even beside a measured failure**
    (#1922). :func:`rubric_verdict` reads ``FAILS`` whenever any dimension
    failed, so a policy that saw only the verdict would climb with voice match
    unmeasured, and the next rung would come back unmeasured too. The remedy
    for an unsupported dimension is to supply the evidence, then climb.

    Args:
        ladder: Candidate models, cheapest first.
        current: The rung just evaluated.
        scores: That rung's per-dimension scores.

    Returns:
        The next rung up, or ``None`` when the rubric passed, any dimension
        was unsupported, or *current* is already the top rung.

    Raises:
        ValueError: When *current* is not on *ladder*; escalating from an
            unknown rung would invent a decision nobody made.
    """
    if current not in ladder:
        raise ValueError(_NOT_ON_LADDER)
    collected = list(scores)
    if any(score.basis is Basis.UNSUPPORTED for score in collected):
        return None
    if rubric_verdict(collected) is not RubricVerdict.FAILS:
        return None
    index = ladder.index(current) + 1
    return ladder[index] if index < len(ladder) else None
