"""``creek sync`` with Google Drive: connected, not connected, and cut short.

Drive is on by default, so what a vault that never connected it does is what
every new vault does (#2443). What a connected one fetches has to become notes
(#2445).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

from creek import cli
from creek._fslock import VaultLockTimeoutError
from creek.config import OCRConfig
from creek.ingest import drive_intake, gdrive
from creek.ingest.gdrive import DriveFile
from creek.main import app
from creek.vault.mutations import ContentMutationBusyError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_FILES = {
    "On herons.md": b"# On herons\n\nThe herons came back this morning.\n",
    "plants.csv": b"plant,note\nQuince,The fruit is late this year\n",
    "chats.json": b"{}",
}


class _Drive:
    """A Drive that holds :data:`_FILES`."""

    fails: Exception | None = None

    def __init__(self, _config: object) -> None:
        """Take what the real client takes."""

    def is_available(self) -> bool:
        """The libraries are installed."""
        return True

    def list_files(self) -> list[DriveFile]:
        """List every file, or fail as the network does."""
        if self.fails is not None:
            raise self.fails
        changed = datetime(2026, 11, 2, 9, tzinfo=UTC)
        return [
            DriveFile(
                id=name,
                name=name,
                mime_type="application/octet-stream",
                modified_time=changed,
                size=len(body),
                parent_path="",
            )
            for name, body in _FILES.items()
        ]

    def download_to(
        self, file_id: str, destination: Path, *, export_mime: str | None = None
    ) -> None:
        """Write the file."""
        del export_mime
        destination.write_bytes(_FILES[file_id])


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A new vault, with a journal, run from the folder that holds both."""
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["init", "--vault", "vault"])
    assert result.exit_code == 0, result.output
    (tmp_path / "personal" / "journal").mkdir(parents=True)
    page = tmp_path / "personal" / "journal" / "page.md"
    page.write_text("# A page\n\nThe river is low.\n", encoding="utf-8")
    return tmp_path / "vault"


@pytest.fixture
def drive(vault: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[type[_Drive]]:
    """That vault, signed in to Drive."""
    monkeypatch.setattr(gdrive, "GoogleApiDriveClient", _Drive)
    token = {"expiry": "2099-01-01T00:00:00Z", "refresh_token": "r"}
    (vault.parent / "token.json").write_text(json.dumps(token), encoding="utf-8")
    yield _Drive
    _Drive.fails = None


def _sync(vault: Path) -> tuple[dict[str, Any], str]:
    """Run the scheduled pass; return each source's record and what it printed."""
    result = CliRunner().invoke(app, ["sync", "--tier", "A", "--vault", str(vault)])
    assert result.exit_code == 0, result.output
    state = vault / "00-Creek-Meta" / "State" / "sync" / "last-run.json"
    said = " ".join(result.output.split())
    return json.loads(state.read_text(encoding="utf-8"))["sources"], said


def _titles(vault: Path) -> list[str]:
    """The title of every note."""
    notes = (vault / "01-Fragments").rglob("*.md")
    lines = [line for note in notes for line in note.read_text("utf-8").splitlines()]
    return sorted(
        line.removeprefix("title: ") for line in lines if line.startswith("title: ")
    )


def test_a_new_vault_syncs_its_journal(vault: Path) -> None:
    """Nobody connected Drive, and it comes first in the alphabet."""
    sources, said = _sync(vault)

    assert sources["journal"]["ingested"] == 1
    assert "credentials.json not found" in sources["gdrive"]["failures"][0]
    assert "sync.sources.gdrive to false" in said


def test_a_scheduled_run_never_waits_for_a_browser(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With credentials and no token, Google's client opens one and waits."""
    monkeypatch.setattr(gdrive.GoogleApiDriveClient, "list_files", pytest.fail)
    (vault.parent / "credentials.json").write_text("{}", encoding="utf-8")

    sources, _ = _sync(vault)

    assert "creek sync --source gdrive" in sources["gdrive"]["failures"][0]


def test_a_person_at_a_terminal_is_let_through_to_sign_in(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run above tells them to do this, and it files what it fetches."""
    monkeypatch.setattr(gdrive, "GoogleApiDriveClient", _Drive)
    monkeypatch.setattr("creek.cli._is_interactive", lambda: True)
    (vault.parent / "credentials.json").write_text("{}", encoding="utf-8")

    sources, _ = _sync(vault)

    assert sources["gdrive"]["ingested"] == 2


def test_what_drive_holds_becomes_notes(vault: Path, drive: type[_Drive]) -> None:
    """Each file is read by its own reader, once."""
    del drive

    first, said = _sync(vault)
    second, _ = _sync(vault)

    assert _titles(vault) == ["A page", "On herons", "plants"]
    assert first["gdrive"]["ingested"] == 2
    assert first["gdrive"]["failures"] == ["ingest: no reader for chats.json"]
    assert "no reader for chats.json" in said
    assert second["gdrive"]["ingested"] == 0


@pytest.mark.parametrize(
    ("raises", "says"),
    [
        (OSError("[Errno 8] no network"), "pull: OSError: [Errno 8] no network"),
        (drive_intake.DriveSyncBusyError(), "skipped: another Drive sync is running"),
        (ContentMutationBusyError(), "skipped: vault content mutation busy"),
    ],
)
def test_a_drive_that_cannot_be_read_does_not_stop_the_journal(
    vault: Path,
    drive: type[_Drive],
    monkeypatch: pytest.MonkeyPatch,
    raises: Exception,
    says: str,
) -> None:
    """Offline is the ordinary state of a laptop."""
    if isinstance(raises, OSError):
        drive.fails = raises
    else:
        monkeypatch.setattr(
            drive_intake, "sync_drive", lambda **_kwargs: (_ for _ in ()).throw(raises)
        )

    sources, said = _sync(vault)

    assert sources["journal"]["ingested"] == 1
    assert sources["gdrive"]["failures"][0].startswith(says)
    assert says in said


@pytest.mark.parametrize(
    "raises",
    [
        FileNotFoundError("01-Fragments is not there any more"),
        VaultLockTimeoutError("waited 30 s"),
        ValueError("a header that can't be read"),
    ],
)
@pytest.mark.usefixtures("drive")
def test_nothing_one_source_meets_stops_the_next(
    vault: Path, monkeypatch: pytest.MonkeyPatch, raises: Exception
) -> None:
    """An unplugged disk while Drive's files are filed, say (#2451)."""

    def _fail(**_kwargs: object) -> None:
        raise raises

    monkeypatch.setattr(drive_intake, "run_ingest", _fail)

    sources, said = _sync(vault)

    reason = f"stopped: {type(raises).__name__}: {raises}"
    assert sources["gdrive"]["failures"] == [reason]
    assert sources["journal"]["ingested"] == 1
    assert reason in said


def test_a_journal_that_fails_does_not_stop_drive(
    vault: Path, drive: type[_Drive], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every source is held apart, not only the one that needs the network."""
    del drive

    def _full(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cli, "_sync_ingest_source", _full)

    sources, _said = _sync(vault)

    assert "No space left on device" in sources["journal"]["failures"][0]
    assert sources["gdrive"]["ingested"] == 2


def test_a_drive_that_is_not_connected_says_that_first(vault: Path) -> None:
    """Settings for reading pictures matter once there is something to fetch."""
    _name_a_reader_creek_does_not_have(vault)

    sources, _ = _sync(vault)

    assert "isn't connected" in sources["gdrive"]["failures"][0]


def _name_a_reader_creek_does_not_have(vault: Path) -> None:
    """Set the vault to read pictures with something Creek never heard of."""
    settings = vault / "00-Creek-Meta" / "creek_config.yaml"
    text = settings.read_text(encoding="utf-8")
    engine = f"engine: {OCRConfig().engine}"
    assert engine in text
    settings.write_text(text.replace(engine, "engine: magic"), encoding="utf-8")


def test_a_reader_creek_does_not_have_is_said_before_anything_is_fetched(
    vault: Path, drive: type[_Drive]
) -> None:
    """A file fetched and not filed is passed over next time."""
    drive.fails = AssertionError("fetched")
    _name_a_reader_creek_does_not_have(vault)

    sources, _ = _sync(vault)

    assert "OCR configuration" in sources["gdrive"]["failures"][0]


def test_a_run_that_is_stopped_leaves_a_list_for_the_next(
    vault: Path, drive: type[_Drive], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A laptop that closes half way has fetched files it never filed."""
    del drive
    with monkeypatch.context() as patch:
        patch.setattr(drive_intake, "run_ingest", _closes)
        stopped = CliRunner().invoke(app, ["sync", "--vault", str(vault)])
    assert stopped.exit_code != 0
    assert "On herons" not in _titles(vault)

    _sync(vault)

    assert _titles(vault) == ["A page", "On herons", "plants"]


def _closes(**_kwargs: object) -> None:
    """The lid comes down."""
    raise KeyboardInterrupt


def test_a_vault_that_is_not_there_is_not_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mistyped path must not gain folders."""
    monkeypatch.chdir(tmp_path)
    missing = tmp_path / "vualt"

    result = CliRunner().invoke(app, ["sync", "--vault", str(missing)])

    assert result.exit_code == 1
    assert "Vault unavailable" in result.output
    assert not missing.exists()
