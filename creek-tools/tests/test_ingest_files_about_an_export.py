"""An unzipped export gives its own content and nothing about itself (#2513)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from creek.config import CreekConfig
from creek.ingest._detection import belongs_to_the_export
from creek.ingest.spreadsheets import SpreadsheetIngestor
from creek.pipeline import Pipeline
from creek.scaffold import scaffold_vault

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _substack(root: Path) -> Path:
    """Write a Substack export of one post, and return its table of posts."""
    (root / "posts").mkdir()
    (root / "posts" / "1.weirs.html").write_text("<p>A weir is a low dam.</p>")
    table = root / "posts.csv"
    table.write_text(
        "post_id,post_date,is_published,title\n1.weirs,2024-01-01,true,Weirs\n"
    )
    return table


def _discord(root: Path) -> Path:
    """Write a Discord package of one channel, and return its readme."""
    channel = root / "Messages" / "c1"
    channel.mkdir(parents=True)
    (root / "Messages" / "index.json").write_text('{"1": "river"}')
    (channel / "channel.json").write_text('{"id": "1"}')
    said = {
        "ID": 1,
        "Timestamp": "2024-01-01 10:00:00",
        "Contents": "The heron came back to the weir this morning",
        "Attachments": "",
    }
    (channel / "messages.json").write_text(json.dumps([said]))
    readme = root / "README.txt"
    readme.write_text("This package holds the data we keep about your account.")
    return readme


@pytest.mark.parametrize("write", [_substack, _discord])
def test_only_what_the_owner_wrote_is_filed(
    tmp_path: Path, write: Callable[[Path], Path]
) -> None:
    """One note, from the post or the conversation."""
    root, vault = tmp_path / "export", tmp_path / "vault"
    root.mkdir()
    scaffold_vault(vault)
    about = write(root)

    result = Pipeline(config=CreekConfig()).run(source_path=root, vault_path=vault)

    assert belongs_to_the_export(about)
    assert result.fragments_created == 1
    assert not result.unclaimed_sources


@pytest.mark.parametrize(
    "name", ["posts.csv", "README.txt", "chat.html", "group_chats.json"]
)
def test_the_same_name_with_no_export_beside_it_is_the_owners(
    tmp_path: Path, name: str
) -> None:
    """A name alone leaves nothing out."""
    path = tmp_path / name
    path.write_text("one,two\n1,2\n")

    assert not belongs_to_the_export(path)


def test_a_table_of_posts_is_read_when_it_is_what_was_named(tmp_path: Path) -> None:
    """The owner asked for that file and no other."""
    table = _substack(tmp_path)

    assert not SpreadsheetIngestor().ingest(tmp_path).fragments
    assert SpreadsheetIngestor().ingest(table).fragments
