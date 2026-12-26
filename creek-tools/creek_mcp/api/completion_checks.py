"""Closed, bounded wire models for checking an entry against tracked habits (#2392)."""

from __future__ import annotations

from typing import Final, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from creek_mcp.api.base import WireModel
from creek_mcp.api.inference import INFERENCE_SOURCE_PATTERN

MAX_COMPLETION_CONTENT_CHARS: Final = 50_000
"""The longest entry one check reads; the pool's prompt cap still applies."""

MAX_COMPLETION_CANDIDATES: Final = 60
"""How many habits and practices one check may be asked about."""

MAX_COMPLETION_QUOTE_CHARS: Final = 500
"""The longest quote a hit may rest on."""

MAX_COMPLETION_FACT_CHARS: Final = 80
"""The longest unit or day phrase a hit may carry."""


class _ClosedModel(WireModel):
    """Unknown fields never become prompt instructions or response extensions."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class CompletionCandidate(_ClosedModel):
    """One habit or practice the caller tracks, addressed by its own ``index``."""

    index: int = Field(ge=0, strict=True)
    name: str = Field(min_length=1, max_length=255)
    kind: Literal["habit", "practice"]
    unit: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_COMPLETION_FACT_CHARS,
        description="What the habit's goal counts; absent for a practice.",
    )


class CompletionCheckRequest(_ClosedModel):
    """One entry, its privacy tier, and the habits and practices to look for."""

    content: str = Field(min_length=1, max_length=MAX_COMPLETION_CONTENT_CHARS)
    tier: Literal["open", "personal", "intimate"]
    candidates: list[CompletionCandidate] = Field(
        min_length=1, max_length=MAX_COMPLETION_CANDIDATES
    )

    @field_validator("content")
    @classmethod
    def not_blank(cls, content: str) -> str:
        """Refuse an entry with no words before a model is constructed."""
        if not content.strip():
            raise ValueError("content must not be blank")
        return content

    @model_validator(mode="after")
    def distinct_indexes(self) -> CompletionCheckRequest:
        """Refuse a list in which one index could mean two habits."""
        if len({candidate.index for candidate in self.candidates}) != len(
            self.candidates
        ):
            raise ValueError("duplicate candidate index")
        return self


class CompletionHit(_ClosedModel):
    """One candidate the writer says they did, resting on their own words."""

    index: int = Field(ge=0, strict=True)
    quote: str = Field(
        min_length=1,
        max_length=MAX_COMPLETION_QUOTE_CHARS,
        description="Verbatim span copied from the entry.",
    )
    amount: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        description="A number the writer stated, never converted or estimated.",
    )
    unit: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_COMPLETION_FACT_CHARS,
        description="The writer's own word for what the amount counts.",
    )
    when: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_COMPLETION_FACT_CHARS,
        description="The writer's own phrase for the day, unresolved.",
    )


class CompletionCheckResponse(_ClosedModel):
    """What a model read in the entry, or that no model read it.

    ``not_checked`` is the answer for an entry whose care signal keeps it from a
    model: it is never spelled as ``checked`` with no hits, which would say the
    writer did none of these things.
    """

    status: Literal["checked", "not_checked"]
    hits: list[CompletionHit]
    inference_source: str | None = Field(
        default=None,
        pattern=INFERENCE_SOURCE_PATTERN,
    )
