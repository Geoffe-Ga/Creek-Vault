"""``creek.link`` MCP tool — run a single linker stage (FEAT-011).

Wraps :func:`creek.link.link_engine.run_link`. Links land back in
fragment / thread / eddy frontmatter; the tool reports counts only.
``affected_fragment_ids`` stays empty because the linker does not
report per-ID changes back to the caller.

The accepted methods come from :data:`creek.surface_modes.LINK_METHODS`, the
same declaration ``creek link`` reads. Until #1252 this module carried a
retyped copy that had lost ``"threads"``, which put the entire thread half of
#880 — the fix for one thread swallowing 94% of a corpus — out of an MCP
caller's reach, with *"unknown method 'threads'"* as the only symptom.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from creek._fslock import VaultLockTimeoutError
from creek.audit.stage_log import link_stage
from creek.classify.llm.providers import (
    REQUEST_KEY_REJECTED_REASON,
    RequestKeyRejectedError,
)
from creek.config import CONFIG_LOAD_FAILURES, CreekConfig, load_vault_config
from creek.link.cluster_names import (
    ClusterNamer,
    NamingRoute,
    cluster_namer_from_config,
)
from creek.link.embeddings import (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    EmbeddingModelUnavailableError,
)
from creek.link.link_engine import run_link
from creek.surface_modes import LINK_METHODS
from creek.vault.mutations import (
    CONTENT_MUTATION_BUSY_REASON,
    ContentMutationBusyError,
)
from creek_mcp.audit import MCPAuditLog
from creek_mcp.config_refusal import config_unavailable_refusal
from creek_mcp.grounding_route import link_embedder
from creek_mcp.model_pin import (
    build_request_scoped_provider,
    model_pin_enforced,
    pinned_model_serves,
    request_key_admitted,
)
from creek_mcp.stage_recording import record_pass, utc_now
from creek_mcp.tier_ceiling import TierCeiling, refusal_response

if TYPE_CHECKING:
    from pathlib import Path

    from creek._pacing import CpuPacer
    from creek.classify.llm.base import LLMProvider
    from creek.classify.llm.request_key import RequestKey

TOOL_NAME = "creek.link"

CONFIG_UNAVAILABLE_PREFIX: Final[str] = "linking unavailable: "
"""How a refusal for an unloadable vault config opens; a type name follows (#2096).

Public because ``/v1`` maps it: :func:`creek_mcp.httpapi.pipeline.pipeline_refusal_code`
answers it ``503 temporarily_unavailable`` (#2097).
"""

logger = logging.getLogger(__name__)


def link_tool(
    *,
    vault_path: Path,
    method: str = "embeddings",
    rebuild: bool = False,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
    pacer: CpuPacer | None = None,
    request_key: RequestKey | None = None,
) -> dict[str, Any]:
    """Run one linker stage and record it in the stage log (#2124).

    The stage itself is :func:`_link_pass`, whose docstring states the
    refusals and return keys. This wrapper appends one ``linked:<method>``
    line with the outcome the caller is about to be told; an unknown method
    names no stage and records nothing.

    Args:
        vault_path: Vault root to link.
        method: One of :data:`creek.surface_modes.LINK_METHODS`.
        rebuild: Recompute cached artefacts from scratch.
        privacy_tier_ceiling: Recorded for the audit trail.
        consumer: Who is calling, for the audit trail.
        pacer: Holds the pass to a CPU duty cycle, or ``None`` (#2179). The
            ``/v1`` job worker passes one on a managed vault.
        request_key: The writer's relayed provider key (#2154), or ``None``.
            Held in memory for this call only; never audited or returned.

    Returns:
        :func:`_link_pass`'s result, unchanged.
    """
    started_at = utc_now()
    result = _link_pass(
        vault_path=vault_path,
        method=method,
        rebuild=rebuild,
        privacy_tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
        pacer=pacer,
        request_key=request_key,
    )
    stage = link_stage(method)
    if stage is not None:
        record_pass(
            vault_path,
            (stage,),
            result,
            started_at,
            unrecorded_prefixes=(CONFIG_UNAVAILABLE_PREFIX,),
        )
    return result


def _link_pass(
    *,
    vault_path: Path,
    method: str = "embeddings",
    rebuild: bool = False,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
    pacer: CpuPacer | None = None,
    request_key: RequestKey | None = None,
) -> dict[str, Any]:
    """Run a single linker stage and return its counts.

    Linking updates existing artefacts in place. The tier-ceiling
    parameter is recorded for the audit trail; like ``classify`` the
    linker does not produce new tiered content, so the ceiling is not
    a gate here — every caller can re-link, a networked one while no other
    whole-vault pass is running (#1606, enforced by the MCP adapter).

    The response carries the same cluster-health counts ``creek link``
    prints — ``largest_cluster_fragments``, ``clusters_split`` and
    ``oversized_discarded`` — because a discarded fragment is data loss and
    a caller who cannot see it reads a lossy pass as a clean one (#1372).

    Two refusals come after the vault is read and before anything is written
    or audited: a timed-out content lock answers
    :data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON`, and an
    embedding model that cannot load — or a non-local route that refused a
    text (:class:`~creek.link.embeddings.EmbeddingRefusedError`) — answers
    :data:`~creek.link.embeddings.EMBEDDING_MODEL_UNAVAILABLE_REASON` on the
    ``embeddings``, ``eddies`` and ``threads`` stages (#2065). Each stage
    embeds before it writes, so neither leaves a partial pass behind.

    A writer's relayed key (#2154) that its vendor refuses (``401``/``403``)
    stops the pass and answers the fixed
    :data:`~creek.classify.llm.providers.REQUEST_KEY_REJECTED_REASON`; the
    vectors already returned are kept for the next pass.

    A vault config that cannot load is refused before the vault is read, as
    ``linking unavailable: <TypeName>`` (:data:`CONFIG_UNAVAILABLE_PREFIX`,
    #2096), with nothing written or audited.
    """
    if method not in LINK_METHODS:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=(f"unknown method {method!r}; supported: {', '.join(LINK_METHODS)}"),
        )
    # The vault being linked owns its own embeddings/linking knobs (#1409).
    # Narrow on purpose: only the config read is refused by type name (#2096);
    # a ``run_link`` fault below still escapes as the bug it is.
    try:
        config = load_vault_config(vault_path)
    except CONFIG_LOAD_FAILURES as exc:
        return config_unavailable_refusal(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            prefix=CONFIG_UNAVAILABLE_PREFIX,
            exc=exc,
        )
    try:
        summary = run_link(
            vault_path=vault_path,
            config=config,
            method=method,
            rebuild=rebuild,
            # A managed vault embeds through the attested pool (#1904,
            # ADR-0018), else on the writer's relayed key (#2154); everywhere
            # else this is ``None`` and the local sentence-transformer is
            # unchanged.
            embedder=link_embedder(config.model_router, request_key),
            pacer=pacer,
            namer=link_namer(config, request_key),
        )
    except (ContentMutationBusyError, VaultLockTimeoutError):
        # Acquiring the content lock past its wait is ContentMutationBusyError
        # (#2087). The bare-timeout arm is kept on purpose: a lock timeout
        # under the engine's hold still reads busy, as it always has, rather
        # than escaping as a FastMCP error or a /v1 job `internal_error`.
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=CONTENT_MUTATION_BUSY_REASON,
        )
    except RequestKeyRejectedError:
        # Fixed text only: the error carries no key, and nothing else is said.
        logger.warning("link stage %s stopped: request key rejected", method)
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=REQUEST_KEY_REJECTED_REASON,
        )
    except EmbeddingModelUnavailableError as exc:
        # The engine's message names the model, the cache directory and the
        # loader's own error; FastMCP would serve ``str(exc)`` to the client
        # as an ``isError`` result (#2065). The type name goes in the message
        # and the detail rides only the traceback, into the operator log.
        logger.exception(
            "link stage %s refused as unavailable: %s", method, type(exc).__name__
        )
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=EMBEDDING_MODEL_UNAVAILABLE_REASON,
        )
    # Linking updates existing artefacts in place; no new file is
    # produced, so ``created_path`` is omitted per the audit-schema
    # convention documented in docs/mcp.md.
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={"method": method, "rebuild": rebuild},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
        affected_fragment_ids=[],
    )
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "method": summary.method,
        "fragment_count": summary.fragment_count,
        "link_count": summary.link_count,
        # The cluster-health counts ``creek link`` renders on the console
        # (``creek.cli._format_cluster_stats``) and this tool used to drop
        # (#1372). Named rather than cited by line, because a line range in a
        # 5000-line module is wrong the next time anything above it moves. A
        # discard is data loss — those fragments carry no wiki-link at all —
        # so a caller who cannot see it believes the pass succeeded. All three
        # are plain ints on a frozen dataclass of counts
        # (creek/link/link_engine.py:63+): they can never name a fragment, so
        # unlike the ingest advisories they need no ceiling gate.
        "largest_cluster_fragments": summary.largest_cluster_fragments,
        "clusters_split": summary.clusters_split,
        "oversized_discarded": summary.oversized_discarded,
        # A detected eddy or thread whose page never reached disk (#2125). Also
        # a count, and also left for a retry, so the stage log records the
        # pass ``partial`` (creek_mcp.stage_recording) instead of ``ok``.
        "skipped_materialisation": summary.skipped_materialisation,
        # Fragments an off-device route refused by tier and never sent
        # (#2154): skipped, not failed, and a count that names none of them.
        "intimate_skipped": summary.intimate_skipped,
        # Pages written under a structural placeholder because no model could
        # name them (#2159). A refused name step is left for a retry, so the
        # stage log records the pass ``partial``.
        "names_pending": summary.names_pending,
    }


def admitted_by_pin(provider: LLMProvider) -> bool:
    """Return whether the model pin lets *provider* judge vault content.

    Args:
        provider: A built, available naming or voice-judging provider.

    Returns:
        ``True`` outside both pin modes; otherwise only the pinned model at
        its digest (#1849), as for classification.
    """
    return not model_pin_enforced() or pinned_model_serves(provider)


def relayed_key_routes(request_key: RequestKey | None) -> tuple[NamingRoute, ...]:
    """Return the writer's relayed key as a leading model route, if admitted.

    Shared by the link namer (#2159) and the voice judge (#2161): the key's
    vendor is shown OPEN and PERSONAL content only, because each item's own
    tier is asked of the chokepoint before a prompt is built (ADR-0015).

    Args:
        request_key: The writer's relayed key, or ``None``.

    Returns:
        One route for an admitted key, else none.
    """
    if request_key is None or not request_key_admitted(
        request_key.stage_config(), request_key
    ):
        return ()
    return (
        NamingRoute(
            provider=build_request_scoped_provider(request_key),
            provider_name=request_key.stage_config().provider,
        ),
    )


def link_namer(config: CreekConfig, request_key: RequestKey | None) -> ClusterNamer:
    """Return the namer for a link pass on this surface (#2159).

    The writer's relayed key leads when this vault admits it (ADR-0015): its
    vendor names clusters from OPEN and PERSONAL members only, because each
    member's own tier is asked of the chokepoint before a prompt is built. The
    vault's own ``classification`` routes follow, under the model pin. With
    neither, every name is refused and counted in ``names_pending``.

    Args:
        config: The linked vault's configuration.
        request_key: The writer's relayed key, or ``None``.

    Returns:
        The namer; its routes are resolved on first use.
    """
    return cluster_namer_from_config(
        config, admit=admitted_by_pin, leading=relayed_key_routes(request_key)
    )
