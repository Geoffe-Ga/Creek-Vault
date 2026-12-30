"""Shared helpers for fragment-driven test files.

Each engine test (classify, link, review) needs to seed a vault with a
real fragment file before the system under test runs. The helper used
to be copy-pasted across three test modules; centralising it here
keeps the on-disk shape of a fragment fixture in one place so
``Fragment.model_dump`` evolutions can't silently diverge between
suites.
"""

from __future__ import annotations

from pathlib import Path  # noqa: TC003  # no issue: runtime helper signature
from typing import TYPE_CHECKING

import frontmatter

from creek.config import EmbeddingsConfig
from creek.link.embeddings import EmbeddingLinker, embeddings_cache_path
from creek.link.recipe_rows import ReaderRecipe
from creek.vault.reader import CORPUS_SUBDIRS, iter_vault_fragments

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from creek.models import Fragment


def write_fragment_file(
    *,
    vault: Path,
    fragment: Fragment,
    body: str,
    method: str | None = None,
    extras: dict[str, object] | None = None,
    subfolder: str = "Notes",
) -> Path:
    """Persist *fragment* under ``<vault>/01-Fragments/<subfolder>``.

    Args:
        vault: Vault root.
        fragment: Fragment metadata to persist.
        body: Markdown body the file should carry below the frontmatter.
        method: Optional ``classification_method`` to stamp (typically
            one of ``"rules" | "llm" | "manual"``).
        extras: Extra frontmatter keys to merge in alongside the
            Fragment fields.
        subfolder: Vault subfolder under ``01-Fragments``; defaults to
            ``"Notes"`` so tests don't need to know the canonical
            ``SourcePlatform`` mapping.

    Returns:
        Path to the freshly-written file.
    """
    fragments_dir = vault / "01-Fragments" / subfolder
    fragments_dir.mkdir(parents=True, exist_ok=True)

    metadata = fragment.model_dump(mode="json")
    if method is not None:
        metadata["classification_method"] = method
    if extras:
        metadata.update(extras)

    path = fragments_dir / f"{fragment.id}.md"
    path.write_text(
        frontmatter.dumps(frontmatter.Post(content=body, **metadata)),
        encoding="utf-8",
    )
    return path


_RAW_FRAGMENT_FM = (
    '---\ntype: fragment\nid: {id}\ntitle: "{title}"\n'
    "source:\n  platform: {platform}\n  author: {author}\n{extra}{tier}---\n{body}\n"
)


def write_raw_fragment_file(
    vault: Path,
    subdir: str,
    frag_id: str,
    title: str,
    *,
    body: str = "body",
    author: str = "self",
    author_slug: str | None = None,
    platform: str = "journal",
    privacy_tier: str | None = "open",
) -> None:
    """Write a minimal fragment markdown file under *subdir* of *vault*.

    Builds the frontmatter from a literal template (not ``Fragment.model_dump``)
    so ``author`` / ``author_slug`` / ``platform`` can be set to arbitrary raw
    values — used by the medium / agent suites to seed self and other-author
    corpora (an ``author_slug`` lands the fragment under ``11-Other-Authors/``).
    For a fragment built from a :class:`~creek.models.Fragment` model, use
    :func:`write_fragment_file` instead.

    ``privacy_tier`` defaults to ``"open"`` because the suites that use this
    helper are seeding *ordinary admitted corpus content*. Since #876 an
    untiered fragment ranks as PERSONAL and is therefore excluded from the
    Writing Desk's evidence at the default ceiling, so leaving the key off
    would silently empty those corpora. Pass ``privacy_tier=None`` to write a
    file whose ``privacy_tier`` key is genuinely **absent** (the legacy /
    hand-edited shape).

    Args:
        vault: The vault root to write under.
        subdir: Vault subdirectory (e.g. ``01-Fragments/Notes`` or
            ``11-Other-Authors/<slug>``).
        frag_id: Fragment id (also the file stem).
        title: Fragment title.
        body: Fragment body text.
        author: The authorship axis (``self`` / ``other`` / ...).
        author_slug: The ``11-Other-Authors/`` slug, or ``None`` for self.
        platform: The source platform string.
        privacy_tier: Tier to stamp, or ``None`` to omit the key entirely.
    """
    folder = vault / subdir
    folder.mkdir(parents=True, exist_ok=True)
    extra = f"  author_slug: {author_slug}\n" if author_slug else ""
    tier = f"privacy_tier: {privacy_tier}\n" if privacy_tier else ""
    (folder / f"{frag_id}.md").write_text(
        _RAW_FRAGMENT_FM.format(
            id=frag_id,
            title=title,
            platform=platform,
            author=author,
            extra=extra,
            tier=tier,
            body=body,
        ),
        encoding="utf-8",
    )


def put_note_in_thread(vault: Path, title: str, tier: str = "open") -> None:
    """Write a note of *tier* that names the thread *title*."""
    folder = vault / "01-Fragments" / "Notes"
    folder.mkdir(parents=True, exist_ok=True)
    note = frontmatter.Post("", privacy_tier=tier, threads=[f"[[{title}]]"])
    path = folder / f"{title} {tier}.md"
    path.write_text(frontmatter.dumps(note), encoding="utf-8")


MOCK_VECTOR_DIMENSIONS = 384
"""The length of the vectors ``tests/conftest.py``'s mock model returns."""


def save_note_vectors(
    vault: Path, vectors: Mapping[str, Sequence[float]], *, default: int = 0
) -> None:
    """Save an embeddings cache for *vault* as its local link pass would.

    Each row holds the hash of the text the local route embeds for the note as
    its file stands now, so the row is current until the note is edited.

    Args:
        vault: The vault root; its fragments are read from every corpus folder.
        vectors: Fragment id to the vector its row holds.
        default: When positive, every note not in *vectors* gets a row too, a
            vector of this length pointing along the first axis. ``0`` leaves
            such a note without one.
    """
    linker = EmbeddingLinker(EmbeddingsConfig())
    recipe = ReaderRecipe.of(linker)
    fragments: list[Fragment] = []
    hashes: dict[str, str] = {}
    rows: dict[str, list[float]] = {}
    for folder in CORPUS_SUBDIRS:
        for _path, fragment, body, _raw in iter_vault_fragments(vault / folder):
            if fragment.id in vectors:
                rows[fragment.id] = list(vectors[fragment.id])
            elif default:
                rows[fragment.id] = [1.0] + [0.0] * (default - 1)
            fragments.append(fragment)
            hashes[fragment.id] = recipe.target(fragment, body)
    cache = embeddings_cache_path(vault)
    cache.parent.mkdir(parents=True, exist_ok=True)
    linker.save_cache(linker.build_cache_entries(fragments, rows, hashes=hashes), cache)
