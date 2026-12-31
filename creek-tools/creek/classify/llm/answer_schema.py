"""The shape of a classification, for a model that can be held to one (#2456).

A small local model that is shown a filled-in answer copies it, and one that
is shown blanks now and then breaks the YAML or makes up a value. Ollama can
keep a model to a JSON schema as it writes, so it is given one: every closed
dimension can only be one of its values, and the reasoning comes first, where
it can still change the answer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, get_args

from creek.classify.structured import (
    LONGEST_LIMIT,
    JSONSchema,
    object_schema,
    text_schema,
)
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

EXPLANATION_KEY: Final[str] = "explanation"
"""Where the model says, in plain words, what a stated practice is."""

EXPLANATION_MAX_CHARS: Final[int] = 240
"""The most of an explanation that is kept: two short sentences.

What a page's excerpt holds, so a reader of one gets all of it.
The schema allows more, so that a longer one is cut on a word here and not
in the middle of one there.
"""

SHOWN_KEY: Final[str] = "shown"
"""Where the model copies the writer's words about themselves, before a phase.

``qwen3:8b`` called a guide to sharpening a knife ``peaking``, also when it was
told what the word means. Asked first for the words that show it, it has a way
to say that there are none (#2581).
"""

_SCORE: Final[JSONSchema] = {"type": "number", "minimum": 0, "maximum": 1}


NO_PRACTICE: Final[tuple[str, ...]] = ("event", "feeling", "idea")
"""What a fragment is when no reader could take a practice from it.

``llama3.2:3b``, asked only how much of a practice a note holds, found one in
every note, three days on the couch included. Asked first what the note is, it
has a name for the ones that hold none.
"""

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
        REASONING_KEY: text_schema(LONGEST_LIMIT),
        "frequency": object_schema(
            {
                "primary": _one_of(Frequency),
                "secondary": _up_to(2, _one_of(Frequency)),
            }
        ),
        "wavelength": object_schema(
            {
                SHOWN_KEY: text_schema(200),
                "phase": _one_of(Phase),
                "mode": _one_of(Mode),
                "orientation": _one_of(Orientation),
                "dosage": _one_of(Dosage),
                "color": _one_of(Color),
                "descriptor": text_schema(200),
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
                "type": _one_of((*NO_PRACTICE, *_PRACTICES)),
                "potential": _one_of(PraxisPotential),
                EXPLANATION_KEY: text_schema(400),
            }
        ),
        "texture": object_schema({"emotional": _up_to(3, text_schema(60))}),
    }
)
"""What :data:`~creek.classify.llm.prompts.CLASSIFICATION_PROMPT` asks for.

The limits on its texts are what ends an answer that rambles: a local
classification has no output ceiling, because a model that thinks first would
run into one. ``llama3.2:3b``, asked 60 times, wrote 176 to 2,674 characters of
reasoning, half of them under 900 (#2476). Reasoning that reaches its limit is
cut there and the answers follow; nobody is shown it.
"""


__all__ = [
    "CLASSIFICATION_SCHEMA",
    "EXPLANATION_KEY",
    "EXPLANATION_MAX_CHARS",
    "NO_PRACTICE",
    "REASONING_KEY",
    "SHOWN_KEY",
]
