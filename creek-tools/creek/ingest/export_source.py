"""Where a platform's export can be: a folder, a ``.zip``, or one file (#2396).

ChatGPT, Claude, Discord and Substack each send a person one ``.zip``. The four
ingestors that read those exports used to accept only the exact unpacked folder,
so the ``.zip`` commands in ``docs/ingestion.md`` created nothing, and
``creek process --source ~/exports`` missed an export one folder down. The
upload surface had learned to unpack an archive (#1525); the command line had
not. :class:`ExportIngestor` gives all four the same answer to "where is it?",
and leaves each only "is this mine?".

**A member of an archive is recorded as** ``<archive>.zip/<member>``. A
fragment's id hashes its source path, so the temporary folder an archive is
unpacked into must never reach one: the same ``.zip`` read twice would file
everything twice.
"""

from __future__ import annotations

import logging
import os
import tempfile
import zipfile
from abc import abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING

from creek.ingest.archive import (
    OWN_ARCHIVE_LIMITS,
    ArchiveRefusedError,
    extract_archive,
    is_supported_archive,
)
from creek.ingest.base import Ingestor, PartialDiscoveryError
from creek.ingest.routing import SKIPPED_DIRECTORY_NAMES

if TYPE_CHECKING:
    from creek.ingest.base import RawDocument

logger = logging.getLogger(__name__)

EXPORT_MEMBER_SUFFIXES: frozenset[str] = frozenset({".json", ".html", ".csv"})
"""The files an export's words are in; its pictures and audio stay packed."""


def export_directories(root: Path) -> list[Path]:
    """Return *root* and every folder below it an export could be in.

    Args:
        root: The folder the owner named.

    Returns:
        Folders in a stable order, *root* first. Machinery (``.git``,
        ``node_modules`` and the like) and links to other folders are left out.
    """
    found: list[Path] = []
    for current, names, _files in os.walk(root):
        names[:] = sorted(
            name
            for name in names
            if name not in SKIPPED_DIRECTORY_NAMES and not name.startswith(".")
        )
        found.append(Path(current))
    return found


def _is_export_member(name: str) -> bool:
    """Report whether an archive member could hold an export's words.

    Args:
        name: The member's name as the archive declares it.

    Returns:
        ``True`` for a data file outside the folder macOS adds to a ``.zip``.
    """
    path = Path(name)
    return (
        path.suffix.lower() in EXPORT_MEMBER_SUFFIXES and "__MACOSX" not in path.parts
    )


def _holds_export_members(archive_path: Path) -> bool:
    """Report whether an archive is worth unpacking to look for an export.

    Reads the archive's own table of contents only, so a folder of unrelated
    backups costs nothing. An unreadable archive answers ``True``, so that
    unpacking it is what reports the problem.

    Args:
        archive_path: The ``.zip``.

    Returns:
        ``True`` when a member could belong to an export.
    """
    try:
        with zipfile.ZipFile(archive_path) as archive:
            return any(map(_is_export_member, archive.namelist()))
    except (zipfile.BadZipFile, OSError):
        return True


class ExportIngestor(Ingestor):
    """An ingestor whose source is a platform's data export.

    A subclass says what its export looks like once it is a folder
    (:meth:`discover_tree`) and, when one file is enough, as a file
    (:meth:`discover_file`). This class finds the folder.
    """

    @abstractmethod
    def discover_tree(self, root: Path) -> list[RawDocument]:
        """Find this platform's documents in *root* or any folder below it.

        Args:
            root: A folder that exists.

        Returns:
            One ``RawDocument`` per document, with paths under *root*.
        """

    def discover_file(self, file_path: Path) -> list[RawDocument]:
        """Read one file the owner named, when one file can be an export.

        Args:
            file_path: A file that exists and is not an archive.

        Returns:
            Nothing, for a platform whose export is a folder.
        """
        logger.debug("%s is not a whole export on its own", file_path)
        return []

    def discover(self, source_path: Path) -> list[RawDocument]:
        """Find the export at *source_path*, however it was handed over.

        Args:
            source_path: The export's folder, a folder holding it, its ``.zip``,
                or its one data file.

        Returns:
            A list of ``RawDocument`` objects, empty when the platform's export
            is not there.

        Raises:
            ArchiveRefusedError: When the owner named an archive that cannot be
                unpacked safely.
            PartialDiscoveryError: When an archive inside the named folder
                could not be read; carries everything else that was found.
        """
        if source_path.is_file():
            if is_supported_archive(source_path.name):
                return self._discover_archive(source_path)
            return self.discover_file(source_path)
        if not source_path.is_dir():
            return []
        documents = self.discover_tree(source_path)
        unreadable: list[str] = []
        for directory in export_directories(source_path):
            for archive_path in sorted(directory.iterdir()):
                if not _is_archive_with_an_export(archive_path):
                    continue
                try:
                    documents.extend(self._discover_archive(archive_path))
                except ArchiveRefusedError as refusal:
                    unreadable.append(f"{archive_path}: {refusal.reason}")
        if unreadable:
            raise PartialDiscoveryError(documents, unreadable)
        return documents

    def _discover_archive(self, archive_path: Path) -> list[RawDocument]:
        """Find this platform's documents inside one archive.

        Args:
            archive_path: The ``.zip``.

        Returns:
            One ``RawDocument`` per document, each recorded at
            ``<archive>/<member>`` rather than where it was unpacked.

        Raises:
            ArchiveRefusedError: When the archive cannot be unpacked safely.
        """
        with tempfile.TemporaryDirectory(prefix="creek-export-") as staging:
            root = Path(staging).resolve()
            extract_archive(
                archive_path,
                root,
                limits=OWN_ARCHIVE_LIMITS,
                wanted=_is_export_member,
            )
            return [
                document.model_copy(
                    update={"path": archive_path / document.path.relative_to(root)}
                )
                for document in self.discover_tree(root)
            ]


def _is_archive_with_an_export(path: Path) -> bool:
    """Report whether *path* is an archive that could hold an export.

    Args:
        path: An entry of the folder being walked.

    Returns:
        ``True`` when it is worth unpacking.
    """
    return (
        is_supported_archive(path.name)
        and path.is_file()
        and _holds_export_members(path)
    )


__all__ = ["ExportIngestor", "export_directories"]
