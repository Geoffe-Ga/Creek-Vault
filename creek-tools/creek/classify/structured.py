"""Asking a provider for an answer in a fixed JSON shape (#2432).

A small local model asked for JSON in words often gets the content right and
the brackets wrong: it stops one line before the end, and a strict parser then
refuses all of it. Ollama can hold the model to a JSON schema while it writes,
so the answer is whole whenever it finishes. A provider that can't is asked as
before, and its answer is parsed as strictly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, TypeAlias, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping

    from creek.classify.llm.base import LLMProvider
    from creek.classify.llm.completion import Completion

JSONSchema: TypeAlias = "Mapping[str, object]"
"""A JSON schema, as plain data."""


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


__all__ = ["JSONProvider", "JSONSchema", "complete_json", "object_schema"]
