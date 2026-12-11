"""Which embedding route grounds a managed vault's reflections (#1904, ADR-0018).

Release decision R4-4 wires the attested pool's embedding model for writers who
do **not** bring their own key; ADR-0018 records it as an amendment of
ADR-0004 for managed vaults only. This module is the one place that decision
is made, and it is made from configuration alone — no dial — because it runs
before grounding, and grounding runs before the generation provider is built.

The rule, in order:

1. **Not a managed vault** — the local sentence-transformer, exactly as
   ADR-0004 keeps it. Self-hosted vaults are untouched.
2. **A writer's key that will answer this request** — the local route,
   unchanged. With a writer's key the vendor answers and the pool is never
   dialled (ADR-0016 R9, T10); grounding is no exception.
3. **Generation for this tier does not resolve to the pool** — the local
   route. An INTIMATE reflection is redirected local by the router, and its
   grounding stays where its answer is made. This is also what keeps the
   published ``inference_source`` truthful (T15): pool embeddings are only
   ever spent on a request whose answer the pool itself gives, so the one
   label names the one destination every byte went to.
4. **Otherwise the attested pool** — when the Machine pins a pool destination
   and the operator's manifest pins an attested embedding model. When either
   is missing, the vendor offered no attested embedding model or the pin
   cannot be read: :class:`GroundingUnavailableError`, and the reflection is
   ungrounded (ADR-0016 Q2 option (iii)) with nothing sent anywhere.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from creek.classify.llm.consent import is_managed_vault
from creek.classify.llm.pool_boundary import pool_url_configured
from creek.classify.llm.pool_embeddings import PoolEmbedder, PoolEmbeddingPin
from creek.classify.llm.request_key_embeddings import request_key_embedder
from creek.classify.llm.router import NON_INTIMATE_ROUTE, IntimateRoutingError
from creek.generate.mining_similarity import MiningSimilarity
from creek.link.embeddings import EmbeddingLinker
from creek_mcp.model_package import ModelPackageError, configured_manifest
from creek_mcp.model_pin import request_key_admitted

if TYPE_CHECKING:
    from collections.abc import Mapping

    from creek.classify.llm.request_key import RequestKey
    from creek.classify.llm.router import ModelRouter
    from creek.config import CreekConfig
    from creek.link.embeddings import TextEmbedder
    from creek.models import PrivacyTier

POOL_PROVIDER: Final[str] = "pool"
"""The ``LLMConfig.provider`` string of the shared inference pool."""

_NO_POOL: Final[str] = "no pool destination is pinned; grounding withheld"
_NO_PIN: Final[str] = "no attested embedding model is pinned; grounding withheld"
_BAD_MANIFEST: Final[str] = "the model package cannot be loaded; grounding withheld"


class GroundingUnavailableError(RuntimeError):
    """The pool was chosen for grounding but its embedding pin cannot be met.

    Every message is fixed and content-free. Raising — rather than returning
    the local route — is the point: ADR-0016 Q2's fallback is option (iii),
    ungrounded, so a pool-routed request whose pin fails is not quietly
    grounded some other way.
    """


def pinned_embedding(environ: Mapping[str, str] | None = None) -> PoolEmbeddingPin:
    """Return the attested embedding pin this Machine's manifest declares.

    Args:
        environ: Environment to read; ``os.environ`` when omitted.

    Returns:
        The pin.

    Raises:
        GroundingUnavailableError: When no pool destination is pinned, the
            manifest cannot be loaded, or it pins no embedding model.
    """
    if not pool_url_configured(environ):
        raise GroundingUnavailableError(_NO_POOL)
    try:
        manifest = configured_manifest(environ)
    except ModelPackageError as exc:
        raise GroundingUnavailableError(_BAD_MANIFEST) from exc
    if manifest is None or manifest.embedding is None:
        raise GroundingUnavailableError(_NO_PIN)
    pin = manifest.embedding
    return PoolEmbeddingPin(
        model_name=pin.model_name,
        dimensions=pin.dimensions,
        similarity_threshold=pin.similarity_threshold,
        runtime_inventory_digest=pin.runtime_inventory_digest,
    )


def _generation_on_pool(router: ModelRouter, tier: PrivacyTier) -> bool:
    """Return whether *tier*'s generation stage resolves to the pool.

    Configuration only: :meth:`ModelRouter.resolve` builds no provider and
    dials nothing. A tier the router refuses outright has no pool answer.
    """
    try:
        return router.resolve("generation", tier).provider == POOL_PROVIDER
    except IntimateRoutingError:
        return False


def grounding_embedder(
    router: ModelRouter,
    tier: PrivacyTier,
    request_key: RequestKey | None = None,
    environ: Mapping[str, str] | None = None,
) -> PoolEmbedder | None:
    """Return the embedder that grounds a *tier* request, ``None`` for local.

    Args:
        router: The served vault's model router.
        tier: The request's routing tier.
        request_key: The writer's request-scoped key, or ``None``.
        environ: Environment to read; ``os.environ`` when omitted.

    Returns:
        The attested pool's embedder, or ``None`` to keep the local route.

    Raises:
        GroundingUnavailableError: When the pool is the route but its pin
            cannot be met; the caller grounds nothing.
    """
    if not is_managed_vault(environ):
        return None
    if request_key is not None and request_key_admitted(
        request_key.stage_config(), request_key, environ
    ):
        return None
    if not _generation_on_pool(router, tier):
        return None
    return PoolEmbedder(pinned_embedding(environ))


def link_embedder(
    router: ModelRouter,
    request_key: RequestKey | None = None,
    environ: Mapping[str, str] | None = None,
) -> TextEmbedder | None:
    """Return the embedder for a managed vault's bulk pass, ``None`` for local.

    The bulk pass behind ``POST /v1/links`` resolves its route in this order
    (#2154):

    1. **The attested pool**, by the keyless rule, asked for the route every
       non-INTIMATE tier shares. A pin that cannot be met is no pool.
    2. **The writer's relayed key**, when the vault admits it (a managed vault
       only, :func:`~creek_mcp.model_pin.request_key_admitted`) and its vendor
       publishes an embeddings API — OpenAI's; an Anthropic key powers none
       (:func:`~creek.classify.llm.request_key_embeddings.request_key_embedder`).
    3. **Otherwise ``None``**, the local sentence-transformer. The managed
       image installs no ``embeddings`` extra, so there that route cannot load
       a model and every embedding stage reaches
       :class:`~creek.link.embeddings.EmbeddingModelUnavailableError`, which
       ``creek.link`` answers with the fixed ``embedding model unavailable``
       refusal and ``/v1`` publishes as ``inference_unavailable``. No local
       fallback is invented, and the operator's own key is never spent.

    Each fragment's own tier still reaches the chokepoint inside whichever
    embedder is chosen, so an INTIMATE title is never sent on either route.

    Args:
        router: The vault's model router.
        request_key: The writer's request-scoped key, or ``None``.
        environ: Environment to read; ``os.environ`` when omitted.

    Returns:
        The pool's or the writer-keyed embedder, or ``None`` for local.
    """
    try:
        pool = grounding_embedder(router, NON_INTIMATE_ROUTE, None, environ)
    except GroundingUnavailableError:
        pool = None
    if pool is not None:
        return pool
    if request_key is not None and request_key_admitted(
        request_key.stage_config(), request_key, environ
    ):
        return request_key_embedder(request_key)
    return None


def mining_similarity(
    config: CreekConfig, environ: Mapping[str, str] | None = None
) -> MiningSimilarity:
    """Return the embedding space ``creek.mine`` and ``creek.draft`` mine in (#2162).

    The same route as the bulk link pass (:func:`link_embedder`, without a
    writer's key): the attested pool on a managed vault, else the local
    sentence-transformer, at that space's calibrated threshold. A managed
    image with no pool cannot load a local model, so mining there refuses
    ``embedding model unavailable`` rather than falling back to anything.

    Args:
        config: The vault's configuration.
        environ: Environment to read; ``os.environ`` when omitted.

    Returns:
        The miner's embedding space.
    """
    embedder = link_embedder(config.model_router, None, environ)
    return MiningSimilarity.of_linker(
        EmbeddingLinker(config.embeddings, embedder=embedder)
    )
