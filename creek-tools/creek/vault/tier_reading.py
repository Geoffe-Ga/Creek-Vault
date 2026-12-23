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

DEFAULT_TIER: Final[PrivacyTier] = PrivacyTier.PERSONAL
"""The tier of the owner's own material when they have not marked it."""

UNREADABLE_TIER: Final[PrivacyTier] = PrivacyTier.INTIMATE
"""The tier of a file whose mark cannot be read, or that nobody has vouched for.

Two cases: a ``privacy_tier`` we do not recognise, which is a mark with a typo
in it and may well have been meant as ``intimate``; and an unmarked page that is
not a fragment, which was written *from* fragments and could be quoting an
intimate one.
"""


def undeclared_tier(raw: Mapping[str, object]) -> PrivacyTier:
    """Return the tier a file with no ``privacy_tier`` reads as.

    A fragment is something the owner brought in, so it is ``personal`` until
    they mark it. Anything else fails closed.

    Args:
        raw: The file's front matter. An empty mapping, which is what an
            unparseable header gives, fails closed.

    Returns:
        :data:`DEFAULT_TIER` for a fragment, else :data:`UNREADABLE_TIER`.
    """
    return DEFAULT_TIER if raw.get("type") == "fragment" else UNREADABLE_TIER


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
