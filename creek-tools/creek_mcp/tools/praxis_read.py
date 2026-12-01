"""``creek.praxis.read`` MCP tool — the vault's practices and where each came from.

``04-Praxis`` pages reached a caller only as the three ``related_praxis`` a
reflection carries. This tool lists them (``path=None``) or reads one, shaped
like ``creek.drafts.read``: one reader per folder family.

**Posture: GATED** through :func:`creek_mcp.praxis_pages.admit_praxis_page`,
the one praxis admission: a page is served only when its own
``privacy_tier`` stamp and every fragment it was derived from are within the
caller's ceiling. The listing silently omits anything else; a read of a
missing, symlinked, opaque or above-ceiling page gets the generic above-ceiling
refusal, byte for byte the same, so a guessed path is no oracle. A path of any
other shape gets one fixed reason before the filesystem is touched.

**Derivation.** Every entry says whether the model judged the source a
practice (``derivation.potential``) and chose its cadence
(``derivation.cadence``); ``keyword_derived`` counts the listed pages with
either judgment not provably the model's. See :mod:`creek_mcp.praxis_pages`.

**Audit.** Logged first, with ``has_path`` only, never the path.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from creek_mcp.audit import MCPAuditLog
from creek_mcp.praxis_pages import (
    list_admitted,
    read_admitted_path,
    well_formed_path,
)
from creek_mcp.read_gate import GENERIC_ABOVE_CEILING_REASON
from creek_mcp.tier_ceiling import TierCeiling, refusal_response

if TYPE_CHECKING:
    from pathlib import Path

    from creek_mcp.praxis_pages import AdmittedPraxis

TOOL_NAME: Final[str] = "creek.praxis.read"

PATH_REASON: Final[str] = (
    "path must name a .md file directly under 04-Praxis/Daily, "
    "04-Praxis/Seasonal or 04-Praxis/Situational"
)


def praxis_read_tool(
    *,
    vault_path: Path,
    path: str | None = None,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
) -> dict[str, Any]:
    """List the admitted praxis pages, or return one page.

    Args:
        vault_path: Root of the Obsidian vault.
        path: A vault-relative path from a listing, or ``None`` to list.
        privacy_tier_ceiling: The caller's ceiling.
        consumer: Identifier recorded in the MCP audit log.

    Returns:
        A listing ``{status, tool, tier_ceiling, keyword_derived, pages}``
        (``empty`` when nothing is admitted); one page ``{status: "ok", tool,
        tier_ceiling, page: {<entry fields>, markdown}}`` — nested, because
        an entry's own ``status`` is the page's lifecycle status; or a
        content-free refusal.
    """
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={"has_path": path is not None},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
    )
    if path is None:
        pages = list_admitted(vault_path, privacy_tier_ceiling)
        return {
            "status": "ok" if pages else "empty",
            "tool": TOOL_NAME,
            "tier_ceiling": privacy_tier_ceiling.value,
            "keyword_derived": sum(page.derivation.keyword for page in pages),
            "pages": [_entry(page) for page in pages],
        }
    if not well_formed_path(path):
        return refusal_response(
            tool=TOOL_NAME, ceiling=privacy_tier_ceiling, reason=PATH_REASON
        )
    page = read_admitted_path(vault_path, path, privacy_tier_ceiling)
    if page is None:
        return refusal_response(
            tool=TOOL_NAME,
            ceiling=privacy_tier_ceiling,
            reason=GENERIC_ABOVE_CEILING_REASON,
        )
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "page": _entry(page) | {"markdown": page.body},
    }


def _entry(page: AdmittedPraxis) -> dict[str, Any]:
    """Render one admitted page's listing fields."""
    return {
        "path": page.path,
        "cadence": page.cadence,
        "praxis_type": page.praxis_type,
        "status": page.status,
        "title": page.title,
        "excerpt": page.excerpt,
        "sources": [{"id": src.id, "title": src.title} for src in page.sources],
        "derivation": {
            "potential": page.derivation.potential,
            "cadence": page.derivation.cadence,
        },
    }
