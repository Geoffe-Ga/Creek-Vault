"""No reader files a Substack subscriber list (#2493).

A Substack export holds lists of other people's email addresses beside its
posts. The Substack reader has always left them out. Unzipped, the export is a
folder of ``.csv`` files, and the spreadsheet and plain-text readers claimed
every one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import CreekConfig
from creek.ingest import INGESTOR_REGISTRY
from creek.pipeline import Pipeline
from creek.scaffold import scaffold_vault

if TYPE_CHECKING:
    from pathlib import Path

_LISTS = ("email_list.example.csv", "posts/7.delivers.csv", "posts/7.opens.csv")
_NOTICE = "Left out 3 Substack subscriber lists"


@pytest.fixture()
def export(tmp_path: Path) -> Path:
    """An unzipped Substack export holding one post and three lists."""
    root = tmp_path / "export"
    (root / "posts").mkdir(parents=True)
    (root / "posts.csv").write_text(
        "post_id,post_date,is_published,title\n"
        "7.a-post,2024-01-02T03:04:05.000Z,true,A post\n",
        encoding="utf-8",
    )
    (root / "posts" / "7.a-post.html").write_text(
        "<p>Silt settles where the water slows.</p>", encoding="utf-8"
    )
    for name in _LISTS:
        (root / name).write_text(
            "post_id,email\n7,reader@example.com\n", encoding="utf-8"
        )
    return root


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    """A real scaffolded vault."""
    path = tmp_path / "vault"
    scaffold_vault(path)
    return path


def _vault_words(vault: Path) -> str:
    """Return the text of every note in the vault."""
    notes = (vault / "01-Fragments").rglob("*.md")
    return "\n".join(note.read_text(encoding="utf-8") for note in notes)


@pytest.mark.parametrize("name", sorted(INGESTOR_REGISTRY))
def test_no_reader_reads_a_subscriber_list(name: str, export: Path) -> None:
    """Every registered reader leaves the lists out, whoever claims a .csv."""
    result = INGESTOR_REGISTRY[name]().ingest(export)

    assert not [
        fragment.source_path
        for fragment in result.fragments
        if fragment.source_path.endswith(_LISTS)
    ]
    assert result.errors == []


@pytest.mark.parametrize("kind", ["spreadsheet", "generic"])
def test_the_command_says_what_it_left_out(
    kind: str, export: Path, vault: Path
) -> None:
    """``creek ingest`` files no address and says how many lists it left."""
    args = ["ingest", "--type", kind, "--input", str(export), "--vault", str(vault)]

    outcome = CliRunner().invoke(app, [*args, "--yes"])

    assert outcome.exit_code == 0, outcome.output
    assert _NOTICE in " ".join(outcome.output.split())
    assert "reader@example.com" not in _vault_words(vault)


def test_one_list_named_on_its_own_is_left_out(export: Path) -> None:
    """Naming the file itself changes nothing, and one list is singular."""
    result = INGESTOR_REGISTRY["spreadsheet"]().ingest(export / _LISTS[0])

    assert result.fragments == []
    assert [notice.split(" (")[0] for notice in result.notices] == [
        "Left out 1 Substack subscriber list"
    ]


def test_a_folder_without_lists_gives_no_notice(tmp_path: Path) -> None:
    """An ordinary spreadsheet is read, and nothing is said."""
    (tmp_path / "ledger.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    result = INGESTOR_REGISTRY["spreadsheet"]().ingest(tmp_path)

    assert len(result.fragments) == 1
    assert result.notices == []


def test_the_pipeline_reads_the_post_and_none_of_the_lists(
    export: Path, vault: Path
) -> None:
    """``creek process`` is not stopped by lists that it will not read.

    Its gate counted the addresses in them, and told the owner to rewrite
    their own export before anything could be imported.
    """
    result = Pipeline(config=CreekConfig()).run(source_path=export, vault_path=vault)

    assert "Silt settles" in _vault_words(vault)
    assert "reader@example.com" not in _vault_words(vault)
    assert [notice.split(" (")[0] for notice in result.notices] == [_NOTICE]
    assert not [path for path in result.unclaimed_sources if path.endswith(_LISTS)]


def test_the_gate_still_stops_at_an_address_in_a_file_it_will_read(
    export: Path, vault: Path
) -> None:
    """Leaving the lists out of the count loosens the gate for nothing else."""
    from creek.pipeline import RedactionRequiredError

    (export / "note.md").write_text("Write to me: 415-555-0132 \n", encoding="utf-8")
    (export / "contact.md").write_text("reader@example.com\n", encoding="utf-8")

    with pytest.raises(RedactionRequiredError):
        Pipeline(config=CreekConfig()).run(source_path=export, vault_path=vault)


def test_the_process_command_prints_the_notice(export: Path, vault: Path) -> None:
    """The owner reads it where the run's other counts are."""
    args = ["process", "--source", str(export), "--vault", str(vault), "--yes"]

    outcome = CliRunner().invoke(app, args)

    assert _NOTICE in " ".join(outcome.output.split())
