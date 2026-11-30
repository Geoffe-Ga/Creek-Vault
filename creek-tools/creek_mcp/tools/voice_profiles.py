"""The voice pass behind ``POST /v1/voice-profiles`` (#2153).

Runs :func:`creek.generate.voice.run_voice_pass` — the same two halves
``creek report --type voice`` runs: the per-register profiles under
``07-Voice/`` and the ranked exemplar copies under
``07-Voice/Register-Samples/``, including the deletion of copies whose fragment
left the corpus — and reports what it did in **counts only**. A sample's stem is
a fragment id and its body is the fragment verbatim, so neither a path nor a
name crosses this boundary, and the audit entry names no fragment either.

It is not an MCP tool. The ``creek.report`` tool's ``voice`` type still writes
profiles alone; that surface's persistence is #1204's decision. This module is
the ``/v1`` job's tool, built to the rules ``creek.link`` follows:

* **The content-mutation lock.** The pass reads every fragment's privacy tier
  and writes ``07-Voice``, and a classification pass rewrites those tiers
  under :func:`~creek.vault.mutations.hold_content_mutation`. Reading them
  outside that lock could copy a fragment's body into the samples tree from a
  tier that is already stale, so the whole pass holds it, and a timed-out
  acquisition is the fixed
  :data:`~creek.vault.mutations.CONTENT_MUTATION_BUSY_REASON` refusal, which
  the job publishes as ``failure_code: "busy"`` (#2075).
* **The caller's ceiling** is the corpus ceiling of both halves (#968),
  additive to the collector's ``allow_intimate`` consent gate, which stays off:
  an ``intimate`` fragment never becomes a sample through this route.
* **An unloadable vault config** is refused by type name
  (:data:`CONFIG_UNAVAILABLE_PREFIX`) before the vault is read, with nothing
  written or audited.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from creek._fslock import VaultLockTimeoutError
from creek.config import CONFIG_LOAD_FAILURES, load_vault_config
from creek.generate.voice import run_voice_pass
from creek.vault.mutations import (
    CONTENT_MUTATION_BUSY_REASON,
    ContentMutationBusyError,
    hold_content_mutation,
)
from creek_mcp.audit import MCPAuditLog
from creek_mcp.config_refusal import config_unavailable_refusal
from creek_mcp.tier_ceiling import refusal_response, to_privacy_override

if TYPE_CHECKING:
    from pathlib import Path

    from creek_mcp.tier_ceiling import TierCeiling

TOOL_NAME: Final[str] = "creek.voice.profiles"
"""The audit trail's name for one ``/v1`` voice pass."""

CONFIG_UNAVAILABLE_PREFIX: Final[str] = "voice unavailable: "
"""How a refusal for an unloadable vault config opens; a type name follows."""


def voice_profiles_tool(
    *,
    vault_path: Path,
    privacy_tier_ceiling: TierCeiling,
    consumer: str,
) -> dict[str, Any]:
    """Run the voice pass over *vault_path* and return its counts.

    Args:
        vault_path: Vault root.
        privacy_tier_ceiling: The caller's admitted ceiling; the corpus
            ceiling of both halves.
        consumer: Who is calling, for the audit trail.

    Returns:
        ``status: "ok"`` with ``tier_ceiling``, ``profiles``,
        ``samples_written`` and ``samples_removed``; or a ``refused`` response
        whose ``reason`` is :data:`CONTENT_MUTATION_BUSY_REASON` or
        :data:`CONFIG_UNAVAILABLE_PREFIX` plus a type name.
    """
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
        with hold_content_mutation(vault_path):
            summary = run_voice_pass(
                vault_path,
                override=to_privacy_override(privacy_tier_ceiling),
                audience_weighting=config.voice_audience_weighting,
            )
    except (ContentMutationBusyError, VaultLockTimeoutError):
        # The acquisition timing out is the busy refusal (#2087); the bare
        # timeout arm keeps a lock timed out under the hold reading busy too,
        # as creek.link does, rather than becoming a codeless job failure.
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=CONTENT_MUTATION_BUSY_REASON,
        )
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
        affected_fragment_ids=[],
    )
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "profiles": len(summary.profile_paths),
        "samples_written": len(summary.samples_written),
        "samples_removed": len(summary.samples_removed),
    }
