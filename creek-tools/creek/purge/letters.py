"""Which vault-written letters go when a past note does (#2530).

A letter is a Voice Draft the vault wrote. It may speak of any past note it was
shown, in words no reference scrub can find, so it records every one of them in
``saved_from.contributing_fragments`` and goes when one of them does. A note
filed in the same folder by ``creek save`` lists contributing fragments too. It
is the owner's own keeping, holds no ``voice_draft`` block, and gets only the
ordinary scrub.

This module only decides. :class:`~creek.purge.engine.PurgeEngine` owns the
walk, the containment check, the dry run and the counts.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    import frontmatter

LETTER_RELDIR: Final[Path] = Path("11-Other-Authors", "ai-as-user")
"""The folder holding every Voice Draft. A test holds it to the writer's own."""


def letter_was_shown(post: frontmatter.Post, fragment_id: str) -> bool:
    """Whether *post* is a letter that was shown the note *fragment_id*.

    Args:
        post: A page under :data:`LETTER_RELDIR`.
        fragment_id: The id of the fragment being purged.

    Returns:
        ``True`` when the page is a Voice Draft that lists the fragment.
    """
    provenance = post.get("saved_from")
    if not isinstance(provenance, Mapping) or "voice_draft" not in post:
        return False
    shown = provenance.get("contributing_fragments")
    return isinstance(shown, list) and fragment_id in shown
