"""An out-of-vault source is found again under the configured folders (#1595).

Every key here comes from a real ingest, never a hand-built one, so a change
to how :func:`creek.ingest.pipeline.derive_source_key` spells a key cannot
leave these passing against a spelling no vault holds.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import frontmatter
import pytest
import yaml

from creek.config import CreekConfig
from creek.ingest import INGESTOR_REGISTRY, source_roots
from creek.ingest.ledger import SourceLedger
from creek.ingest.pin_ids import pin_source_ids
from creek.ingest.pipeline import run_ingest
from creek.ingest.refresh import refresh_authored_dates
from creek.ingest.source_roots import SourceRoots, configured_source_roots

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path


@pytest.fixture(name="drive")
def _drive(tmp_path: Path) -> Path:
    """A source drive with the journal folder ``creek sync`` reads."""
    drive = tmp_path / "drive"
    (drive / "personal" / "journal" / "2024").mkdir(parents=True)
    return drive


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """A vault with the directories ingest needs and no config yet."""
    vault = tmp_path / "vault"
    for relpath in ("00-Creek-Meta/Processing-Log", "01-Fragments"):
        (vault / relpath).mkdir(parents=True)
    return vault


def _configure(vault: Path, **settings: object) -> None:
    """Write *settings* as the vault's own config file."""
    (vault / "00-Creek-Meta" / "creek_config.yaml").write_text(
        yaml.safe_dump(settings), encoding="utf-8"
    )


def _ingest(vault: Path, folder: Path) -> Path:
    """Ingest *folder* as markdown and return the one fragment it wrote."""
    run_ingest(
        ingestor_cls=INGESTOR_REGISTRY["markdown"],
        source_type="markdown",
        input_path=folder,
        vault_path=vault,
    )
    (fragment,) = (vault / "01-Fragments").rglob("*.md")
    return fragment


def _ingest_dated_later(vault: Path, note: Path) -> Path:
    """Ingest *note* undated, then give the source a date to backfill."""
    note.write_text("# Ridge notes\n\nThe fog lifted.\n", encoding="utf-8")
    fragment = _ingest(vault, note.parent)
    note.write_text(
        "---\npublished: 2024-03-04\n---\n\n# Ridge notes\n\nThe fog lifted.\n",
        encoding="utf-8",
    )
    return fragment


@pytest.mark.parametrize("folder", ["personal/journal/2024", "elsewhere/deep/notes"])
def test_refresh_dates_reopens_a_source_under_the_drive(
    vault: Path, drive: Path, folder: str
) -> None:
    """A date added later is backfilled, and no host path comes back with it."""
    (drive / folder).mkdir(parents=True, exist_ok=True)
    fragment = _ingest_dated_later(vault, drive / folder / "ridge.md")
    recorded = frontmatter.load(str(fragment)).metadata["source"]
    _configure(vault, source_drive=str(drive))

    result = refresh_authored_dates(vault)

    assert (result.updated, result.missing_source, result.errors) == (1, 0, [])
    post = frontmatter.load(str(fragment))
    assert str(post.metadata["authored_at"]).startswith("2024-03-04")
    assert post.metadata["source"] == recorded
    assert str(drive) not in fragment.read_text(encoding="utf-8")


def test_a_source_under_no_configured_root_is_still_missing(
    vault: Path, drive: Path, tmp_path: Path
) -> None:
    """The reported downgrade stays, without an error."""
    other = tmp_path / "other"
    other.mkdir()
    _ingest_dated_later(vault, other / "ridge.md")
    _configure(vault, source_drive=str(drive))

    result = refresh_authored_dates(vault)

    assert (result.updated, result.missing_source, result.errors) == (0, 1, [])


def test_a_source_deleted_from_its_folder_is_missing(vault: Path, drive: Path) -> None:
    """Finding the folder is not finding the file."""
    note = drive / "personal" / "journal" / "2024" / "ridge.md"
    _ingest_dated_later(vault, note)
    _configure(vault, source_drive=str(drive))
    note.unlink()

    result = refresh_authored_dates(vault)

    assert (result.updated, result.missing_source, result.errors) == (0, 1, [])


def test_a_file_swapped_for_a_link_is_not_followed(
    vault: Path, drive: Path, tmp_path: Path
) -> None:
    """The candidate must re-derive the recorded key, not merely exist."""
    note = drive / "personal" / "journal" / "2024" / "ridge.md"
    _ingest_dated_later(vault, note)
    _configure(vault, source_drive=str(drive))
    note.rename(tmp_path / "ridge.md")
    note.symlink_to(tmp_path / "ridge.md")

    assert refresh_authored_dates(vault).missing_source == 1


def test_pin_source_ids_pins_an_out_of_vault_fragment(vault: Path, drive: Path) -> None:
    """The migration asks the same resolver, under the key ingest used."""
    fragment = _ingest_dated_later(
        vault, drive / "personal" / "journal" / "2024" / "ridge.md"
    )
    post = frontmatter.load(str(fragment))
    source = post.metadata["source"]
    assert isinstance(source, dict)
    key = source.pop("origin_key")
    fragment.write_text(frontmatter.dumps(post), encoding="utf-8")
    SourceLedger.path_for(vault, "markdown").unlink()

    unconfigured = pin_source_ids(vault, dry_run=True)
    _configure(vault, source_drive=str(drive))
    result = pin_source_ids(vault)

    assert (unconfigured.pinned, len(unconfigured.unpinnable)) == (0, 1)
    assert (result.pinned, result.unpinnable) == (1, [])
    assert set(SourceLedger.load(vault, source="markdown").live_keys()) == {key}


def test_an_unset_drive_offers_only_the_named_folders(tmp_path: Path) -> None:
    """The default drive is the working directory, which nobody chose."""
    named = configured_source_roots(CreekConfig())
    chosen = configured_source_roots(CreekConfig(source_drive=tmp_path))

    assert all(root.parts for root in named)
    assert tmp_path / "personal" / "journal" in chosen
    assert chosen[-1] == tmp_path
    assert len(chosen) == len(named) + 1


def test_the_folders_are_walked_once_and_only_on_demand(
    vault: Path, drive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A vault of in-vault sources never touches the drive."""
    walked: list[str] = []
    real_walk = os.walk

    def counting_walk(
        top: Path,
    ) -> Iterator[tuple[str, list[str], Iterable[str]]]:
        """Record every directory the walk visits."""
        for step in real_walk(top):
            walked.append(step[0])
            yield step

    monkeypatch.setattr(source_roots.os, "walk", counting_walk)
    sources = SourceRoots(vault, [drive / "personal", drive])

    sources.locate("00-Inbox/note.md")
    assert walked == []

    sources.locate("external/0123456789abcdef/note.md")
    first_pass = list(walked)
    sources.locate("external/fedcba9876543210/note.md")

    assert walked == first_pass
    assert first_pass == [
        str(drive / "personal"),
        str(drive / "personal" / "journal"),
        str(drive / "personal" / "journal" / "2024"),
        str(drive),
        str(drive / "personal"),
    ]
