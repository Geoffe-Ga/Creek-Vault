"""Link embeddings on the writer's own key, until the shared pool is live (#2154).

The owner's decision (2026-11-25): a managed vault links by meaning with the
writer's relayed provider key in the meantime; the attested pool (#1896,
#1899, #1875) stays the later path. This module is that interim route's
client, for the bulk pass behind ``POST /v1/links`` only.

**Which vendors.** Of the two a writer may bring
(:data:`~creek.classify.llm.request_key.REQUEST_KEY_PROVIDERS`), only OpenAI
publishes an embeddings API. Anthropic has none, so an Anthropic key builds no
embedder here (:func:`request_key_embedder` answers ``None``): with no pool
either, the pass reaches the local model, which the managed image cannot load,
and fails ``inference_unavailable`` exactly as a keyless one does. Nothing
stands in for the model.

**What it shares with the pool route** (:mod:`creek.classify.llm.pool_embeddings`):

- **Per-item tier at the chokepoint.** Every item's own tier is asked of
  :func:`~creek.classify.llm.router.refuses_off_device`, the router's one
  definition of "refused", before any request is built. INTIMATE and untiered
  items are dropped there and never reach a body; the linker counts them.
- **No retries, no fallback.** The first failed request stops the pass;
  vectors already returned are kept, so the next pass resumes. A ``401`` or
  ``403`` is :class:`~creek.classify.llm.providers.RequestKeyRejectedError`,
  raised outside the ``except`` block so the SDK error, whose request carries
  the key, is neither chained nor attached as context.
- **A pinned space.** Every vector is tagged with the route and the model id
  (:attr:`RequestKeyEmbedder.space`), so a cache row written here is never
  read as the pool's or the local model's: a later move to the pool re-embeds
  instead of mixing vector spaces.

The key is read only by the SDK client constructor: the request-key client of
:class:`~creek.classify.llm.providers.OpenAIProvider`, deaf to the operator's
environment and to the vault config's ``api_base``. Everything logged here is a
count or an exception type.
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Final

import httpx

from creek.classify.llm.providers import OpenAIProvider, RequestKeyRejectedError
from creek.classify.llm.router import refuses_off_device
from creek.config import LLMConfig
from creek.link.embeddings import EmbeddingSpace

if TYPE_CHECKING:
    from collections.abc import Sequence

    from creek.classify.llm.request_key import RequestKey

logger = logging.getLogger(__name__)

REQUEST_KEY_EMBEDDING_ROUTE_PREFIX: Final[str] = "request_key:"
"""Cache-row route prefix; the vendor follows, e.g. ``request_key:openai``.

The spelling ``inference_source`` uses for a request-keyed answer.
"""

OPENAI_PROVIDER: Final[str] = "openai"
"""The one request-key vendor with an embeddings API."""

OPENAI_EMBEDDING_MODEL: Final[str] = "text-embedding-3-small"
"""The embedding model a writer's OpenAI key is spent on."""

OPENAI_EMBEDDING_DIMENSIONS: Final[int] = 1536
"""That model's native vector length; an answer of any other length is discarded."""

EMBEDDING_REQUEST_KEY_PROVIDERS: Final[tuple[str, ...]] = (OPENAI_PROVIDER,)
"""The request-key vendors this route embeds with; the handshake reports them."""

MAX_BATCH_ITEMS: Final[int] = 128
"""Most texts in one request, well under the vendor's own per-request cap."""

MAX_BATCH_CHARS: Final[int] = 200_000
"""Most characters in one request: a conservative proxy for its token cap."""

REJECTED_KEY_MESSAGE: Final[str] = (
    "OpenAI embeddings call failed: the request-scoped key was refused"
)
"""The fixed message of a rejected key; never the vendor's text or the key."""

_KEY_REJECTED_STATUSES: Final[frozenset[int]] = frozenset({401, 403})
"""Statuses with which a vendor refuses the credential itself."""


def plan_batches(texts: Sequence[str], indices: Sequence[int]) -> list[list[int]]:
    """Split *indices* into batches under both the item and the character cap.

    A single text longer than the character cap is sent alone rather than
    truncated: truncating would embed something the fragment does not say.

    Args:
        texts: Every item's text, by position.
        indices: The admitted positions, in order.

    Returns:
        The batches, in order.
    """
    batches: list[list[int]] = []
    current: list[int] = []
    used = 0
    for index in indices:
        cost = len(texts[index])
        full = len(current) >= MAX_BATCH_ITEMS or used + cost > MAX_BATCH_CHARS
        if current and full:
            batches.append(current)
            current, used = [], 0
        current.append(index)
        used += cost
    if current:
        batches.append(current)
    return batches


def _finite_vector(raw: object) -> list[float] | None:
    """Return *raw* as a pinned-length vector of finite floats, or ``None``."""
    if not isinstance(raw, list) or len(raw) != OPENAI_EMBEDDING_DIMENSIONS:
        return None
    vector: list[float] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        number = float(value)
        if not math.isfinite(number):
            return None
        vector.append(number)
    return vector


def _indexed(row: object, count: int) -> tuple[int, list[float]] | None:
    """Return one answer row's ``(index, vector)``, or ``None`` when unusable."""
    index = getattr(row, "index", None)
    if isinstance(index, bool) or not isinstance(index, int):
        return None
    if not 0 <= index < count:
        return None
    vector = _finite_vector(getattr(row, "embedding", None))
    return None if vector is None else (index, vector)


def parse_answer(answer: object, count: int) -> list[list[float]] | None:
    """Return the *count* vectors an embeddings answer carries, or ``None``.

    Anything unusable — the wrong number of rows, a missing, repeated or
    out-of-range index, a vector of the wrong length, a non-finite component —
    discards the whole answer, as the pool route does: a batch half of whose
    vectors cannot be trusted is not one whose other half can.

    Args:
        answer: The SDK's response object.
        count: How many texts were sent.

    Returns:
        The vectors, in request order, or ``None``.
    """
    rows = getattr(answer, "data", None)
    if not isinstance(rows, list) or len(rows) != count:
        return None
    vectors: list[list[float] | None] = [None] * count
    for row in rows:
        placed = _indexed(row, count)
        if placed is None or vectors[placed[0]] is not None:
            return None
        vectors[placed[0]] = placed[1]
    return [vector for vector in vectors if vector is not None]


class RequestKeyEmbedder:
    """Embed OPEN and PERSONAL texts with the writer's own OpenAI key.

    Built only by :func:`request_key_embedder`, and only for a key a managed
    vault admits. It performs no I/O until :meth:`embed` is called, and it
    holds the key only inside the SDK client it builds then.
    """

    def __init__(self, request_key: RequestKey) -> None:
        """Bind this embedder to *request_key*.

        Args:
            request_key: The writer's OpenAI key.
        """
        self._request_key = request_key

    @property
    def space(self) -> EmbeddingSpace:
        """The vector space every vector this route returns belongs to.

        The vault config's threshold still applies: no threshold has been
        calibrated for this model, so none is pinned.
        """
        return EmbeddingSpace(
            route=REQUEST_KEY_EMBEDDING_ROUTE_PREFIX + OPENAI_PROVIDER,
            model=OPENAI_EMBEDDING_MODEL,
            dimensions=OPENAI_EMBEDDING_DIMENSIONS,
        )

    @staticmethod
    def refuses(tier: object) -> bool:
        """Return whether content of *tier* may never reach the vendor.

        Args:
            tier: The content's privacy tier.

        Returns:
            ``True`` for INTIMATE and for anything untiered.
        """
        return refuses_off_device(tier, OPENAI_PROVIDER)

    def embed(self, items: Sequence[tuple[str, object]]) -> list[list[float] | None]:
        """Return one vector per ``(text, tier)`` item, ``None`` where none came.

        Refused items cost no request; when every item is refused, no client is
        built at all. The first failed batch stops the pass.

        Args:
            items: ``(text, tier)`` pairs.

        Returns:
            Vectors aligned with *items*.

        Raises:
            RequestKeyRejectedError: When the vendor refused the key itself.
        """
        results: list[list[float] | None] = [None] * len(items)
        admitted = [
            i for i, (_text, tier) in enumerate(items) if not self.refuses(tier)
        ]
        if len(admitted) < len(items):
            logger.info(
                "Embedding chokepoint refused %d item(s) by tier",
                len(items) - len(admitted),
            )
        if not admitted:
            return results
        texts = [text for text, _tier in items]
        provider = OpenAIProvider(
            LLMConfig(provider=OPENAI_PROVIDER), request_key=self._request_key
        )
        for batch in plan_batches(texts, admitted):
            vectors = self._send(provider, [texts[index] for index in batch])
            if vectors is None:
                break
            for index, vector in zip(batch, vectors, strict=True):
                results[index] = vector
        return results

    @staticmethod
    def _send(provider: OpenAIProvider, texts: list[str]) -> list[list[float]] | None:
        """Send one batch and return its vectors, or ``None`` to stop the pass.

        Raises:
            RequestKeyRejectedError: On a ``401`` or ``403``, raised after the
                ``except`` block so no SDK error rides along as context.
        """
        import openai  # lazy: the SDK lives in the ``openai`` extra

        rejected = False
        try:
            answer = provider.client.embeddings.create(
                model=OPENAI_EMBEDDING_MODEL, input=texts
            )
        except (openai.OpenAIError, httpx.HTTPError) as exc:
            # The SDK's errors carry the request, whose headers carry the key.
            # Only the type and status are kept; the error itself is dropped.
            status = getattr(exc, "status_code", None)
            rejected = status in _KEY_REJECTED_STATUSES
            logger.warning(
                "Request-keyed embedding batch failed: %s (HTTP %s)",
                type(exc).__name__,
                status if isinstance(status, int) else "-",
            )
            answer = None
        if rejected:
            raise RequestKeyRejectedError(REJECTED_KEY_MESSAGE)
        if answer is None:
            return None
        vectors = parse_answer(answer, len(texts))
        if vectors is None:
            logger.warning("Request-keyed embedding answer was unusable; stopping")
        return vectors


def request_key_embedder(request_key: RequestKey) -> RequestKeyEmbedder | None:
    """Return the embedder *request_key* powers, or ``None`` when it powers none.

    Args:
        request_key: A key the caller has already admitted for this vault.

    Returns:
        A :class:`RequestKeyEmbedder` for an OpenAI key; ``None`` for a vendor
        with no embeddings API.
    """
    if request_key.provider not in EMBEDDING_REQUEST_KEY_PROVIDERS:
        return None
    return RequestKeyEmbedder(request_key)
