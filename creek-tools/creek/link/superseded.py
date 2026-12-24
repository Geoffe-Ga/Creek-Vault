"""Find the cluster pages a later link pass replaced, and archive them (#1381).

An eddy or thread id is a hash of its member ids, so a cluster that gains one
note gets a new id and a new page. The link pass then takes its members' links
off the old page (:func:`creek.link.cluster_names.replaced_links`), and the
page stays on disk with nothing citing it. :func:`archive_superseded_pages`
moves such pages into ``00-Creek-Meta/Archive/``, each under its own vault path.

**Never a delete.** A page may hold words its owner typed. One that is not
byte for byte what Creek wrote stays where it is and is reported.

**Never automatic.** Only ``creek archive-superseded`` calls it, and only with
``--apply`` does it move anything. ``creek process`` and the scheduled passes
do not: moving pages of a person's vault is a step for that person to take.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

import frontmatter

from creek._containment import (
    contained_markdown,
    escaping_child,
    resolves_within,
    survey_markdown,
)
from creek.generate.indexes import GENERATED_INDEX_TYPES
from creek.purge.engine import require_vault_marker
from creek.vault.links import (
    ARCHIVE_RELPARTS,
    extract_wikilinks,
    page_names,
    read_header_meta,
)
from creek.vault.mutations import hold_content_mutation
from creek.vault.page_digest import DIGEST_KEY, is_untouched
from creek.vault.reader import CORPUS_SUBDIRS, FRONTMATTER_LOAD_ERRORS
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

logger = logging.getLogger(__name__)

_CLUSTER_FOLDERS: Final[tuple[tuple[str, str], ...]] = (
    ("02-Threads/Active", "thread"),
    ("02-Threads/Dormant", "thread"),
    ("02-Threads/Resolved", "thread"),
    ("03-Eddies", "eddy"),
)
"""The folders a link pass writes pages to, and the kind of each."""

_CITING_FOLDERS: Final[tuple[str, ...]] = (*CORPUS_SUBDIRS, "10-Liminal")
"""Every folder that can hold a fragment, the tombed and unnamed included."""

_MEMBERSHIP_ID: Final[dict[str, re.Pattern[str]]] = {
    kind: re.compile(rf"{kind}-[0-9a-f]{{8}}") for kind in ("eddy", "thread")
}
"""The shape of an id hashed from a cluster's members, by kind."""


@dataclass
class SupersededReport:
    """What one run found. Every page is named by its vault path.

    Attributes:
        archived: Pages moved or, on a dry run, that would be.
        edited: Pages left because their owner changed them.
        unproven: Pages left because they carry no digest, so an edit could
            not be told.
        unreadable: Notes that could not be read. What they cite is unknown,
            so with any of these no page is called superseded.
    """

    archived: list[str] = field(default_factory=list)
    edited: list[str] = field(default_factory=list)
    unproven: list[str] = field(default_factory=list)
    unreadable: int = 0


def archive_superseded_pages(vault_path: Path, *, apply: bool) -> SupersededReport:
    """Archive (or, unless *apply*, list) the cluster pages nothing cites.

    Args:
        vault_path: The vault root.
        apply: Whether to move the pages. Without it nothing changes.

    Returns:
        What was moved, and what was left and why.

    Raises:
        ValueError: When *vault_path* is not a Creek vault, or its archive is
            a link out of it.
        ContentMutationBusyError: When another writer holds the vault.
        OSError: When a move fails. Pages already moved stay moved, and a
            re-run picks up the rest.
    """
    require_vault_marker(vault_path)
    _require_archive_inside(vault_path)
    report = SupersededReport()
    with hold_content_mutation(vault_path):
        cited, report.unreadable = _cited_names(vault_path)
        if report.unreadable:
            return report
        writer = VaultWriter(vault_path=vault_path)
        for page, page_id, kind in list(_cluster_pages(vault_path)):
            if not cited.isdisjoint(_fold(name) for name in page_names(page)):
                continue
            relpath = page.relative_to(vault_path).as_posix()
            if DIGEST_KEY not in read_header_meta(page):
                report.unproven.append(relpath)
            elif not is_untouched(page.read_bytes()) or (
                apply and writer.archive_page(page, page_id, kind) is None
            ):
                report.edited.append(relpath)
            else:
                report.archived.append(relpath)
    logger.info(
        "Superseded pages (%s): %d archived, %d edited, %d unproven",
        "applied" if apply else "dry run",
        len(report.archived),
        len(report.edited),
        len(report.unproven),
    )
    return report


def _require_archive_inside(vault_path: Path) -> None:
    """Refuse an archive that a symlink takes out of the vault.

    Args:
        vault_path: The vault root.

    Raises:
        ValueError: When a page would be written outside *vault_path*.
    """
    resolved_vault = vault_path.resolve()
    for folder, _kind in _CLUSTER_FOLDERS:
        archive = vault_path.joinpath(*ARCHIVE_RELPARTS, folder)
        if not resolves_within(archive, resolved_vault):
            msg = f"{'/'.join(ARCHIVE_RELPARTS)} is a link that leaves the vault."
            raise ValueError(msg)


def _cluster_pages(vault_path: Path) -> Iterator[tuple[Path, str, str]]:
    """Yield each page whose id is a membership hash, with its id and kind.

    A page or folder that is a symlink is passed over: what it points at is
    not Creek's to move. So is a generated index, whatever id it carries.

    Args:
        vault_path: The vault root.
    """
    for folder, kind in _CLUSTER_FOLDERS:
        root = vault_path / folder
        if root.is_symlink() or root.parent.is_symlink():
            continue
        for page in contained_markdown(root):
            meta = read_header_meta(page)
            page_id = meta.get("id")
            if (
                meta.get("type") not in GENERATED_INDEX_TYPES
                and isinstance(page_id, str)
                and _MEMBERSHIP_ID[kind].fullmatch(page_id)
                and not page.is_symlink()
            ):
                yield page, page_id, kind


def _cited_names(vault_path: Path) -> tuple[set[str], int]:
    """Return every page name a fragment cites, and how many were unreadable.

    Args:
        vault_path: The vault root.

    Returns:
        The names, case-folded, from ``eddies:``, ``threads:`` and the body;
        then the number of notes that could not be read or that a symlink
        takes out of their folder.
    """
    cited: set[str] = set()
    unreadable = 0
    resolved_vault = vault_path.resolve()
    for folder in _CITING_FOLDERS:
        root = vault_path / folder
        if escaping_child(root, resolved_vault):
            unreadable += 1
            continue
        survey = survey_markdown(root)
        unreadable += survey.refused
        for note in survey.files:
            try:
                post = frontmatter.load(note)
            except FRONTMATTER_LOAD_ERRORS as exc:
                logger.warning("Cannot read %s (%s)", note, type(exc).__name__)
                unreadable += 1
                continue
            cited.update(_fold(name) for name in _citations(post))
    return cited, unreadable


def _citations(post: frontmatter.Post) -> Iterator[str]:
    """Yield each page name one note cites."""
    for key in ("eddies", "threads"):
        value = post.metadata.get(key)
        for entry in value if isinstance(value, list) else [value]:
            yield next(iter(extract_wikilinks(str(entry))), str(entry))
    yield from extract_wikilinks(post.content)


def _fold(name: str) -> str:
    """Return *name* as links are compared: Obsidian ignores case."""
    return name.strip().casefold()
