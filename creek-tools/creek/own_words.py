"""Which notes hold the owner's own words.

A decision, a paradox, a practice or a plan given up is something the owner did
or thought. An assistant's answer, a friend's message and a copied-out page are in
the vault too, and say nothing about that.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from creek.models import Authorship

if TYPE_CHECKING:
    from creek.models import Fragment

_REFERENCE: Final[str] = "reference"


def is_owners_own(fragment: Fragment) -> bool:
    """Return whether *fragment* holds the owner's own words.

    Args:
        fragment: Any note.

    Returns:
        True for a note the owner wrote and didn't mark as a reference.
    """
    source = fragment.source
    return (
        str(source.author) == Authorship.SELF.value
        and source.author_slug is None
        and str(fragment.representativeness) != _REFERENCE
    )


__all__ = ["is_owners_own"]
