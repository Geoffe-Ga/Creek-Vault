"""Asking a provider for an answer in a fixed JSON shape (#2432).

A small local model asked for JSON in words often gets the content right and
the brackets wrong: it stops one line before the end, and a strict parser then
refuses all of it. Ollama can hold the model to a JSON schema while it writes,
so the answer is whole whenever it finishes. A provider that can't is asked as
before, and its answer is parsed as strictly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Protocol, Self, TypeAlias, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping

    from creek.classify.llm.base import LLMProvider
    from creek.classify.llm.completion import Completion

JSONSchema: TypeAlias = "Mapping[str, object]"
"""A JSON schema, as plain data."""

LONGEST_LIMIT: Final[int] = 1_999
"""The highest limit on a text that every version of Ollama takes (#2539).

The library under it repeats a rule at most 2,000 times. Past that, one version
refuses the whole answer, so no note is sorted, and another drops the limit
without a word. 0.30.11 was measured: 1,999 passes and 2,000 doesn't.
"""


@runtime_checkable
class JSONProvider(Protocol):
    """A provider that can be held to a schema."""

    def complete_json(
        self, prompt: str, *, schema: JSONSchema, max_tokens: int | None = None
    ) -> Completion:
        """Send *prompt* and return an answer in *schema*'s shape.

        Args:
            prompt: The whole prompt, which still describes the shape.
            schema: What the answer must look like.
            max_tokens: The answer's ceiling. An answer cut off by it is not
                whole, whatever the schema says.

        Returns:
            The backend's :class:`Completion`.
        """


def complete_json(
    provider: LLMProvider,
    prompt: str,
    *,
    schema: JSONSchema,
    max_tokens: int | None = None,
) -> Completion:
    """Ask *provider* for JSON, holding it to *schema* when it can be held.

    Args:
        provider: Any provider.
        prompt: The whole prompt, which describes the shape in words too.
        schema: What the answer must look like.
        max_tokens: The answer's ceiling, or ``None`` for the provider's own.

    Returns:
        The provider's completion, which the caller still has to parse.
    """
    if isinstance(provider, JSONProvider):
        return provider.complete_json(prompt, schema=schema, max_tokens=max_tokens)
    return provider.complete(prompt, max_tokens=max_tokens)


class ShapedPrompt(str):
    """A prompt that carries the shape of the answer it asks for (#2461).

    It is the text it says, wherever it is sent. The frame that finally calls a
    provider reads :attr:`schema`, so the ones in between, and a test's stand-in
    for the model, need know nothing of it.

    Attributes:
        schema: What the answer must look like.
    """

    __slots__ = ("schema",)

    schema: JSONSchema

    def __new__(cls, text: str, schema: JSONSchema) -> Self:
        """Return *text* with its answer's *schema*."""
        prompt = super().__new__(cls, text)
        prompt.schema = schema
        return prompt


def complete_prompt(
    provider: LLMProvider, prompt: str, *, max_tokens: int | None = None
) -> Completion:
    """Send *prompt*, held to its answer's shape when it carries one.

    Args:
        provider: Any provider.
        prompt: The whole prompt.
        max_tokens: The answer's ceiling, or ``None`` for the provider's own.

    Returns:
        The provider's completion.
    """
    if isinstance(prompt, ShapedPrompt):
        return complete_json(
            provider, prompt, schema=prompt.schema, max_tokens=max_tokens
        )
    return provider.complete(prompt, max_tokens=max_tokens)


def text_schema(longest: int) -> JSONSchema:
    """Return the schema of a text of at most *longest* characters.

    A list says how many entries it may have; this is the same for words. A
    small model rambles now and then, and nothing else stops it before it has
    used up the answer's room, or its time (#2476, #2478).

    A text that needs more than :data:`LONGEST_LIMIT` is given no limit here:
    a lower one would cut it short, and a higher one can lose every answer.
    """
    if longest > LONGEST_LIMIT:
        return {"type": "string"}
    return {"type": "string", "maxLength": longest}


def nullable(schema: JSONSchema) -> JSONSchema:
    """Return the schema of a value in *schema*'s shape, or ``null``."""
    return {"anyOf": [schema, {"type": "null"}]}


def object_schema(properties: Mapping[str, object]) -> JSONSchema:
    """Return the schema of an object that has every one of *properties*.

    Args:
        properties: Each key's own schema, in the order to write them.

    Returns:
        The object's schema.
    """
    return {
        "type": "object",
        "properties": dict(properties),
        "required": list(properties),
    }


__all__ = [
    "LONGEST_LIMIT",
    "JSONProvider",
    "JSONSchema",
    "ShapedPrompt",
    "complete_json",
    "complete_prompt",
    "nullable",
    "object_schema",
    "text_schema",
]
