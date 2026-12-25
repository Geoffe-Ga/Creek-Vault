"""Keep a copy of each picture and scan where its note can show it (#2436).

A note made from a picture opens with the picture, and one made from a scanned
page with that page. Obsidian shows a file only when the vault holds it, and
most pictures are imported from somewhere else, so those notes opened with a
missing file.

The copy's name is made from the ``source.original_file`` its note records. Two
files called ``photo.png`` in two folders get two copies, importing again writes
over the same one, and an erasure that starts from the note finds it.
"""

from __future__ import annotations

import filecmp
import hashlib
import logging
import shutil
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final

import frontmatter

from creek._fsio import atomic_replace_path
from creek.ingest.images import IMAGE_EXTENSIONS
from creek.ingest.pipeline import resolve_recorded_source, split_out_of_vault_key
from creek.vault.links import link_safe_name
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS

if TYPE_CHECKING:
    from creek.ingest.base import IngestedFragment
    from creek.vault.writer import VaultWriter

logger = logging.getLogger(__name__)

KEPT_RELDIR: Final[PurePosixPath] = PurePosixPath("01-Fragments/Images/Originals")
"""Where the copies are, from the vault's root."""

_KEPT_SUFFIXES: Final[frozenset[str]] = IMAGE_EXTENSIONS | {".pdf"}

_NAME_CHARS: Final[int] = 50
"""How much of a file's own name its copy keeps: any name then fits a disk."""

_TAG_CHARS: Final[int] = 12


def kept_relpath(original_file: str) -> PurePosixPath | None:
    """Return where the copy of a note's picture or scan is kept.

    Args:
        original_file: The note's ``source.original_file``.

    Returns:
        The copy's path from the vault's root, whether or not it is there.
        ``None`` for a file the vault already held, and for any other kind.
    """
    path = PurePosixPath(original_file)
    if (
        split_out_of_vault_key(original_file) is None
        or path.suffix.lower() not in _KEPT_SUFFIXES
    ):
        return None
    name = link_safe_name(path.stem)[:_NAME_CHARS].strip() or "original"
    tag = hashlib.sha256(original_file.encode()).hexdigest()[:_TAG_CHARS]
    return KEPT_RELDIR / f"{name}-{tag}{path.suffix}"


def keep_original(
    item: IngestedFragment,
    source_path: str,
    writer: VaultWriter | None,
    errors: list[str],
) -> IngestedFragment:
    """Copy *item*'s picture or scan into the vault, and show the copy.

    Args:
        item: An incoming note that opens by showing its own file, or any
            other note, which is returned as it is.
        source_path: The file it was read from.
        writer: The run's vault writer, if the vault is set up.
        errors: Told when a copy can't be made. The note is filed all the
            same, and the next import tries again.

    Returns:
        The note, opening with the copy.
    """
    shown = f"![[{Path(source_path).name}"
    kept = kept_relpath(item.fragment.source.original_file or "")
    if writer is None or kept is None or not item.body.startswith(shown):
        return item
    vault_path = writer.vault_path
    try:
        _copy(resolve_recorded_source(source_path, vault_path), vault_path / kept)
        _mend(writer, item, shown, kept.name)
    except OSError as exc:
        logger.warning("A picture was not kept: %s", type(exc).__name__)
        reason = exc.strerror or type(exc).__name__
        name = Path(source_path).name
        errors.append(f"[picture] {name}: its note can't show it yet ({reason})")
        return item
    body = item.body.replace(shown, f"![[{kept.name}", 1)
    return item.model_copy(update={"body": body})


def _copy(source: Path, target: Path) -> None:
    """Put *source*'s bytes at *target*, whole or not at all.

    A copy that is already right isn't touched, so a vault kept in a synced
    folder has nothing to send.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and filecmp.cmp(source, target, shallow=False):
        return
    with atomic_replace_path(target) as scratch:
        shutil.copyfile(source, scratch)


def _mend(writer: VaultWriter, item: IngestedFragment, shown: str, name: str) -> None:
    """Show the copy in a note filed before Creek kept one.

    A picture's note is never written twice, so it would go on opening with a
    file that isn't there. Nothing else in the note changes, and one that can't
    be read is left as it is.
    """
    path = writer.find_fragment(item.fragment.id)
    if path is None:
        return
    try:
        post = frontmatter.load(str(path))
    except FRONTMATTER_LOAD_ERRORS as exc:
        logger.warning("A picture's note can't be read: %s", type(exc).__name__)
        return
    if post.content.startswith(shown):
        body = post.content.replace(shown, f"![[{name}", 1)
        writer.update_fragment(item.fragment, body)


__all__ = ["KEPT_RELDIR", "keep_original", "kept_relpath"]
