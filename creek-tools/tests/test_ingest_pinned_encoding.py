"""Tests for ``sources.encoding``: the owner names a CSV source's encoding (#1610).

Detection cannot tell Czech ISO-8859-2 or Turkish cp1254 from a Western file.
``TestWhatTheRuleStillGetsWrong`` in ``test_ingest_encoding.py`` pins that. The
setting tested here skips detection for a folder or file the owner names.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from creek.cli import app
from creek.config import CreekConfig, SourcePaths
from creek.ingest import INGESTOR_REGISTRY
from creek.ingest.encoding import UndecodableBytesError, decode_as, pinned_codec
from creek.ingest.pipeline import run_ingest, run_ingestor
from creek.pipeline import Pipeline

if TYPE_CHECKING:
    from click.testing import Result

_ROWS: dict[str, list[list[str]]] = {
    "iso8859-2": [
        ["jméno", "město", "poznámka"],
        ["Novák", "Praha", "Každé ráno chodí k řece a dlouho se dívá na vodu"],
        ["Dvořáková", "Plzeň", "Žluťoučký kůň úpěl ďábelské ódy"],
    ],
    "cp1254": [
        ["ad", "şehir", "not"],
        ["Ayşe", "İstanbul", "Her sabah nehrin kenar\u0131nda yürüyor"],
        ["Çağlar", "Eskişehir", "Güneş doğarken \u0131ş\u0131ğa bak\u0131yor"],
    ],
}
"""Czech and Turkish rows, keyed by the encoding their file is written in."""

_NOT_CP1254 = b"ad,not\nAy\xfee,\x81\n"
"""Bytes cp1254 leaves undefined at the end, so the codec refuses them."""


def _csv_bytes(codec: str) -> bytes:
    """Return :data:`_ROWS` for *codec* as an encoded CSV.

    Args:
        codec: A key of :data:`_ROWS`.

    Returns:
        The file's bytes.
    """
    return "\n".join(",".join(row) for row in _ROWS[codec]).encode(codec)


def _table(codec: str) -> list[str]:
    """Return the note lines that hold every cell of *codec*'s rows.

    Args:
        codec: A key of :data:`_ROWS`.

    Returns:
        One Markdown table line per row.
    """
    return [f"| {' | '.join(row)} |" for row in _ROWS[codec]]


@pytest.fixture
def drive(tmp_path: Path) -> Path:
    """Build a source drive with one folder per language.

    Args:
        tmp_path: The test's own folder.

    Returns:
        The drive's root.
    """
    root = tmp_path / "drive"
    for folder, codec in (("czech", "iso8859-2"), ("turkish", "cp1254")):
        (root / folder).mkdir(parents=True)
        (root / folder / "people.csv").write_bytes(_csv_bytes(codec))
    return root


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Build the least vault an ingest will write to.

    Args:
        tmp_path: The test's own folder.

    Returns:
        The vault's root.
    """
    root = tmp_path / "vault"
    for folder in ("00-Creek-Meta/Processing-Log", "01-Fragments/Data"):
        (root / folder).mkdir(parents=True)
    return root


def _config(drive: Path, vault: Path, **encoding: str) -> CreekConfig:
    """Return a config that names an encoding for some folders of *drive*.

    Args:
        drive: The source drive.
        vault: The vault.
        encoding: Folder name to codec name.

    Returns:
        The config.
    """
    return CreekConfig(
        source_drive=drive,
        vault_path=vault,
        sources=SourcePaths(encoding=encoding),
    )


def _notes(vault: Path) -> list[str]:
    """Return the text of every note in *vault*.

    Args:
        vault: The vault's root.

    Returns:
        One string per note.
    """
    notes = sorted((vault / "01-Fragments").rglob("*.md"))
    return [note.read_text(encoding="utf-8") for note in notes]


class TestTheSettingIsCheckedWhenTheConfigLoads:
    """A bad name is refused before a run starts, not on the first file."""

    @pytest.mark.parametrize("name", ["latin-22", "hex", "rot13", ""])
    def test_a_name_that_is_no_text_encoding_is_refused(self, name: str) -> None:
        """The message names the folder, the value and two that would work.

        Args:
            name: Not a text encoding Python knows.
        """
        with pytest.raises(ValidationError) as caught:
            SourcePaths(encoding={"exports/czech/": name})
        message = str(caught.value)
        assert "sources.encoding" in message
        assert "'exports/czech/'" in message
        assert repr(name) in message
        assert "iso8859-2" in message
        assert "cp1254" in message

    def test_nothing_is_pinned_by_default(self) -> None:
        """Without the setting every file is still detected."""
        assert CreekConfig().pinned_encodings() == {}

    def test_folders_are_read_from_the_source_drive(self, tmp_path: Path) -> None:
        """Relative like every other source path; absolute and ``~`` also work.

        Args:
            tmp_path: Stands in for the source drive.
        """
        config = CreekConfig(
            source_drive=tmp_path,
            sources=SourcePaths(
                encoding={
                    "exports/czech/": "iso8859-2",
                    "/elsewhere/list.csv": "cp1254",
                    "~/turkish": "cp1254",
                }
            ),
        )
        assert config.pinned_encodings() == {
            (tmp_path / "exports" / "czech").resolve(): "iso8859-2",
            Path("/elsewhere/list.csv").resolve(): "cp1254",
            (Path.home() / "turkish").resolve(): "cp1254",
        }


class TestWhichFilesASettingCovers:
    """A pin covers the CSV files under its folder, and no other file."""

    def test_the_closest_folder_wins(self, tmp_path: Path) -> None:
        """A file's own entry beats its folder's, which beats the parent's.

        Args:
            tmp_path: Holds the paths; none needs to exist.
        """
        pins = {
            tmp_path: "cp1252",
            tmp_path / "cz": "iso8859-2",
            tmp_path / "cz" / "old.csv": "cp1250",
        }
        assert pinned_codec(tmp_path / "a.csv", pins) == "cp1252"
        assert pinned_codec(tmp_path / "cz" / "deep" / "a.CSV", pins) == "iso8859-2"
        assert pinned_codec(tmp_path / "cz" / "old.csv", pins) == "cp1250"

    def test_a_folder_whose_name_merely_starts_the_same_is_not_covered(
        self, tmp_path: Path
    ) -> None:
        """``cz`` says nothing about ``cz-new``.

        Args:
            tmp_path: Holds the paths; none needs to exist.
        """
        pins = {tmp_path / "cz": "iso8859-2"}
        assert pinned_codec(tmp_path / "cz-new" / "a.csv", pins) is None

    @pytest.mark.parametrize("name", ["note.txt", "book.xlsx", "note.md"])
    def test_only_csv_files_are_covered(self, name: str, tmp_path: Path) -> None:
        """Other formats keep their own reading.

        Args:
            name: A file that is not a CSV.
            tmp_path: The pinned folder.
        """
        assert pinned_codec(tmp_path / name, {tmp_path: "iso8859-2"}) is None


class TestDecodingAsTold:
    """The named codec is the only one tried."""

    @pytest.mark.parametrize("codec", sorted(_ROWS))
    def test_the_text_comes_back_whole(self, codec: str) -> None:
        """What was written is what is read.

        Args:
            codec: The encoding of the file.
        """
        raw = _csv_bytes(codec)
        assert decode_as(raw, codec) == raw.decode(codec)

    def test_a_byte_order_mark_is_not_part_of_the_first_cell(self) -> None:
        """Excel writes one at the start of its UTF-8 files."""
        assert decode_as("name,note".encode("utf-8-sig"), "utf-8") == "name,note"

    def test_utf_16_is_not_mistaken_for_binary(self) -> None:
        """Its bytes are full of nulls and its text is not."""
        assert decode_as("name,note".encode("utf-16-le"), "utf-16-le") == "name,note"

    def test_bytes_the_codec_refuses_raise(self) -> None:
        """No other codec is tried, and the message names the setting."""
        with pytest.raises(UndecodableBytesError, match=r"cp1254.*sources\.encoding"):
            decode_as(_NOT_CP1254, "cp1254")

    def test_a_binary_file_is_refused(self) -> None:
        """ISO-8859-2 decodes any byte, so the codec alone would not notice."""
        with pytest.raises(UndecodableBytesError, match="binary"):
            decode_as(b"PK\x03\x04\x00\x00\x00", "iso8859-2")


class TestCreekIngest:
    """``creek ingest`` reads the setting from the vault's own config file."""

    @staticmethod
    def _invoke(source: Path, vault: Path) -> Result:
        """Run ``creek ingest --type spreadsheet``.

        Args:
            source: The folder to import.
            vault: The vault to write to.

        Returns:
            The finished command.
        """
        command = ["ingest", "--type", "spreadsheet", "--yes"]
        paths = ["--input", str(source), "--vault", str(vault)]
        return CliRunner().invoke(app, [*command, *paths])

    def test_czech_and_turkish_keep_every_cell(self, drive: Path, vault: Path) -> None:
        """One run over both folders, each read in its own encoding.

        Args:
            drive: The source drive.
            vault: The vault.
        """
        (vault / "00-Creek-Meta" / "creek_config.yaml").write_text(
            f"vault_path: {vault}\n"
            f"source_drive: {drive}\n"
            "sources:\n"
            "  encoding:\n"
            "    czech/: iso8859-2\n"
            "    turkish/: cp1254\n",
            encoding="utf-8",
        )

        result = self._invoke(drive, vault)

        assert result.exit_code == 0, result.output
        text = "\n".join(_notes(vault))
        for line in (*_table("iso8859-2"), *_table("cp1254")):
            assert line in text

    def test_without_the_setting_nothing_changes(
        self, drive: Path, vault: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The control: both files still fall back to cp1252, with a warning.

        Args:
            drive: The source drive.
            vault: The vault.
            caplog: Captures the warnings.
        """
        result = self._invoke(drive, vault)

        assert result.exit_code == 0, result.output
        text = "\n".join(_notes(vault))
        for codec in _ROWS:
            assert _csv_bytes(codec).decode("cp1252").splitlines()[0].split(",")[1] in (
                text
            )
        fell_back = [r for r in caplog.records if "decoded as cp1252" in r.getMessage()]
        assert len(fell_back) == 2


class TestAFileThatDoesNotFit:
    """It is reported and skipped, on every route to the vault."""

    @pytest.fixture
    def bad_drive(self, drive: Path) -> Path:
        """Add a file cp1254 cannot decode beside one it can.

        Args:
            drive: The source drive.

        Returns:
            The same drive.
        """
        (drive / "turkish" / "broken.csv").write_bytes(_NOT_CP1254)
        return drive

    def test_ingest_reports_it_and_keeps_the_rest(
        self, bad_drive: Path, vault: Path
    ) -> None:
        """One error naming the file; the good file beside it still lands.

        Args:
            bad_drive: The source drive.
            vault: The vault.
        """
        config = _config(bad_drive, vault, turkish="cp1254")

        result = run_ingest(
            ingestor_cls=INGESTOR_REGISTRY["spreadsheet"],
            source_type="spreadsheet",
            input_path=bad_drive / "turkish",
            vault_path=vault,
            encodings=config.pinned_encodings(),
        )

        assert result.written == 1
        assert len(result.errors) == 1
        assert "broken.csv" in result.errors[0]
        assert "sources.encoding" in result.errors[0]

    def test_process_does_not_fall_back_to_the_generic_reader(
        self, bad_drive: Path, vault: Path
    ) -> None:
        """``creek process`` offers each CSV to two readers.

        If only the spreadsheet reader obeyed the setting, the generic one
        would file the broken CSV under a guessed encoding.

        Args:
            bad_drive: The source drive.
            vault: The vault.
        """
        config = _config(bad_drive, vault, turkish="cp1254", czech="iso8859-2")

        result = Pipeline(config=config).run(source_path=bad_drive, vault_path=vault)

        notes = _notes(vault)
        assert len(notes) == 2
        assert not any("broken" in note for note in notes)
        text = "\n".join(notes)
        for line in (*_table("iso8859-2"), *_table("cp1254")):
            assert line in text
        assert any("broken.csv" in error for error in result.errors)


@pytest.mark.parametrize("name", sorted(INGESTOR_REGISTRY))
def test_every_ingestor_still_runs_with_the_setting_in_hand(
    name: str, drive: Path, vault: Path
) -> None:
    """An ingestor that reads no CSV is built as it always was.

    Args:
        name: A registered ingestor.
        drive: The source drive.
        vault: The vault.
    """
    pins = _config(drive, vault, turkish="cp1254").pinned_encodings()
    result: Any = run_ingestor(INGESTOR_REGISTRY[name], drive, encodings=pins)
    assert result.errors == []


def test_a_note_imported_before_the_setting_must_be_deleted_first(
    drive: Path, vault: Path
) -> None:
    """The docs say so, because importing again leaves the old note alone.

    Args:
        drive: The source drive.
        vault: The vault.
    """

    def import_with(**encoding: str) -> str:
        """Import the Turkish folder and return the one note there is."""
        run_ingest(
            ingestor_cls=INGESTOR_REGISTRY["spreadsheet"],
            source_type="spreadsheet",
            input_path=drive / "turkish",
            vault_path=vault,
            encodings=_config(drive, vault, **encoding).pinned_encodings(),
        )
        (note,) = _notes(vault)
        return note

    header = _table("cp1254")[0]
    assert header not in import_with()
    assert header not in import_with(turkish="cp1254")

    for note in (vault / "01-Fragments").rglob("*.md"):
        note.unlink()

    assert header in import_with(turkish="cp1254")
