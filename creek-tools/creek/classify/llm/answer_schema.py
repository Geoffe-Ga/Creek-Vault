"""The shape of a classification, for a model that can be held to one (#2456).

A small local model that is shown a filled-in answer copies it, and one that
is shown blanks now and then breaks the YAML or makes up a value. Ollama can
keep a model to a JSON schema as it writes, so it is given one: every closed
dimension can only be one of its values, and the reasoning comes first, where
it can still change the answer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, get_args

from creek.classify.structured import JSONSchema, object_schema
from creek.models import (
    Audience,
    Color,
    Confidence,
    Dosage,
    Frequency,
    Mode,
    Orientation,
    Phase,
    PraxisPotential,
    PraxisType,
    VoiceRegister,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

REASONING_KEY: Final[str] = "reasoning"
"""Where the model reasons before it answers. It is no part of the verdict."""

_TEXT: Final[JSONSchema] = {"type": "string"}
_SCORE: Final[JSONSchema] = {"type": "number", "minimum": 0, "maximum": 1}


_PRACTICES: Final[tuple[PraxisType, ...]] = (
    PraxisType.HABIT,
    PraxisType.COMMITMENT,
    PraxisType.INSIGHT,
)
"""The kinds of practice the prompt tells the model about."""


def _one_of(values: Iterable[str]) -> JSONSchema:
    """Return the schema of one of *values*, which may be an enum's."""
    return {"type": "string", "enum": list(values)}


def _up_to(count: int, item: JSONSchema) -> JSONSchema:
    """Return the schema of a list of at most *count* of *item*."""
    return {"type": "array", "items": item, "maxItems": count}


CLASSIFICATION_SCHEMA: Final[JSONSchema] = object_schema(
    {
        REASONING_KEY: _TEXT,
        "frequency": object_schema(
            {
                "primary": _one_of(Frequency),
                "secondary": _up_to(2, _one_of(Frequency)),
            }
        ),
        "wavelength": object_schema(
            {
                "phase": _one_of(Phase),
                "mode": _one_of(Mode),
                "orientation": _one_of(Orientation),
                "dosage": _one_of(Dosage),
                "color": _one_of(Color),
                "descriptor": _TEXT,
            }
        ),
        "voice": object_schema(
            {
                "voice_register": _one_of(VoiceRegister),
                "confidence": _one_of(Confidence),
                "audience": _one_of(get_args(Audience)),
            }
        ),
        "confidence_scores": object_schema(
            {"mode": _SCORE, "orientation": _SCORE, "dosage": _SCORE}
        ),
        "praxis": object_schema(
            {
                "potential": _one_of(PraxisPotential),
                "type": {"anyOf": [_one_of(_PRACTICES), {"type": "null"}]},
            }
        ),
        "texture": object_schema({"emotional": _up_to(3, _TEXT)}),
    }
)
"""What :data:`~creek.classify.llm.prompts.CLASSIFICATION_PROMPT` asks for."""


__all__ = ["CLASSIFICATION_SCHEMA", "REASONING_KEY"]
