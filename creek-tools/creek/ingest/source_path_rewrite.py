"""Take host paths out of the fragments already on disk (#1596 migration).

``source.original_file`` used to record the absolute path a file was ingested
from, which names the operator's account and folders. Ingest has stored
:func:`~creek.ingest.pipeline.derive_source_key`'s key there since #1575, and
this rewrites the fragments written before that to match.

One field changes. The ``id``, the body, the filename and every other field
stay as they are.

**What the old path was still needed for, and so what is held back.** Two
readers take a fragment's identity from the recorded path, and rewriting it
under them would mint new ids for text the vault already holds:

* A markdown source's id lives in the ingest ledger. The ``pin_ids`` pass has
  to open the source to record it there, and adopting a ledger entry older than
  #953 compares the recorded path itself
  (:func:`~creek.ingest.pipeline.adopt_legacy_ledger_key`). So a markdown
  fragment is rewritten only once a ledger holds *its* id under the *very key*
  about to be written, and a vault that was never pinned is refused whole.
* ``creek ingest --refresh-ai-chat`` splits a merged conversation in two and
  mints both ids from the recorded path, so a fragment it has yet to split
  waits for it.

A fragment held back is listed with what to do. Nothing else reads an id out of
this field: every other source type derives its ids from the file it is reading.
A fragment cut from another one takes its id from that parent.

The run is idempotent, because the key is its own key, and each file is
replaced atomically, so an interrupted run is finished by running it again.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

import frontmatter

from creek._fsio import atomic_rewrite_text
from creek.ingest.ledger import SourceLedger, ledger_dir
from creek.ingest.pin_ids import _FRAGMENT_ROOTS, _MARKDOWN_SUFFIX
from creek.ingest.pipeline import (
    LEDGERED_SOURCE_TYPE,
    derive_source_key,
    unpinned_vault_warning,
)
from creek.ingest.turns import (
    CONVERSATION_PLATFORMS,
    BodyShape,
    split_conversation_body,
)
from creek.models import Authorship
from creek.vault.index import index_fragment_scrubbed
from creek.vault.reader import iter_vault_fragments, load_post_or_raise

if TYPE_CHECKING:
    from pathlib import Path

    from creek.models import Fragment

HELD_NOT_PINNED: Final[str] = (
    "no ledger holds its id for this source; make the source file readable and "
    "run `creek ingest --pin-source-ids`"
)
"""Why a markdown fragment waits: rewriting it now could move its id."""

HELD_MERGED_CHAT: Final[str] = (
    "it still joins your turn and the model's; run `creek ingest "
    "--refresh-ai-chat` first"
)
"""Why a merged conversation waits: its split mints ids from the old path."""


class UnpinnedVaultError(RuntimeError):
    """The vault's markdown ids were never pinned, so nothing was rewritten."""


@dataclass
class SourcePathRewriteResult:
    """Summary of a :func:`rewrite_source_paths` run.

    Attributes:
        examined: Fragments that record a source at all.
        rewritten: Fragments whose recorded path was replaced (or, under
            ``dry_run``, would be).
        held: One line per fragment left alone, naming its file and the reason.
    """

    examined: int = 0
    rewritten: int = 0
    held: list[str] = field(default_factory=list)


def _pinned_ids(vault_path: Path) -> frozenset[tuple[str, str]]:
    """Return every ``(source key, fragment id)`` any ingest ledger records.

    All of them, not markdown's alone: an uploaded ``.md`` is pinned by the
    upload ledger.

    Args:
        vault_path: Vault root.

    Returns:
        The recorded pairs.
    """
    ledgers = [
        SourceLedger.load(vault_path, source=path.stem)
        for path in sorted(ledger_dir(vault_path).glob("*.jsonl"))
    ]
    return frozenset(
        (key, record.fragment_id)
        for ledger in ledgers
        for key in ledger.all_keys()
        if (record := ledger.get(key)) is not None
    )


def _held_because(
    fragment: Fragment,
    body: str,
    source_key: str,
    pinned: frozenset[tuple[str, str]],
) -> str | None:
    """Return why *fragment* must keep its recorded path for now, or ``None``.

    Args:
        fragment: The fragment.
        body: Its stored body.
        source_key: The key that would replace the path.
        pinned: Every recorded ``(source key, fragment id)``.

    Returns:
        One of the ``HELD_*`` reasons, or ``None`` when it is safe to rewrite.
    """
    platform = str(fragment.source.platform)
    if (
        platform in CONVERSATION_PLATFORMS
        and str(fragment.source.author) == Authorship.SELF.value
        and split_conversation_body(platform, body).shape is BodyShape.MERGED
    ):
        return HELD_MERGED_CHAT
    is_markdown = PurePosixPath(source_key).suffix.lower() == _MARKDOWN_SUFFIX
    if (
        is_markdown
        and fragment.parent_id is None
        and (source_key, fragment.id) not in pinned
    ):
        return HELD_NOT_PINNED
    return None


def _rewrite(md_file: Path, source_key: str) -> None:
    """Replace ``source.original_file`` in *md_file* with *source_key*.

    Args:
        md_file: The fragment file.
        source_key: The key to record.
    """
    post = load_post_or_raise(md_file)
    existing = post.metadata.get("source")
    # A validated fragment always carries a mapping here; see ``pin_ids``.
    source: dict[str, object] = dict(existing) if isinstance(existing, dict) else {}
    source["original_file"] = source_key
    post.metadata["source"] = source
    atomic_rewrite_text(md_file, frontmatter.dumps(post))
    index_fragment_scrubbed(md_file)


def rewrite_source_paths(
    vault_path: Path, *, dry_run: bool = False
) -> SourcePathRewriteResult:
    """Replace every recorded host path with the key ingest records today.

    Everything is decided before anything is written, so a refused vault is an
    untouched one.

    Args:
        vault_path: Vault root.
        dry_run: When ``True``, decide and count but write nothing.

    Returns:
        What was, or would be, rewritten and what was held back.

    Raises:
        UnpinnedVaultError: When a markdown fragment has a path to rewrite and
            the vault's markdown ledger is empty. Nothing is written.
    """
    pinned = _pinned_ids(vault_path)
    result = SourcePathRewriteResult()
    safe: list[tuple[Path, str]] = []
    unpinned = False
    for relparts in _FRAGMENT_ROOTS:
        for md_file, fragment, body, _raw in iter_vault_fragments(
            vault_path.joinpath(*relparts)
        ):
            recorded = fragment.source.original_file
            if not recorded:
                continue
            result.examined += 1
            source_key = derive_source_key(recorded, vault_path)
            if source_key == recorded:
                continue
            reason = _held_because(fragment, body, source_key, pinned)
            if reason is None:
                safe.append((md_file, source_key))
                continue
            unpinned |= reason is HELD_NOT_PINNED
            result.held.append(f"{md_file}: {reason}")
    warning = unpinned_vault_warning(LEDGERED_SOURCE_TYPE, vault_path)
    if unpinned and warning is not None:
        raise UnpinnedVaultError(warning)
    result.rewritten = len(safe)
    if not dry_run:
        for md_file, source_key in safe:
            _rewrite(md_file, source_key)
    return result
