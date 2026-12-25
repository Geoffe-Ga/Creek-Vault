"""Which notes a model has already answered "no" about, and as they stood then.

A report that asks a model about every note keeps one of these beside its
folder. A note whose text is unchanged is not sent again; an edited one is.
Only the noes are kept: a yes becomes a note in the vault, and that note is the
record. A ledger holds fragment ids and digests, never prose.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from pathlib import Path

STATE_RELDIR: Final[tuple[str, str]] = ("00-Creek-Meta", "State")
"""The vault-relative folder every ledger lives in."""


def text_digest(text: str) -> str:
    """Return the fingerprint a ledger keeps of the text a model read."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_ledger(vault_path: Path, filename: str) -> dict[str, str]:
    """Return the fragments a model already answered "no" about, by id.

    A missing or unreadable ledger is empty: the cost is asking again, never
    skipping a fragment nobody judged.

    Args:
        vault_path: Root of the Obsidian vault.
        filename: The ledger's name in :data:`STATE_RELDIR`.

    Returns:
        Fragment id to the digest of the text the model read.
    """
    path = vault_path.joinpath(*STATE_RELDIR, filename)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(k): str(v) for k, v in loaded.items()}


def write_ledger(vault_path: Path, filename: str, ledger: dict[str, str]) -> None:
    """Persist *ledger*.

    Args:
        vault_path: Root of the Obsidian vault.
        filename: The ledger's name in :data:`STATE_RELDIR`.
        ledger: Fragment id to text digest.
    """
    path = vault_path.joinpath(*STATE_RELDIR, filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2, sort_keys=True), encoding="utf-8")
