"""A Markdown note already filed stays where it is, and a plain one has a voice.

Until #2606 a note's words picked its ``source.platform``, and with it the
folder it was filed in. They no longer do, so the same file now reads as a plain
note. These tests hold the two promises that change makes: a note an older Creek
filed by its words is neither moved nor filed twice when its file is read again,
and a vault of ordinary notes still feeds the voice fingerprint.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek.cli import _run_ingest
from creek.config import CreekConfig, VoiceAudienceWeightingConfig
from creek.generate.ai_style.fingerprint import _eligible_texts, build_fingerprint
from creek.ingest import INGESTOR_REGISTRY
from creek.ingest.ledger import ledger_dir
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.pipeline import Pipeline
from creek.scaffold import scaffold_vault
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from pathlib import Path

_FIRST = "Today I cooked, reflecting on salt.\n"
_EDITED = "Today I cooked, reflecting on salt and on smoke.\n"

_OLD_GUESSES = [
    (SourcePlatform.JOURNAL, "Journal"),
    (SourcePlatform.ESSAY, "Writing"),
    (SourcePlatform.CODE, "Technical"),
]


@pytest.fixture()
def vault(tmp_path: Path) -> Path:
    """A freshly scaffolded vault."""
    root = tmp_path / "vault"
    scaffold_vault(root)
    return root


@pytest.fixture()
def pages(tmp_path: Path) -> Path:
    """The owner's folder of notes, named for no genre."""
    folder = tmp_path / "pages"
    folder.mkdir()
    return folder


def _ingest(vault: Path, source: Path) -> None:
    """Import *source* as Markdown through the seam ``creek ingest`` uses."""
    _, errors, _ = _run_ingest(
        ingestor_cls=INGESTOR_REGISTRY["markdown"],
        source_type="markdown",
        input_path=source,
        vault_path=vault,
    )
    assert errors == []


def _notes(vault: Path) -> list[Path]:
    """Every note filed under ``01-Fragments``."""
    return sorted((vault / "01-Fragments").rglob("*.md"))


def _file_as_older_creek_did(
    vault: Path, pages: Path, platform: SourcePlatform
) -> Path:
    """Import one page the way a Creek that guessed *platform* filed it."""
    (pages / "salt.md").write_text(_FIRST, encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("creek.ingest.markdown._infer_platform", lambda *_: platform)
        _ingest(vault, pages)
    (note,) = _notes(vault)
    assert frontmatter.load(str(note))["source"]["platform"] == platform
    return note


@pytest.mark.parametrize(("platform", "folder"), _OLD_GUESSES)
class TestAnOldGuessStaysPut:
    """Reading the file again never moves, copies or relabels its note."""

    def test_unchanged_page(
        self, vault: Path, pages: Path, platform: SourcePlatform, folder: str
    ) -> None:
        """An unchanged page leaves the note byte for byte as it was."""
        note = _file_as_older_creek_did(vault, pages, platform)
        assert note.parent.name == folder
        before = note.read_bytes()

        _ingest(vault, pages)

        assert _notes(vault) == [note]
        assert note.read_bytes() == before

    def test_edited_page(
        self, vault: Path, pages: Path, platform: SourcePlatform, folder: str
    ) -> None:
        """An edited page updates the note it has, in the folder it is in."""
        note = _file_as_older_creek_did(vault, pages, platform)
        assert note.parent.name == folder
        before = frontmatter.load(str(note))
        (pages / "salt.md").write_text(_EDITED, encoding="utf-8")

        _ingest(vault, pages)

        assert _notes(vault) == [note]
        after = frontmatter.load(str(note))
        assert after.content == _EDITED.strip()
        assert after["id"] == before["id"]
        assert after["source"] == before["source"]

    def test_page_that_went_away_and_came_back(
        self, vault: Path, pages: Path, platform: SourcePlatform, folder: str
    ) -> None:
        """A restored note goes back to the folder it was taken from."""
        note = _file_as_older_creek_did(vault, pages, platform)
        assert note.parent.name == folder
        (pages / "salt.md").unlink()
        _ingest(vault, pages)
        assert _notes(vault) == []
        (pages / "salt.md").write_text(_EDITED, encoding="utf-8")

        _ingest(vault, pages)

        assert _notes(vault) == [note]
        assert frontmatter.load(str(note)).content == _EDITED.strip()

    def test_creek_process(
        self, vault: Path, pages: Path, platform: SourcePlatform, folder: str
    ) -> None:
        """``creek process`` files no second copy, even with no ledger left."""
        note = _file_as_older_creek_did(vault, pages, platform)
        assert note.parent.name == folder
        shutil.rmtree(ledger_dir(vault))

        Pipeline(config=CreekConfig()).run(source_path=pages, vault_path=vault)

        assert _notes(vault) == [note]


def test_restore_without_a_readable_platform_uses_the_route(vault: Path) -> None:
    """A tombstone whose header names no known platform is filed by the fragment's."""
    fragment = Fragment(
        id="frag-lost01",
        title="Salt",
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
    )
    writer = VaultWriter(vault_path=vault)
    writer.write_fragment(fragment, body=_FIRST)
    tombed = writer.tomb_fragment(fragment.id)
    assert tombed is not None
    post = frontmatter.load(str(tombed))
    post["source"] = "gone"
    tombed.write_text(frontmatter.dumps(post), encoding="utf-8")

    restored = writer.restore_fragment(fragment)

    assert restored is not None
    assert restored.parent == vault / "01-Fragments" / "Notes"


class TestAPlainVaultHasAVoice:
    """Ordinary notes weigh in the fingerprint, and the model says how much."""

    @pytest.fixture()
    def plain_vault(self, vault: Path, pages: Path) -> Path:
        """Three ordinary notes, each with words the old patterns weighed."""
        for name, body in {
            "salt": _FIRST,
            "grief": "The function of grief is an api to the soul.\n",
            "rivers": "## Introduction\n\nIn this essay, rivers remember.\n",
        }.items():
            (pages / f"{name}.md").write_text(body, encoding="utf-8")
        _ingest(vault, pages)
        return vault

    def test_every_plain_note_feeds_the_fingerprint(self, plain_vault: Path) -> None:
        """No model has judged them: they all count, and all the same."""
        weighting = VoiceAudienceWeightingConfig()
        config = CreekConfig().ai_style

        weights = [
            weight
            for weight, _ in _eligible_texts(
                plain_vault,
                config,
                include_intimate=False,
                audience_weighting=weighting,
            )
        ]

        assert len(weights) == 3
        assert len(set(weights)) == 1
        fingerprint = build_fingerprint(
            plain_vault, config, audience_weighting=weighting
        )
        assert fingerprint.fragment_count == 3
        assert fingerprint.features

    def test_the_models_audience_weighs_a_plain_note(self, plain_vault: Path) -> None:
        """The classifier's ``audience`` does what the regex used to guess at."""
        for note in _notes(plain_vault):
            post = frontmatter.load(str(note))
            post["audience"] = (
                "audience-facing" if "rivers" in post.content else "private"
            )
            note.write_text(frontmatter.dumps(post), encoding="utf-8")

        weighed = {
            "rivers" in text: weight
            for weight, text in _eligible_texts(
                plain_vault,
                CreekConfig().ai_style,
                include_intimate=False,
                audience_weighting=VoiceAudienceWeightingConfig(),
            )
        }

        assert weighed[True] == pytest.approx(20 * weighed[False])
