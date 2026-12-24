"""Find an out-of-vault source again from the key a fragment records (#1595).

``source.original_file`` stopped carrying the operator's host path in #1575: a
source outside the vault records ``external/<digest of its directory>/<name>``,
which names nothing on disk by design. ``creek ingest --refresh-dates`` and
``--pin-source-ids`` have to reopen that source, and for ``creek sync``'s
``journal`` — outside the vault by default — it is the ordinary case.

The digest is one-way but not secret: hash the directories the operator
*configured* as sources and the right one answers to it. :class:`SourceRoots`
does exactly that, on demand, and hands the real path back in memory only. The
frontmatter keeps the key it has, and a source under no configured root stays
unresolved, as before.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from creek.config import load_vault_config
from creek.ingest.pipeline import (
    derive_source_key,
    directory_digest,
    resolve_recorded_source,
    split_out_of_vault_key,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from creek.config import CreekConfig


def configured_source_roots(config: CreekConfig) -> list[Path]:
    """Return the directories *config* names as places sources live.

    The per-source folders come first, so an ordinary lookup ends before the
    whole drive has to be walked. ``source_drive`` itself joins them only when
    it was set: its default is the current directory, and walking whatever
    folder the command happened to run in is not something the operator asked
    for.

    Args:
        config: The vault's configuration.

    Returns:
        Candidate roots, most specific first. They need not exist.
    """
    drive = config.source_drive
    folders = [*config.sources.model_dump().values(), config.google_drive.staging_dir]
    roots = [drive / str(folder) for folder in folders]
    if drive != Path():
        roots.append(drive)
    return roots


def _walk_directories(roots: Iterable[Path]) -> Iterator[Path]:
    """Yield every directory at or below *roots*, resolved, each one once.

    Symbolic links are not followed: a key is minted from the *resolved*
    directory, so a linked one is found where it really is or not at all, and
    a link loop cannot trap the walk. Unreadable directories are skipped.
    """
    walked: set[str] = set()
    for root in roots:
        for current, subdirectories, _ in os.walk(root.resolve()):
            if current in walked:
                subdirectories.clear()
                continue
            walked.add(current)
            yield Path(current)


class SourceRoots:
    """Resolves recorded sources, including those outside the vault.

    The walk is lazy and shared: nothing is read until a fragment records an
    out-of-vault key, it stops at the directory that answers, and the next
    lookup carries on from there. A vault with no such fragment pays nothing.
    """

    def __init__(self, vault_path: Path, roots: Iterable[Path]) -> None:
        """Prepare a resolver for one vault.

        Args:
            vault_path: Vault root, used to anchor an in-vault record.
            roots: Directories that may hold out-of-vault sources.
        """
        self._vault_path = vault_path
        self._by_digest: dict[str, Path] = {}
        self._unread = _walk_directories(roots)

    @classmethod
    def for_vault(cls, vault_path: Path) -> SourceRoots:
        """Build a resolver from the roots *vault_path*'s own config names.

        Args:
            vault_path: Vault root whose configuration to read.

        Returns:
            A resolver over :func:`configured_source_roots`.
        """
        return cls(vault_path, configured_source_roots(load_vault_config(vault_path)))

    def locate(self, recorded: str) -> Path:
        """Return the best on-disk interpretation of a recorded source.

        Everything :func:`~creek.ingest.pipeline.resolve_recorded_source`
        finds, it still answers. Only an out-of-vault key that names nothing
        on disk is looked up here, and a candidate counts only if it re-derives
        the exact key recorded.

        Args:
            recorded: A fragment's ``source.original_file``, verbatim.

        Returns:
            The source's path, which does not exist when it was not found.
        """
        path = resolve_recorded_source(recorded, self._vault_path)
        key = split_out_of_vault_key(recorded)
        if key is None or path.exists():
            return path
        digest, name = key
        directory = self._directory(digest)
        if directory is None:
            return path
        candidate = directory / name
        if derive_source_key(str(candidate), self._vault_path) != recorded:
            return path
        return candidate

    def _directory(self, digest: str) -> Path | None:
        """Return the walked directory hashing to *digest*, or ``None``."""
        if digest not in self._by_digest:
            for directory in self._unread:
                found = directory_digest(directory)
                self._by_digest[found] = directory
                if found == digest:
                    break
        return self._by_digest.get(digest)
