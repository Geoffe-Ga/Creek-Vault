"""``creek.mine`` MCP tool — surface essay seeds from the vault."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from creek.classify.privacy_filter import recorded_override
from creek.config import CONFIG_LOAD_FAILURES, load_vault_config
from creek.generate.mining import IdeaMiner
from creek.link.embeddings import (
    EMBEDDING_MODEL_UNAVAILABLE_REASON,
    EmbeddingModelUnavailableError,
)
from creek.models import Phase
from creek_mcp.audit import MCPAuditLog
from creek_mcp.config_refusal import config_unavailable_refusal
from creek_mcp.grounding_route import mining_similarity
from creek_mcp.tier_ceiling import TierCeiling, refusal_response, to_privacy_override

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

TOOL_NAME = "creek.mine"
_DEFAULT_LIMIT = 10
_CONFIG_UNAVAILABLE_PREFIX: Final[str] = "mining unavailable: "


def mine_tool(
    *,
    vault_path: Path,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    phase: str = "unclassified",
    limit: int = _DEFAULT_LIMIT,
    consumer: str = "unknown",
) -> dict[str, Any]:
    """Mine essay seeds and return a structured, score-ranked list.

    The ceiling maps onto the existing
    :class:`creek.classify.privacy_filter.PrivacyTierOverride` so
    intimate fragments are excluded at the source — the MCP wrapper
    cannot widen access beyond what the CLI flag would permit. A
    ``limit`` of zero or negative returns every seed.

    Two strategies compare texts in the vault's embedding space (#2162).
    With no embedding model, or a route that cannot be reached, the call is
    refused ``embedding model unavailable`` (published by ``/v1`` as
    ``inference_unavailable``); nothing is mined on a fallback. A vault
    config that cannot load is refused by type name.

    A run above ``open`` is recorded in ``audit/privacy.jsonl`` with the ids
    of the fragments behind its seeds, as ``creek mine`` records its own, and
    so is one that fails part way (#2616).
    """
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={"phase": phase, "limit": limit},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
    )
    override = to_privacy_override(privacy_tier_ceiling)
    try:
        config = load_vault_config(vault_path)
    except CONFIG_LOAD_FAILURES as exc:
        return config_unavailable_refusal(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            prefix=_CONFIG_UNAVAILABLE_PREFIX,
            exc=exc,
        )
    current_phase = Phase(phase)
    try:
        with recorded_override(
            vault_path=vault_path,
            command=TOOL_NAME,
            operator=consumer,
            override=override,
        ) as used:
            seeds = IdeaMiner(
                similarity=mining_similarity(config), privacy_override=override
            ).mine_all(vault_path, current_phase=current_phase)
            used.extend(sorted({fid for s in seeds for fid in s.source_fragments}))
    except EmbeddingModelUnavailableError as exc:
        logger.exception("mining refused as unavailable: %s", type(exc).__name__)
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=EMBEDDING_MODEL_UNAVAILABLE_REASON,
        )
    display = seeds if limit <= 0 else seeds[:limit]
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "total": len(seeds),
        "seeds": [
            {
                "strategy": seed.strategy.value,
                "title": seed.title,
                "score": round(seed.score, 4),
                "source_fragments": list(seed.source_fragments),
            }
            for seed in display
        ],
    }
