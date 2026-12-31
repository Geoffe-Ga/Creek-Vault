"""Short chat messages are joined in the vault before they are sorted (#1457).

Every test starts from notes that ``creek ingest`` filed, so what may be joined
is decided on the files an import really writes.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.classify import join_pass
from creek.classify.classify_engine import (
    ClassifySummary,
    LLMProviderUnavailableError,
    run_classify,
)
from creek.classify.join_pass import JOURNAL_RELPATH
from creek.config import CreekConfig
from creek.ingest.upload_receipts import (
    read_upload_receipts,
    receipts_path,
    record_upload_receipts,
)
from creek.link.embeddings import embeddings_cache_path
from creek.main import app
from creek.purge.engine import PurgeEngine
from creek.time import now_la
from creek.vault.index import open_index
from creek.vault.joined_notes import member_ids
from creek.vault.links import build_link_index
from creek.vault.mutations import ContentMutationHold, hold_content_mutation
from creek.vault.writer import VaultWriter
from tests.canned_model import CannedProvider, install_canned_provider

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

Said = tuple[str, str]
"""When a message was sent, and what it says."""

_TALK: Final[list[Said]] = [
    ("2026-03-04T12:00:00Z", "the herons came back"),
    ("2026-03-04T12:10:00Z", "three of them, by the weir"),
    ("2026-03-04T12:20:00Z", "one had a frog"),
]
_LONG: Final[str] = "and then " + "she walked on along the river " * 15


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A freshly initialised vault."""
    root = tmp_path / "vault"
    _run("init", "--vault", str(root))
    return root


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> CannedProvider:
    """A model that sorts whatever it is shown."""
    return install_canned_provider(monkeypatch, CannedProvider())


def _run(*args: str) -> str:
    """Run a ``creek`` command that should succeed and return what it printed."""
    result = CliRunner().invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def _package(
    folder: Path, talk: list[Said], *, channel: str = "garden", **fields: Any
) -> Path:
    """Write a Discord data package of one channel and return its folder."""
    channel_dir = folder / "messages" / f"c-{channel}"
    channel_dir.mkdir(parents=True, exist_ok=True)
    messages = [
        {
            "id": f"{channel}-{at}",
            "author": {"id": "u", "name": "wren"},
            "content": text,
            "timestamp": at,
            **fields,
        }
        for at, text in talk
    ]
    (channel_dir / "messages.json").write_text(json.dumps(messages), "utf-8")
    (channel_dir / "channel.json").write_text(
        json.dumps({"id": channel, "name": channel, "type": "text"}), "utf-8"
    )
    return folder


def _ingest(vault: Path, package: Path) -> str:
    """Import a package and return the summary line."""
    source = ("--type", "discord", "--input", str(package), "--yes")
    said = _run("ingest", *source, "--vault", str(vault))
    return next(line for line in said.splitlines() if "Ingest summary" in line)


def _notes(vault: Path) -> list[Path]:
    """Every note under ``01-Fragments``."""
    return sorted((vault / "01-Fragments").rglob("*.md"))


def _posts(vault: Path) -> list[frontmatter.Post]:
    """Every note under ``01-Fragments``, read."""
    return [frontmatter.load(str(path)) for path in _notes(vault)]


def _sort(vault: Path, **settings: Any) -> ClassifySummary:
    """Sort the whole vault."""
    config = CreekConfig()
    config.classification = config.classification.model_copy(update=settings)
    return run_classify(vault_path=vault, config=config, method="llm", force=False)


def _change(path: Path, **header: Any) -> None:
    """Add lines to a note's header, and leave its file as old as it was."""
    stat = path.stat()
    post = frontmatter.load(str(path))
    post.metadata.update(header)
    path.write_text(frontmatter.dumps(post) + "\n", "utf-8")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


# ---- joining ----


def test_a_talk_is_sorted_as_one_note(
    vault: Path, tmp_path: Path, model: CannedProvider
) -> None:
    """The model is asked once, about all of it, and the messages' files go."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    ids = {post["id"] for post in _posts(vault)}
    names = {path.stem for path in _notes(vault)}
    assert len(ids) == len(names) == 3

    summary = _sort(vault)

    (note,) = _posts(vault)
    assert note.content == (
        "# #garden\n\n**wren**: the herons came back\n\n"
        "**wren**: three of them, by the weir\n\n**wren**: one had a frog"
    )
    assert note["classification_method"] == "llm"
    assert note["privacy_tier"] == "personal"
    assert set(member_ids(note.metadata)) == ids
    assert set(note["aliases"]) == names
    assert (summary.messages_joined, summary.notes_joined) == (3, 1)
    assert (summary.total, summary.classified, summary.errors) == (1, 1, ())
    assert len(model.prompts) == 1
    assert "one had a frog" in model.prompts[0]
    assert not vault.joinpath(*JOURNAL_RELPATH).exists()


def test_a_second_pass_changes_nothing(
    vault: Path, tmp_path: Path, model: CannedProvider
) -> None:
    """Whether or not the first one could sort what it joined."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    _sort(vault)
    held = {path: path.read_bytes() for path in _notes(vault)}

    again = _sort(vault)

    assert {path: path.read_bytes() for path in _notes(vault)} == held
    assert (again.messages_joined, again.notes_joined) == (0, 0)
    assert len(model.prompts) == 1


def test_later_messages_do_not_grow_a_joined_note(
    vault: Path, tmp_path: Path, model: CannedProvider
) -> None:
    """It is sorted. What was said after it becomes a note of its own."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    _sort(vault)
    (first,) = _notes(vault)
    held = first.read_bytes()
    more = [("2026-03-04T12:30:00Z", "gone now"), ("2026-03-04T12:40:00Z", "all three")]
    _ingest(vault, _package(tmp_path / "p2", _TALK + more))

    assert _sort(vault).messages_joined == 2

    assert first.read_bytes() == held
    assert len(_notes(vault)) == 2
    assert len(model.prompts) == 2


@pytest.mark.usefixtures("model")
def test_a_long_message_stands_alone_between_two_joined_notes(
    vault: Path, tmp_path: Path
) -> None:
    """In the vault as in the rules."""
    later = [
        ("2026-03-04T12:30:00Z", _LONG),
        ("2026-03-04T12:40:00Z", "home now"),
        ("2026-03-04T12:50:00Z", "wet feet"),
    ]
    _ingest(vault, _package(tmp_path / "p", _TALK + later))

    summary = _sort(vault)

    assert (summary.messages_joined, summary.notes_joined) == (5, 2)
    assert sorted(len(member_ids(post.metadata)) for post in _posts(vault)) == [0, 2, 3]


@pytest.mark.usefixtures("model")
def test_an_intimate_message_is_not_joined_with_a_personal_one(
    vault: Path, tmp_path: Path
) -> None:
    """Each note stays at the level its words were marked with."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    said = ("2026-03-04T12:30:00Z", "do not tell"), ("2026-03-04T12:40:00Z", "ever")
    _ingest(
        vault,
        _package(tmp_path / "q", list(said), privacy_tier="intimate"),
    )

    _sort(vault)

    levels = {
        post.content.count("**wren**"): post["privacy_tier"] for post in _posts(vault)
    }
    assert levels == {3: "personal", 2: "intimate"}


@pytest.mark.usefixtures("model")
def test_the_switch_turns_it_off(vault: Path, tmp_path: Path) -> None:
    """``classification.join_short_chats: false`` sorts each message by itself."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    summary = _sort(vault, join_short_chats=False)
    assert (summary.classified, summary.notes_joined) == (3, 0)


@pytest.mark.usefixtures("model")
def test_a_pass_over_named_notes_joins_nothing(vault: Path, tmp_path: Path) -> None:
    """Its caller holds the ids it asked for."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    ids = [str(post["id"]) for post in _posts(vault)]
    summary = run_classify(
        vault_path=vault,
        config=CreekConfig(),
        method="llm",
        force=False,
        fragment_ids=ids,
    )
    assert (summary.classified, summary.notes_joined) == (3, 0)


def test_without_a_model_nothing_is_joined(
    vault: Path, tmp_path: Path, model: CannedProvider
) -> None:
    """The pass refuses before it touches a note."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    model.available = False
    with pytest.raises(LLMProviderUnavailableError):
        _sort(vault)
    assert len(_notes(vault)) == 3


def _by_hand(vault: Path, path: Path) -> None:
    """Somebody opens the note a day after its import."""
    later = path.stat().st_mtime + 86_400
    os.utime(path, (later, later))


def _moved(vault: Path, path: Path) -> None:
    """The owner files it elsewhere."""
    folder = path.parent / "Kept"
    folder.mkdir()
    path.rename(folder / path.name)


def _cited(vault: Path, path: Path) -> None:
    """Another page names it by its id."""
    page = vault / "04-Praxis" / "a page.md"
    page.write_text(f"See {frontmatter.load(str(path))['id']}.", "utf-8")


def _linked(vault: Path, path: Path) -> None:
    """Another page links to it."""
    (vault / "08-Decisions" / "a page.md").write_text(f"[[{path.stem}|this]]", "utf-8")


def _linked_as_a_file(vault: Path, path: Path) -> None:
    """Another page links to it the way Markdown does."""
    to = f"../01-Fragments/Messages/{path.name.replace(' ', '%20')}"
    (vault / "08-Decisions" / "a page.md").write_text(f"[this]({to})", "utf-8")


def _copied(vault: Path, path: Path) -> None:
    """A sync left the note there twice."""
    path.with_name("conflicted copy.md").write_bytes(path.read_bytes())


@pytest.mark.usefixtures("model")
@pytest.mark.parametrize(
    "touch",
    [
        lambda _vault, path: _change(path, tags=["heron"]),
        lambda _vault, path: _change(path, threads=["[[Herons]]"]),
        lambda _vault, path: _change(path, contains=["email"]),
        lambda _vault, path: _change(path, mood="calm"),
        lambda _vault, path: _change(path, classification_method="manual"),
        lambda _vault, path: _change(
            path, source=frontmatter.load(str(path))["source"] | {"note": "mine"}
        ),
        _by_hand,
        _moved,
        _cited,
        _linked,
        _linked_as_a_file,
        _copied,
    ],
    ids=[
        "tagged",
        "threaded",
        "flagged",
        "a-line-of-its-own",
        "sorted",
        "a-line-in-its-source",
        "edited",
        "moved",
        "cited",
        "linked",
        "linked-as-a-file",
        "copied",
    ],
)
def test_a_note_somebody_or_something_touched_is_left_alone(
    vault: Path, tmp_path: Path, touch: Callable[[Path, Path], None]
) -> None:
    """The first of three, so that the other two are still joined."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    first = next(path for path in _notes(vault) if "came back" in path.read_text())
    note_id = frontmatter.load(str(first))["id"]
    touch(vault, first)

    summary = _sort(vault)

    assert summary.messages_joined == 2
    assert note_id in {post["id"] for post in _posts(vault)}


@pytest.mark.usefixtures("model")
def test_a_link_to_a_message_still_opens_its_words(vault: Path, tmp_path: Path) -> None:
    """One chat note that links to another isn't looked for, so the name is kept."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    names = [path.stem for path in _notes(vault)]
    _sort(vault)
    (note,) = _notes(vault)
    links = build_link_index(vault)
    assert [links.resolve(name) for name in names] == [note] * 3


@pytest.mark.usefixtures("model")
def test_the_messages_leave_no_row_and_no_vector(vault: Path, tmp_path: Path) -> None:
    """Neither in the index nor in the vectors a link pass took of them."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    _ingest(vault, _package(tmp_path / "p", _TALK))
    ids = [str(post["id"]) for post in _posts(vault)]
    cache = embeddings_cache_path(vault)
    pq.write_table(pa.table({"fragment_id": [*ids, "frag-kept"]}), cache)

    _sort(vault)

    (note,) = _posts(vault)
    assert pq.read_table(cache)["fragment_id"].to_pylist() == ["frag-kept"]
    with open_index(vault) as index:
        assert [row.id for row in index.iter()] == [note["id"]]


@pytest.mark.usefixtures("model")
def test_an_uploaded_document_goes_on_naming_its_note(
    vault: Path, tmp_path: Path
) -> None:
    """A receipt whose note is gone would read as an erased document."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    ids = [str(post["id"]) for post in _posts(vault)]
    record_upload_receipts(
        vault,
        consumer="c",
        external_id="e",
        filename="chats.zip",
        tier="personal",
        fragment_ids=[*ids, "frag-other"],
        at=now_la(),
    )

    _sort(vault)

    (note,) = _posts(vault)
    named = [receipt.fragment_id for receipt in read_upload_receipts(vault)]
    assert named == [note["id"], "frag-other"]

    PurgeEngine(vault).purge_fragment(ids[0])
    assert [receipt.fragment_id for receipt in read_upload_receipts(vault)] == [
        "frag-other"
    ]
    assert not any(each in receipts_path(vault).read_text() for each in ids)


def test_the_command_says_what_it_joined(
    vault: Path, tmp_path: Path, model: CannedProvider
) -> None:
    """In one line, and only when there was something."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    line = "Joined 3 short messages into 1 note."
    assert line in _run("classify", "--vault", str(vault))
    assert "Joined" not in _run("classify", "--vault", str(vault))
    assert len(model.prompts) == 1


@pytest.mark.usefixtures("model")
def test_the_lock_is_let_go_between_batches(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A journal save doesn't wait for a whole history of chats."""
    for channel in ("garden", "river"):
        _ingest(vault, _package(tmp_path / channel, _TALK, channel=channel))
    monkeypatch.setattr(join_pass, "NOTES_A_BATCH", 1)
    held_while_away: list[int] = []
    released = ContentMutationHold.released

    def _someone_else_writes(hold: ContentMutationHold) -> Any:
        context = released(hold)

        class _Away:
            def __enter__(self) -> None:
                context.__enter__()
                with hold_content_mutation(vault):
                    held_while_away.append(len(_notes(vault)))

            def __exit__(self, *error: object) -> None:
                context.__exit__(None, None, None)

        return _Away()

    monkeypatch.setattr(ContentMutationHold, "released", _someone_else_writes)
    assert _sort(vault).notes_joined == 2
    assert held_while_away[:2] == [4, 2]


# ---- a pass that is killed ----


class _KilledError(BaseException):
    """The process stops here."""


def _killed_after(
    monkeypatch: pytest.MonkeyPatch, method: str, calls: int
) -> Callable[[], None]:
    """Make the writer's *method* the last thing a pass does, on its nth call."""
    real = getattr(VaultWriter, method)
    done: list[None] = []

    def _then_die(writer: VaultWriter, *args: Any, **kwargs: Any) -> Any:
        if len(done) == calls:
            raise _KilledError
        done.append(None)
        return real(writer, *args, **kwargs)

    monkeypatch.setattr(VaultWriter, method, _then_die)
    return lambda: monkeypatch.setattr(VaultWriter, method, real)


@pytest.mark.usefixtures("model")
@pytest.mark.parametrize("removed", [0, 1, 2])
def test_a_pass_killed_while_it_removes_is_finished_by_the_next(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, removed: int
) -> None:
    """No message is lost, and none is there twice."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    revive = _killed_after(monkeypatch, "remove_fragment", removed)
    with pytest.raises(_KilledError):
        _sort(vault)
    revive()
    assert len(_notes(vault)) == 4 - removed
    later = [("2026-03-04T12:30:00Z", "gone now")]
    _ingest(vault, _package(tmp_path / "p2", _TALK + later))

    summary = _sort(vault)

    said = "\n".join(post.content for post in _posts(vault))
    assert [said.count(text) for _at, text in _TALK + later] == [1, 1, 1, 1]
    assert summary.errors == ()
    assert not vault.joinpath(*JOURNAL_RELPATH).exists()


@pytest.mark.usefixtures("model")
def test_a_pass_killed_before_it_writes_has_done_nothing(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The journal names a note that was never made."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    revive = _killed_after(monkeypatch, "write_fragment", 0)
    with pytest.raises(_KilledError):
        _sort(vault)
    revive()
    assert vault.joinpath(*JOURNAL_RELPATH).exists()

    assert _sort(vault).messages_joined == 3
    assert len(_notes(vault)) == 1


@pytest.mark.usefixtures("model")
def test_a_note_cut_off_while_it_was_written_is_made_again(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its messages are all still there, so what stands of it goes."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    revive = _killed_after(monkeypatch, "remove_fragment", 0)
    with pytest.raises(_KilledError):
        _sort(vault)
    revive()
    (joined,) = (path for path in _notes(vault) if "joined_from" in path.read_text())
    joined.write_text(joined.read_text().partition("weir")[0], "utf-8")

    _sort(vault)

    (note,) = _posts(vault)
    assert "one had a frog" in note.content


@pytest.mark.usefixtures("model")
def test_a_note_that_does_not_read_back_costs_no_message(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The messages go only once their words are seen in the new file."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    held = _notes(vault)
    real = VaultWriter.write_fragment

    def _loses_the_end(
        writer: VaultWriter, fragment: Any, body: str = "", **kwargs: Any
    ) -> Path:
        return real(writer, fragment, body[:-4], **kwargs)

    monkeypatch.setattr(VaultWriter, "write_fragment", _loses_the_end)
    summary = _sort(vault)

    assert _notes(vault) == held
    assert summary.notes_joined == 0
    assert "could not be read back" in summary.errors[0]


@pytest.mark.usefixtures("model")
def test_a_message_edited_at_that_very_moment_is_kept(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the owner just wrote is in no other file."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    edited = _notes(vault)[0]
    real = VaultWriter.write_fragment

    def _meanwhile(writer: VaultWriter, *args: Any, **kwargs: Any) -> Path:
        edited.write_text(edited.read_text() + "\nmine, just now\n", "utf-8")
        return real(writer, *args, **kwargs)

    monkeypatch.setattr(VaultWriter, "write_fragment", _meanwhile)
    _sort(vault)

    assert "mine, just now" in edited.read_text()
    assert len(_notes(vault)) == 2


def test_a_file_that_cannot_be_removed_is_not_sorted_and_goes_next_time(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: CannedProvider
) -> None:
    """Its words are in the joined note, so the model isn't asked twice."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    with monkeypatch.context() as patched:

        def _refuse(_writer: VaultWriter, _note: Path) -> None:
            raise PermissionError

        patched.setattr(VaultWriter, "remove_fragment", _refuse)
        summary = _sort(vault)
    assert "could not be removed" in summary.errors[0]
    assert len(_notes(vault)) == 4
    assert len(model.prompts) == 1

    again = _sort(vault)

    assert again.errors == ()
    assert again.notes_joined == 0
    assert len(_notes(vault)) == 1
    assert len(model.prompts) == 1


@pytest.mark.usefixtures("model")
def test_vectors_that_cannot_be_read_are_tried_again(
    vault: Path, tmp_path: Path
) -> None:
    """The notes are joined and sorted, and the pass says what is left to do."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    cache = embeddings_cache_path(vault)
    cache.write_bytes(b"not a table")

    first = _sort(vault)
    assert (first.classified, first.notes_joined) == (1, 1)
    assert "vectors could not be removed" in first.errors[0]
    assert vault.joinpath(*JOURNAL_RELPATH).exists()

    cache.unlink()
    assert _sort(vault).errors == ()
    assert not vault.joinpath(*JOURNAL_RELPATH).exists()


@pytest.mark.usefixtures("model")
def test_a_joined_note_nobody_can_read_is_left_for_its_owner(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken header may be a slip of the hand, so nothing is thrown away."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    revive = _killed_after(monkeypatch, "remove_fragment", 3)
    monkeypatch.setattr(join_pass._Joining, "settle", _die)
    with pytest.raises(_KilledError):
        _sort(vault)
    revive()
    monkeypatch.undo()
    install_canned_provider(monkeypatch, CannedProvider())
    (note,) = _notes(vault)
    note.write_text(note.read_text().replace("tags:", "tags: ]"), "utf-8")
    held = note.read_bytes()

    summary = _sort(vault)

    assert "could not be read" in summary.errors[0]
    assert note.read_bytes() == held
    assert vault.joinpath(*JOURNAL_RELPATH).exists()


def _die(_joining: object) -> None:
    """The process stops before it settles anything."""
    raise _KilledError


def test_a_folder_that_is_no_vault_is_left_alone(tmp_path: Path) -> None:
    """There is nowhere to write a joined note."""
    outcome = join_pass.join_short_chats(tmp_path, between_batches=lambda _files: None)
    assert outcome == join_pass.JoinOutcome()


# ---- importing again ----


@pytest.mark.usefixtures("model")
def test_importing_again_files_nothing(vault: Path, tmp_path: Path) -> None:
    """Neither from the same download nor from a later one, elsewhere."""
    package = _package(tmp_path / "p", _TALK)
    _ingest(vault, package)
    _sort(vault)
    held = {path: path.read_bytes() for path in _notes(vault)}

    for source in (package, _package(tmp_path / "later", _TALK)):
        assert "0 created, 0 updated, 3 unchanged" in _ingest(vault, source)
        assert _sort(vault).notes_joined == 0

    assert {path: path.read_bytes() for path in _notes(vault)} == held


@pytest.mark.usefixtures("model")
def test_a_better_reading_of_a_message_does_not_replace_the_joined_note(
    vault: Path, tmp_path: Path
) -> None:
    """An older Creek left attachments out (#2495). One piece is not the whole."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    _sort(vault)
    (note,) = _notes(vault)
    held = note.read_bytes()
    files = [{"fileName": "heron.jpg", "url": ""}]
    better = _package(tmp_path / "p2", _TALK, attachments=files)

    for _time in range(2):
        assert "0 created, 0 updated, 3 unchanged" in _ingest(vault, better)
    assert _notes(vault) == [note]
    assert note.read_bytes() == held


@pytest.mark.usefixtures("model")
def test_a_message_edited_at_its_source_is_a_new_note(
    vault: Path, tmp_path: Path
) -> None:
    """As it is without joining. The joined note keeps what was said first."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    _sort(vault)
    (note,) = _notes(vault)
    held = note.read_bytes()
    edited = [*_TALK[:2], (_TALK[2][0], "one had a newt")]

    assert "1 created" in _ingest(vault, _package(tmp_path / "p2", edited))
    _sort(vault)

    assert note.read_bytes() == held
    assert sorted(len(member_ids(post.metadata)) for post in _posts(vault)) == [0, 3]


def test_process_joins_what_it_brings_before_it_asks(
    vault: Path, tmp_path: Path, model: CannedProvider
) -> None:
    """The same note as sorting in the vault makes, and nothing on a second run."""
    package = _package(tmp_path / "p", _TALK)
    command = ("process", "--source", str(package), "--vault", str(vault), "--yes")

    first = _run(*command)

    (note,) = _posts(vault)
    asked = [prompt for prompt in model.prompts if "one had a frog" in prompt]
    assert "Joined 3 short messages into 1 note." in first
    assert "Fragments created: 1" in first
    assert note["classification_method"] == "llm"
    assert len(member_ids(note.metadata)) == 3
    assert len(asked) == 1

    second = _run(*command)
    assert "Fragments created: 0" in second
    assert "Joined" not in second
    assert "Already in your vault: 3" in second

    other = tmp_path / "other"
    _run("init", "--vault", str(other))
    _ingest(other, package)
    _sort(other)
    (same,) = _posts(other)
    assert (same["id"], same.content) == (note["id"], note.content)


@pytest.mark.usefixtures("model")
def test_process_does_not_join_across_a_note_the_vault_holds(
    vault: Path, tmp_path: Path
) -> None:
    """What was filed before still stands between its neighbours."""
    _ingest(vault, _package(tmp_path / "p", _TALK[1:2]))
    package = _package(tmp_path / "p2", _TALK)
    source = ("--source", str(package), "--vault", str(vault), "--yes")
    assert "Joined" not in _run("process", *source)
    assert len(_notes(vault)) == 3


# ---- erasing ----


@pytest.fixture
def joined(vault: Path, tmp_path: Path, model: CannedProvider) -> list[str]:
    """The ids of three messages that were joined in *vault*, beside a fourth note."""
    del model
    _ingest(vault, _package(tmp_path / "p", _TALK))
    ids = [str(post["id"]) for post in _posts(vault)]
    _sort(vault)
    _ingest(vault, _package(tmp_path / "q", [("2026-05-05T09:00:00Z", "swallows")]))
    return ids


def _everything(vault: Path) -> str:
    """What every file of the vault says, but for the record of erasures."""
    return "\n".join(
        path.read_bytes().decode("utf-8", "replace")
        for path in vault.rglob("*")
        if path.is_file() and "audit" not in path.parts
    )


def test_erasing_one_message_erases_the_note_that_holds_it(
    vault: Path, joined: list[str]
) -> None:
    """Whole, with every trace of the ids and names its messages had."""
    page = vault / "04-Praxis" / "mine.md"
    note = next(post for post in _posts(vault) if "joined_from" in post.metadata)
    link = f"[[{note['aliases'][1]}]]"
    page.write_text(f"I said so in {joined[1]}{link}, and in frag-other.", "utf-8")

    result = PurgeEngine(vault).purge_fragment(joined[0])

    (left,) = _posts(vault)
    assert "swallows" in left.content
    assert (result.fragments_affected, result.joined_messages_erased) == (1, 3)
    assert set(joined) < set(result.affected_fragment_ids)
    assert (result.provenance_scrubbed, result.wikilinks_removed) == (1, 1)
    assert page.read_text() == "I said so in [purged], and in frag-other."
    remains = _everything(vault)
    assert not [each for each in (*joined, "2026-03-04") if each in remains]


def test_a_dry_run_says_that_the_note_goes_whole(
    vault: Path, joined: list[str]
) -> None:
    """Before anything is erased, and it erases nothing."""
    held = _everything(vault)
    said = _run("purge", "fragment", joined[2], "--vault", str(vault), "--dry-run")
    assert "Fragments affected: 1" in said
    assert "Joined chat messages erased: 3." in said
    assert "goes whole, also when you asked for one of them" in said
    assert _everything(vault) == held


def test_a_past_report_that_names_a_joined_message_is_pointed_out(
    vault: Path, joined: list[str]
) -> None:
    """It was written when the message was a note of its own (#2631)."""
    report = vault / "00-Creek-Meta" / "State" / "2026-W10.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    said = f"# Week 10\n\n- `{joined[1]}` has no links yet\n"
    report.write_text(said, "utf-8")

    result = PurgeEngine(vault).purge_fragment(joined[0])

    (mention,) = result.report_mentions
    assert (mention.path, mention.lines) == ("00-Creek-Meta/State/2026-W10.md", "3")
    assert report.read_text("utf-8") == said


@pytest.mark.parametrize("scope", ["source", "daterange", "joined id"])
def test_every_other_scope_finds_a_joined_note(
    vault: Path, joined: list[str], scope: str
) -> None:
    """By what it says of its source and its day, which every message shared."""
    engine = PurgeEngine(vault)
    if scope == "source":
        result = engine.purge_source("discord")
    elif scope == "daterange":
        from datetime import date

        result = engine.purge_daterange(date(2026, 3, 4), date(2026, 3, 4))
    else:
        note = next(post for post in _posts(vault) if "joined_from" in post.metadata)
        result = engine.purge_fragment(str(note["id"]))
    assert result.joined_messages_erased == 3
    assert not any(each in _everything(vault) for each in joined)


@pytest.mark.usefixtures("model")
def test_erasing_after_a_killed_pass_takes_both_copies(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message's own file can stand beside the note that holds it."""
    _ingest(vault, _package(tmp_path / "p", _TALK))
    ids = {
        text: post["id"]
        for post in _posts(vault)
        for _at, text in _TALK
        if text in post.content
    }
    revive = _killed_after(monkeypatch, "remove_fragment", 1)
    with pytest.raises(_KilledError):
        _sort(vault)
    revive()

    PurgeEngine(vault).purge_fragment(ids[_TALK[0][1]])

    assert _notes(vault) == []
    _sort(vault)
    assert not any(text in _everything(vault) for _at, text in _TALK)


@pytest.mark.usefixtures("model")
def test_what_was_erased_can_be_imported_again(vault: Path, joined: list[str]) -> None:
    """The messages are new then, since nothing remembers them."""
    PurgeEngine(vault).purge_fragment(joined[0])
    package = _package(vault.parent / "p", _TALK)
    assert "3 created" in _ingest(vault, package)
