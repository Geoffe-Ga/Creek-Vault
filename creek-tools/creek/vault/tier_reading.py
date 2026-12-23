"""The one rule for a vault file's declared privacy tier (#2291).

Three readers answer "what tier does this file declare?":

- :func:`creek.classify.privacy_filter.fragment_tier`, off a validated fragment;
- :func:`creek_mcp.tier_ceiling.frontmatter_tier`, off a page's raw header;
- the index's ``declared_tier`` column (:mod:`creek.vault.index`).

They live in three layers, and a file they read differently is a leak at
whichever one reads it lower. The rule therefore sits below all of them, in
``creek.vault``, which both ``creek.classify`` and ``creek_mcp`` may import.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from creek.models import PrivacyTier

if TYPE_CHECKING:
    from collections.abc import Mapping

UNDECLARED_TIER: Final[PrivacyTier] = PrivacyTier.INTIMATE
"""What a file that names no tier, or none we recognise, reads as: fail closed.

Not the model's ``unclassified`` default. That one ranks with ``personal``
(#961), so reading a missing key through the model would admit a file nobody
has vouched for at ``ceiling=personal``.
"""


def declares_tier(raw: Mapping[str, object]) -> bool:
    """Return whether *raw* front matter names a privacy tier at all.

    Args:
        raw: A file's front matter, before any model default is applied.

    Returns:
        ``False`` when ``privacy_tier`` is absent, null or empty.
    """
    value = raw.get("privacy_tier")
    return value is not None and value != ""


def parse_tier(value: object) -> PrivacyTier | None:
    """Return the tier *value* names, or ``None`` when it names none.

    Args:
        value: A front matter ``privacy_tier``, exactly as read from disk.

    Returns:
        The tier, or ``None`` for a value the vocabulary does not hold.
    """
    try:
        return PrivacyTier(str(value))
    except ValueError:
        return None
