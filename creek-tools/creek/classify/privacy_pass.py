"""The privacy tier a classify pass may write, which is only ever a missing one.

A fragment's tier is the owner's to set. What they bring in is filed as
``personal`` (:mod:`creek.ingest.intake`) and stays there until they mark it, so
a pass has one job left: a fragment written before that rule may still say
``unclassified``, or nothing, and every fragment must leave a pass with a real
tier, because the per-tier router reads it to keep ``intimate`` text off cloud
providers (#666, #876, ADR-0003).

Creek used to raise tiers by itself: a journal source, a list of recovery words,
or a model's reading of the voice as confessional made a fragment ``intimate``,
and an essay or a named Discord channel made one ``open``. The owner ended that
on 2026-12-23. A tier already on record is never touched here, so a fragment
raised under the old rule stays where it is until the owner lowers it.

No vault, no I/O, no model: everything here is a pure function of the fragment
and the front matter already on disk.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from creek.models import PrivacyTier
from creek.vault.tier_reading import DEFAULT_TIER, declares_tier

if TYPE_CHECKING:
    from collections.abc import Mapping

    from creek.models import Fragment


PRIVACY_TIER_KEY: Final[str] = "privacy_tier"
"""Frontmatter key carrying a fragment's :class:`~creek.models.PrivacyTier`."""


_ESCALATION_RANK: Final[dict[PrivacyTier, int]] = {
    PrivacyTier.UNCLASSIFIED: -1,
    PrivacyTier.OPEN: 0,
    PrivacyTier.PERSONAL: 1,
    PrivacyTier.INTIMATE: 2,
}
"""Restrictiveness ordering for :func:`escalate` — higher wins a merge.

``UNCLASSIFIED`` sits *below* ``OPEN`` here because it is the absence of a
decision, not a decision: merging it against any real tier must yield the real
one. Deliberately distinct from
:data:`creek.classify.privacy_filter._TIER_RANK`, which ranks ``UNCLASSIFIED``
**at** ``PERSONAL`` because it answers a different question: "how cautiously
must a *reader* treat content nobody has vouched for?"
"""


def needs_tier(raw: Mapping[str, object]) -> bool:
    """Return whether *raw* frontmatter still owes the fragment a tier.

    Args:
        raw: The fragment's frontmatter, exactly as read from disk.

    Returns:
        ``True`` when ``privacy_tier`` is absent, empty or ``unclassified``. Any
        other value is a decision a pass must not overwrite.
    """
    if not declares_tier(raw):
        return True
    return raw[PRIVACY_TIER_KEY] == PrivacyTier.UNCLASSIFIED.value


def escalate(current: PrivacyTier, candidate: PrivacyTier) -> PrivacyTier:
    """Return the more restrictive of *current* and *candidate*.

    Used where two *declarations* meet, such as an import's tier and the one in
    a file's own front matter. Symmetric by construction, so the caller's
    argument order can never decide that an ``intimate`` mark is dropped.

    Args:
        current: One declared tier.
        candidate: The other.

    Returns:
        Whichever ranks higher on ``open < personal < intimate``.
    """
    if _ESCALATION_RANK[candidate] > _ESCALATION_RANK[current]:
        return candidate
    return current


def assign_tier(fragment: Fragment, raw: Mapping[str, object]) -> Fragment:
    """Give *fragment* the default tier if *raw* says it has none.

    Args:
        fragment: The fragment. Never mutated.
        raw: Its frontmatter as read from disk.

    Returns:
        The same object when a tier is on record, else a copy at
        :data:`~creek.vault.tier_reading.DEFAULT_TIER`.
    """
    if not needs_tier(raw):
        return fragment
    return fragment.model_copy(update={PRIVACY_TIER_KEY: DEFAULT_TIER})
