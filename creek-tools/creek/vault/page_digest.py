"""Tell a page Creek wrote from one its owner has since edited (#1381).

:class:`~creek.vault.writer.VaultWriter` stamps each thread and eddy page with
the SHA-256 of the page's own bytes, less the line that holds the digest. A page
whose digest still matches has not been edited. A page without one was written
before this existed, or by hand, and nothing can be said about it.

A modification time was the other choice. A sync client, a restore or a copy
moves it without an edit, so it proves nothing.

Creek rewrites pages too: an erasure scrubs them and a redaction masks them.
Each such rewrite goes through :func:`restamp`, so it does not read as an
owner's edit.
"""

from __future__ import annotations

import hashlib
import re
from typing import Final

DIGEST_KEY: Final[str] = "generated_sha256"
"""The frontmatter key that holds the digest."""

_DIGEST_LINE: Final[re.Pattern[bytes]] = re.compile(
    rb"^" + DIGEST_KEY.encode() + rb": ([0-9a-f]{64})\n", re.MULTILINE
)
_FENCE: Final[bytes] = b"---\n"


def stamp(page: bytes) -> bytes:
    """Return *page*, which holds no digest yet, with its digest on top.

    Args:
        page: A page that opens with a frontmatter fence.

    Returns:
        The page with the digest as the first line of its frontmatter.
    """
    digest = hashlib.sha256(page).hexdigest()
    line = f"{DIGEST_KEY}: {digest}\n".encode()
    return _FENCE + line + page.removeprefix(_FENCE)


def is_untouched(page: bytes) -> bool:
    """Return whether *page* is exactly what Creek last wrote.

    Args:
        page: The page's bytes.

    Returns:
        ``False`` for an edited page, and for one with no digest.
    """
    recorded = _DIGEST_LINE.search(page)
    if recorded is None:
        return False
    actual = hashlib.sha256(_without_digest(page)).hexdigest()
    return recorded.group(1).decode() == actual


def restamp(before: bytes, after: bytes) -> bytes:
    """Return *after*, Creek's rewrite of *before*, with its digest kept true.

    An untouched page stays untouched. An edited one loses its digest: it was
    taken over the words the rewrite may just have erased, so keeping it would
    let a guess at them be checked.

    Args:
        before: The page as it was read.
        after: The page as Creek is about to write it.

    Returns:
        The bytes to write. A file that never held a digest is unchanged.
    """
    if _DIGEST_LINE.search(before) is None:
        return after
    bare = _without_digest(after)
    return stamp(bare) if is_untouched(before) else bare


def _without_digest(page: bytes) -> bytes:
    """Return *page* less its digest line."""
    return _DIGEST_LINE.sub(b"", page, count=1)
