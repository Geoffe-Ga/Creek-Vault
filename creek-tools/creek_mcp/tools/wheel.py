"""``creek.wheel`` MCP tool — per-frequency balance read for the Map (#752).

Exposes a *balance-shaped* read of the classified corpus: how full or thin each
APTITUDE frequency is, so Adepthood's Map can render the wheel of wholeness
rather than a linear ladder. Every frequency F1-F10 is always present (thin ones
at zero) and each carries a normalised ``share`` so the client can draw balance,
not ranking.

Read-only and LLM-free. The ``privacy_tier_ceiling`` is enforced for real (unlike
``creek.report``): above-ceiling fragments are excluded from the tally via
``tier_within_override``. An empty (new-user) vault yields a complete all-zero
wheel with no special-casing. The tally is read from the sidecar index (#2200),
so a request opens no fragment file.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

from creek.classify.privacy_filter import tier_within_override
from creek.generate.indexes import CANONICAL_FREQUENCY_NAMES
from creek.models import Frequency, PrivacyTier
from creek.vault.reader import iter_vault_fragments
from creek_mcp.audit import MCPAuditLog
from creek_mcp.tier_ceiling import TierCeiling, to_privacy_override
from creek_mcp.vault_index import FRAGMENTS_SUBDIR, read_through_index

if TYPE_CHECKING:
    from pathlib import Path

    from creek.classify.privacy_filter import PrivacyTierOverride
    from creek.vault.index import VaultIndex

TOOL_NAME = "creek.wheel"


def _bucket(primary: str) -> Frequency:
    """Return the wheel bucket of a primary frequency, failing closed.

    ``Fragment.frequency.primary`` is a bare string at runtime
    (``use_enum_values=True``), so it is coerced back to :class:`Frequency`;
    anything unrecognised falls into :attr:`Frequency.UNCLASSIFIED` (fail
    closed to "not a real frequency" rather than guessing a bucket).
    """
    try:
        return Frequency(primary)
    except ValueError:
        return Frequency.UNCLASSIFIED


def _indexed_counts(
    index: VaultIndex, override: PrivacyTierOverride
) -> Counter[Frequency]:
    """Tally the index's ``01-Fragments`` rows: no fragment file is opened (#2200)."""
    return Counter(
        _bucket(row.primary_frequency)
        for row in index.iter(subtree=FRAGMENTS_SUBDIR)
        if tier_within_override(PrivacyTier(row.privacy_tier), override)
    )


def _walked_counts(
    vault_path: Path, override: PrivacyTierOverride
) -> Counter[Frequency]:
    """Tally by walking ``01-Fragments``: the answer when the index cannot give it."""
    return Counter(
        _bucket(str(fragment.frequency.primary))
        for _path, fragment, _body, _meta in iter_vault_fragments(
            vault_path / FRAGMENTS_SUBDIR
        )
        if tier_within_override(fragment.privacy_tier, override)
    )


def _frequency_counts(
    vault_path: Path, override: PrivacyTierOverride
) -> Counter[Frequency]:
    """Tally fragments by primary frequency, excluding above-ceiling content.

    Read from the sidecar index; the walk answers only when the index cannot
    (:func:`creek_mcp.vault_index.read_through_index`). The index holds the
    model's ``privacy_tier`` and ``frequency.primary`` exactly as the walk
    reads them, so the tally is the walk's.
    """
    return read_through_index(
        vault_path,
        lambda index: _indexed_counts(index, override),
        lambda: _walked_counts(vault_path, override),
    )


def wheel_tool(
    *,
    vault_path: Path,
    privacy_tier_ceiling: TierCeiling = TierCeiling.OPEN,
    consumer: str = "unknown",
) -> dict[str, Any]:
    """Return a per-frequency balance map over the (ceiling-filtered) corpus.

    Args:
        vault_path: Vault root.
        privacy_tier_ceiling: Admission ceiling — fragments above it are excluded
            from the tally.
        consumer: Free-form consumer id for the audit log.

    Returns:
        ``{status, tool, tier_ceiling, total_classified, unclassified, wheel}``
        where ``wheel`` is an ordered ``{F1..F10: {name, count, share}}`` map.
        ``share`` is the fraction of *classified* fragments at that frequency
        (``0.0`` for every frequency when the corpus is empty).
    """
    MCPAuditLog(vault_path).append(
        tool=TOOL_NAME,
        args={},
        tier_ceiling=privacy_tier_ceiling,
        consumer=consumer,
        created_path=None,
        created_tier=None,
        affected_fragment_ids=[],
    )

    override = to_privacy_override(privacy_tier_ceiling)
    counts = _frequency_counts(vault_path, override)
    classified = sum(counts.get(code, 0) for code in CANONICAL_FREQUENCY_NAMES)

    wheel = {
        code.value: {
            "name": CANONICAL_FREQUENCY_NAMES[code],
            "count": counts.get(code, 0),
            "share": (counts.get(code, 0) / classified) if classified else 0.0,
        }
        for code in CANONICAL_FREQUENCY_NAMES
    }
    return {
        "status": "ok",
        "tool": TOOL_NAME,
        "tier_ceiling": privacy_tier_ceiling.value,
        "total_classified": classified,
        "unclassified": counts.get(Frequency.UNCLASSIFIED, 0),
        "wheel": wheel,
    }
