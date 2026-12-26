"""What a Substack export says about a post reaches its note (#2498, #2500)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import RedactionConfig
from creek.ingest.intake import SecretScan
from creek.scaffold import scaffold_vault

if TYPE_CHECKING:
    from pathlib import Path

_SONG = (
    "https://open.spotify.com/episode/4rOoJ6Egrf8K2IrywzwOMk?si=9fK2x7QpL0aZ3VbN8sTe"
)
_HEAD = "post_id,post_date,is_published,title,subtitle,audience,podcast_url\n"


@pytest.fixture()
def export(tmp_path: Path) -> Path:
    """One published post with everything, and one draft with nothing."""
    root = tmp_path / "export"
    (root / "posts").mkdir(parents=True)
    (root / "posts.csv").write_text(
        f"{_HEAD}7.tides,2024-01-02T03:04:05.000Z,true,Tides,"
        '"What the river,\nleaves",only_paid,https://example.com/7.mp3\n'
        "8.silt,,false,,,everyone,\n",
        encoding="utf-8",
    )
    (root / "posts" / "7.tides.html").write_text(
        f'<p>It rose.</p><iframe src="{_SONG}"></iframe>', encoding="utf-8"
    )
    (root / "posts" / "8.silt.html").write_text("<p>Unsent.</p>", encoding="utf-8")
    return root


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    """A real scaffolded vault."""
    path = tmp_path / "vault"
    scaffold_vault(path)
    return path


def _ingest(export: Path, vault: Path) -> str:
    """Run ``creek ingest`` and return everything it printed, on one line."""
    args = ["ingest", "--type", "substack", "--input", str(export), "--yes"]
    outcome = CliRunner().invoke(app, [*args, "--vault", str(vault)])
    assert outcome.exit_code == 0, outcome.output
    return " ".join(outcome.output.split())


def _notes(vault: Path) -> dict[str, frontmatter.Post]:
    """Return the vault's posts by number."""
    found = (vault / "01-Fragments").rglob("*.md")
    return {note["substack_post_id"]: note for note in map(_load, found)}


def _load(path: Path) -> frontmatter.Post:
    """Read one note."""
    return frontmatter.load(str(path))


def test_a_post_keeps_its_subtitle_and_details(export: Path, vault: Path) -> None:
    """The subtitle is text; the rest is front matter under its own names."""
    said = _ingest(export, vault)

    post = _notes(vault)["7"]
    assert post.content.startswith("What the river, leaves\n\nIt rose.")
    assert post["published"] is True
    assert post["substack_audience"] == "only_paid"
    assert post["podcast_url"] == "https://example.com/7.mp3"
    # Creek's own axis is the model's to fill, and nothing complains.
    assert post["audience"] is None
    assert "not a recognised value" not in said


def test_a_draft_says_it_was_never_published(export: Path, vault: Path) -> None:
    """And has none of what the export left blank."""
    _ingest(export, vault)

    draft = _notes(vault)["8"]
    assert draft["published"] is False
    assert draft.content == "Unsent."
    assert "podcast_url" not in draft.metadata


def test_a_value_that_is_not_substacks_is_not_written(
    export: Path, vault: Path
) -> None:
    """Front matter is no place for a cell nobody expected."""
    (export / "posts.csv").write_text(
        f"{_HEAD}7.tides,2024-01-02T03:04:05.000Z,maybe,Tides,,"
        "[[Some page]],javascript:alert(1)\n",
        encoding="utf-8",
    )

    _ingest(export, vault)

    known = _notes(vault)["7"].metadata.keys()
    assert not known & {"published", "substack_audience", "podcast_url"}


def test_a_post_filed_before_gains_what_it_lacked(export: Path, vault: Path) -> None:
    """In place: one note for the post, under the id it had."""
    _ingest(export, vault)
    [path] = (
        path
        for path in (vault / "01-Fragments").rglob("*.md")
        if _load(path).get("substack_post_id") == "7"
    )
    note = _load(path)
    known_as = note["id"]
    for key in ("published", "substack_audience", "podcast_url", "substack_post_id"):
        del note[key]
    note.content = "It rose."
    path.write_text(frontmatter.dumps(note), encoding="utf-8")

    assert "0 created, 1 updated, 1 unchanged" in _ingest(export, vault)

    post = _notes(vault)["7"]
    assert (post["id"], post["title"], post["published"]) == (known_as, "Tides", True)
    assert "What the river, leaves" in post.content
    assert _SONG in post.content
    assert "0 created, 0 updated, 2 unchanged" in _ingest(export, vault)


def test_an_ordinary_address_is_not_called_a_secret(export: Path, vault: Path) -> None:
    """A song's address looks random, and is on most posts of a blog."""
    assert "high entropy" not in _ingest(export, vault)


@pytest.mark.parametrize(
    ("text", "found"),
    [
        (f"Listen: {_SONG}", False),
        (f"[song]({_SONG})", False),
        ("https://example.com/f?session=4rOoJ6Egrf8K2IrywzwOMk9fK2x7QpL0aZ3", True),
        (f"{_SONG} and 4rOoJ6Egrf8K2IrywzwOMk9fK2x7QpL0aZ3", True),
    ],
)
def test_what_still_counts_as_a_random_string(text: str, found: bool) -> None:
    """One outside an address, or in one that names it as a secret."""
    _stored, _masked, flagged = SecretScan(RedactionConfig()).scan(text)

    assert ("high_entropy_string" in flagged) is found


def test_each_notice_is_said_once(
    export: Path, vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The command prints it, so the log does not also warn."""
    (export / "posts" / "7.tides.html").write_text("<p>wren@example.com</p>")

    said = _ingest(export, vault)

    assert said.count("Found and left in the notes written") == 1
    assert "Found and left" not in "".join(
        record.getMessage() for record in caplog.records if record.levelname != "INFO"
    )
