"""An edited page is the same note, and is classified once (#2452, #2453).

``creek process`` is the command the README starts with, and people go on
writing in the folder they gave it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.classify.llm.completion import Completion
from creek.main import app
from creek.pipeline import Pipeline
from creek.vault import writer as writer_module
from tests.canned_model import (
    BASE_VERDICT_YAML,
    CannedProvider,
    install_canned_provider,
)

if TYPE_CHECKING:
    from pathlib import Path

_PAGE = "# Beans\n\n" + "The beans climbed the string again this week.\n" * 8
_TYPO = _PAGE.replace("climbed", "climbd", 1)
_REWRITTEN = "# Beans\n\nWe pulled them all up. Nothing grows by that wall.\n"


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> CannedProvider:
    """A model that answers, and remembers what it was asked."""
    monkeypatch.setattr(Pipeline, "_run_linking", lambda *_a: [])
    return install_canned_provider(monkeypatch, CannedProvider())


@pytest.fixture
def vault(tmp_path: Path, model: CannedProvider) -> Path:
    """A vault made from a folder of one page and one letter."""
    source = tmp_path / "notes"
    source.mkdir()
    (source / "beans.md").write_text(_PAGE, encoding="utf-8")
    (source / "letter.txt").write_text("Dear Ines,\n\nCome soon.\n", encoding="utf-8")
    root = tmp_path / "vault"
    _run("init", "--vault", str(root))
    assert "Fragments created: 2" in _process(root)
    assert len(model.prompts) == 2
    return root


def _run(*args: str) -> str:
    """Run a ``creek`` command that should succeed and return what it printed."""
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def _process(vault: Path) -> str:
    """Import the folder beside *vault*."""
    source = str(vault.parent / "notes")
    return _run("process", "--source", source, "--vault", str(vault), "--yes")


def _notes(vault: Path) -> list[Path]:
    """Every note the vault holds."""
    return sorted((vault / "01-Fragments").rglob("*.md"))


def _beans(vault: Path) -> frontmatter.Post:
    """The one note about beans."""
    (note,) = [path for path in _notes(vault) if "eans" in path.name]
    return frontmatter.load(str(note))


def _edit(vault: Path, text: str, name: str = "beans.md") -> None:
    """Change a page in the folder that was imported."""
    (vault.parent / "notes" / name).write_text(text, encoding="utf-8")


def test_a_small_edit_updates_the_note_and_asks_nothing(
    vault: Path, model: CannedProvider
) -> None:
    """A typo is not a reason to read the page again."""
    before = _beans(vault)
    _edit(vault, _TYPO)

    said = _process(vault)

    after = _beans(vault)
    assert "climbd" in after.content
    assert after.metadata == before.metadata
    assert "Fragments created: 0" in said
    assert "Updated: 1" in said
    assert "Already in your vault: 1" in said
    assert len(model.prompts) == 2


def test_a_rewritten_page_is_read_again(vault: Path, model: CannedProvider) -> None:
    """And its note keeps its id, so whatever links to it still does."""
    before = _beans(vault)
    _edit(vault, _REWRITTEN)

    said = _process(vault)

    after = _beans(vault)
    assert "pulled them all up" in after.content
    assert after["id"] == before["id"]
    assert after["classification_method"] == "llm"
    assert after["classified_at"] > before["classified_at"]
    assert "pulled them all up" in model.prompts[-1]
    assert len(model.prompts) == 3
    assert "Classifications made: 1" in said


def test_every_kind_of_file_is_known_by_its_name(vault: Path) -> None:
    """A plain text file has a ledger of its own."""
    _edit(vault, "Dear Ines,\n\nCome on Friday instead.\n", "letter.txt")

    assert "Updated: 1" in _process(vault)

    assert len(_notes(vault)) == 2


def test_the_two_import_commands_know_each_others_files(vault: Path) -> None:
    """Whichever read a page first, the other updates it."""
    source = str(vault.parent / "notes")
    _edit(vault, _TYPO)

    said = _run(
        "ingest",
        "--type",
        "markdown",
        "--input",
        source,
        "--vault",
        str(vault),
        "--yes",
    )
    _edit(vault, _REWRITTEN)
    again = _process(vault)

    assert "1 updated" in said
    assert "Updated: 1" in again
    assert len(_notes(vault)) == 2


def test_a_vault_from_before_learns_its_files(vault: Path) -> None:
    """One import of the unchanged page is enough for the next edit to be seen."""
    for ledger in (vault / "00-Creek-Meta").rglob("*ledger*"):
        ledger.unlink()
    assert "Already in your vault: 2" in _process(vault)
    _edit(vault, _TYPO)

    assert "Updated: 1" in _process(vault)

    assert len(_notes(vault)) == 2


def test_a_note_its_owner_deleted_comes_back(vault: Path) -> None:
    """As it always has: the page is still in the folder."""
    next(path for path in _notes(vault) if "eans" in path.name).unlink()

    assert "Fragments created: 1" in _process(vault)

    assert len(_notes(vault)) == 2


def test_without_a_model_the_edit_still_lands(
    vault: Path, model: CannedProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The note is left for ``creek classify`` to finish."""
    _edit(vault, _REWRITTEN)
    monkeypatch.setattr(type(model), "available", False)
    source = str(vault.parent / "notes")
    argv = ["process", "--source", source, "--vault", str(vault), "--yes"]

    result = CliRunner().invoke(app, argv)

    assert result.exit_code == 1
    assert "pulled them all up" in _beans(vault).content
    assert "classification_method" not in _beans(vault).metadata


def test_a_note_that_cannot_be_updated_is_reported(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other notes are still filed."""

    def _full(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    _edit(vault, _TYPO)
    monkeypatch.setattr(writer_module, "atomic_write_text", _full)

    said = _process(vault)

    assert "No space left on device" in said
    assert "Updated" not in said
    assert "climbd" not in _beans(vault).content


def test_classify_leaves_alone_what_process_classified(
    vault: Path, model: CannedProvider
) -> None:
    """The same model has already read them (#2453)."""
    said = _run("classify", "--method", "llm", "--vault", str(vault))

    assert "Classified 0 of 2" in said
    assert "2 previously LLM-classified preserved" in " ".join(said.split())
    assert len(model.prompts) == 2


@pytest.mark.parametrize("tier", ["personal", "intimate"])
def test_the_note_says_who_classified_it_and_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str
) -> None:
    """As ``creek classify`` does: an intimate note's reasons stay in the log."""
    monkeypatch.setattr(Pipeline, "_run_linking", lambda *_a: [])
    model = install_canned_provider(monkeypatch, CannedProvider())
    answer = f"She counts what grew.\n\n```yaml\n{BASE_VERDICT_YAML}```\n"
    monkeypatch.setattr(model, "complete", lambda *_a, **_k: Completion(text=answer))
    source = tmp_path / "notes"
    source.mkdir()
    page = f"---\nprivacy_tier: {tier}\n---\n{_PAGE}"
    (source / "beans.md").write_text(page, encoding="utf-8")
    vault = tmp_path / "vault"
    _run("init", "--vault", str(vault))

    _process(vault)

    note = _beans(vault)
    logs = (vault / "00-Creek-Meta" / "Processing-Log").glob("*trace*")
    logged = "".join(log.read_text("utf-8") for log in logs)
    assert note["privacy_tier"] == tier
    assert note["classification_method"] == "llm"
    assert note["classification_provider"] == "ollama"
    assert ("classification_reasoning" in note.metadata) is (tier == "personal")
    assert ("She counts what grew." in logged) is (tier == "intimate")
