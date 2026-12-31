"""An erasure says which kept reports name the note, and changes none (#2631).

The owner keeps past state and lint reports. Every report here holds made-up
words, and the ones that a generator can write are written by it.
"""

from __future__ import annotations

import json
import re
import shlex
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.generate.state import StateReportGenerator
from creek.lint.runner import LintRunner
from creek.models import (
    Fragment,
    FragmentSource,
    PrivacyTier,
    SourcePlatform,
)
from creek.purge.audit import PurgeAuditLog, ReportMention
from creek.purge.engine import VAULT_PURGE_CONFIRMATION, PurgeEngine
from creek.purge.report_mentions import (
    ErasedNames,
    find_mentions,
    line_numbers,
    line_ranges,
)
from creek.purge.report_redaction import REDACTED, redact_report
from creek.scaffold import scaffold_vault
from creek_mcp.tools.purge import purge_fragment_tool
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.purge.engine import PurgeResult

ERASED = "frag-2631e0aa"
KEPT = "frag-2631f1bb"
TITLE = "Quillbright over Mirrowfen"
ALIAS = "The heron ledger"
STEM = "2026-02-09-quillbright-draft"
ORIGINAL = "/exports/2631.md"
WHEN = datetime(2026, 2, 9, 12, tzinfo=UTC)
STATE = "00-Creek-Meta/State"
LOG = "00-Creek-Meta/Processing-Log"
WEEKLY = f"{STATE}/2026-W07.md"
LINT = f"{LOG}/lint-2026-02-10.md"
QUEUE = f"{LOG}/review-queue-2026-02-10_101500.md"
ELEVATED = "test-elevated-secret-" + "c" * 20

SCOPES: dict[str, Callable[[PurgeEngine], PurgeResult]] = {
    "fragment": lambda engine: engine.purge_fragment(ERASED),
    "source": lambda engine: engine.purge_source("journal"),
    "source-path": lambda engine: engine.purge_source_path(ORIGINAL),
    "daterange": lambda engine: engine.purge_daterange(WHEN.date(), WHEN.date()),
}


def _write_note(vault: Path, fragment_id: str, title: str, **changes: Any) -> Path:
    """Write one note; *changes* are extra front matter keys."""
    erased = fragment_id != KEPT
    when = WHEN if erased else datetime(2026, 5, 1, tzinfo=UTC)
    fragment = Fragment(
        id=fragment_id,
        title=title,
        source=FragmentSource(
            platform=SourcePlatform.JOURNAL if erased else SourcePlatform.MARKDOWN,
            original_file=ORIGINAL if erased else None,
        ),
        created=when,
        ingested=when,
        privacy_tier=PrivacyTier.OPEN,
    )
    return write_fragment_file(
        vault=vault, fragment=fragment, body="A plain body.", extras=changes
    )


def _report(vault: Path, relpath: str, *lines: str) -> Path:
    """Write a report of *lines*."""
    page = vault / relpath
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_bytes("".join(f"{line}\n" for line in lines).encode())
    return page


def _reports(vault: Path) -> dict[str, bytes]:
    """Return every page in the two report folders with its bytes."""
    return {
        str(page.relative_to(vault)): page.read_bytes()
        for folder in (STATE, LOG)
        for page in (vault / folder).glob("*.md")
    }


def _places(result: PurgeResult) -> dict[str, str]:
    """Return where a purge says the erased notes are named."""
    return {mention.path: mention.lines for mention in result.report_mentions}


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault with a note to erase, one to keep, and three reports."""
    root = tmp_path / "my vault"
    scaffold_vault(root)
    note = _write_note(root, ERASED, TITLE, aliases=[ALIAS])
    note.rename(note.with_name(f"{STEM}.md"))
    _write_note(root, KEPT, "Harbour lights")
    _report(
        root,
        WEEKLY,
        "---",
        "type: state-report",
        "content_tier: intimate",
        "---",
        "",
        "# Creek state — 2026-W07",
        "- Harbour lights — 2 fragment(s)",
        f"- {TITLE.upper()} — You wrote 'x' during a rising stretch",
        f"- `{ERASED}` ↔ `{KEPT}` — similarity 0.81, gap 3d",
        f"- `01-Fragments/Notes/{STEM}.md`",
        f"- see [[{ALIAS}|that one]]",
        "- Quillbright alone, and Mirrowfen alone",
    )
    _report(root, LINT, "# Creek lint report — 2026-02-10", f"- `{TITLE}` (`x`)")
    _report(root, QUEUE, "# Classification Review Queue", f"- [ ] **{TITLE}**")
    return root


@pytest.mark.parametrize("scope", SCOPES)
def test_every_scoped_purge_says_where_and_changes_no_report(
    vault: Path, scope: str
) -> None:
    """The preview and the purge name the same lines; no report byte moves."""
    before = _reports(vault)

    preview = SCOPES[scope](PurgeEngine(vault, dry_run=True))
    applied = SCOPES[scope](PurgeEngine(vault))

    assert applied.affected_fragment_ids == [ERASED]
    assert _places(applied) == {WEEKLY: "8-11", LINT: "2", QUEUE: "2"}
    assert preview.report_mentions == applied.report_mentions
    assert applied.reports_unread == []
    assert _reports(vault) == before


def test_a_link_and_an_id_left_in_a_report_are_not_counted_as_removed(
    vault: Path,
) -> None:
    """The counts are of what the purge took out, and it takes out neither."""
    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert (result.wikilinks_removed, result.provenance_scrubbed) == (0, 0)


def test_a_page_that_links_to_a_report_does_not_open_it_to_the_scrub(
    vault: Path,
) -> None:
    """A rewrite goes through a link, so the file behind it is what counts."""
    (vault / "02-Threads/Active/week.md").symlink_to(vault / WEEKLY)
    before = _reports(vault)

    PurgeEngine(vault).purge_fragment(ERASED)

    assert _reports(vault) == before


def test_the_log_keeps_the_places_and_none_of_the_words(vault: Path) -> None:
    """``purge.jsonl`` outlives every purge, so it says where and never what."""
    PurgeEngine(vault).purge_fragment(ERASED)

    log = PurgeAuditLog(vault)
    outcome = log.read()[-1]
    log.verify()
    assert ReportMention(path=WEEKLY, lines="8-11") in outcome.report_mentions
    raw = log.log_path.read_text(encoding="utf-8").casefold()
    assert not any(word in raw for word in ("quillbright", "mirrowfen", "heron"))


def test_the_places_are_logged_when_a_purge_breaks_off(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A note is gone before the last step, so where it was named is kept."""

    def _fail(_self: PurgeEngine, _ids: list[str]) -> int:
        raise OSError("made up")

    monkeypatch.setattr(PurgeEngine, "_purge_cache_for", _fail)
    with pytest.raises(OSError, match="made up"):
        PurgeEngine(vault).purge_fragment(ERASED)

    outcome = PurgeAuditLog(vault).read()[-1]
    assert outcome.status == "partial"
    assert outcome.report_mentions


def test_one_engine_starts_each_purge_with_no_names(vault: Path) -> None:
    """The second purge answers for its own note alone."""
    engine = PurgeEngine(vault)
    engine.purge_fragment(ERASED)

    assert _places(engine.purge_fragment(KEPT)) == {WEEKLY: "7,9"}


def test_the_mcp_tool_carries_the_same_places(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent that purges is told where to look, and none of the words."""
    monkeypatch.setenv("CREEK_MCP_ELEVATED_TOKEN", ELEVATED)

    answer = purge_fragment_tool(
        vault_path=vault, fragment_id=ERASED, auth_token=ELEVATED, dry_run=True
    )

    assert {"path": WEEKLY, "lines": "8-11"} in answer["report_mentions"]
    assert answer["reports_unread"] == []
    assert "Mirrowfen" not in json.dumps(answer["report_mentions"])


def test_the_reports_creek_writes_are_searched(vault: Path) -> None:
    """A lint and a state report made by their own generators name the note."""
    for page in (*(vault / STATE).glob("*.md"), *(vault / LOG).glob("*.md")):
        page.unlink()
    _write_note(vault, "frag-2631dead", "Wander", parent_id=ERASED)
    (vault / "02-Threads/Active/t.md").write_text(
        f"---\ntype: thread\ntitle: T\n---\n[[{TITLE} two]]\n", encoding="utf-8"
    )
    runner = LintRunner(vault, today=date(2026, 5, 2))
    runner.write(runner.run())
    StateReportGenerator(vault, today=date(2026, 5, 2)).write()

    result = PurgeEngine(vault).purge_fragment(ERASED)

    places = _places(result)
    assert set(places) == {f"{LOG}/lint-2026-05-02.md", f"{STATE}/2026-W18.md"}
    for relpath, lines in places.items():
        text = (vault / relpath).read_text(encoding="utf-8").split("\n")
        named = {n for n, line in enumerate(text, 1) if re.search("(?i)quillb", line)}
        assert named
        assert named <= set(line_numbers(lines, len(text)))


def test_latest_is_reported_once_when_it_is_a_link_and_twice_when_a_copy(
    vault: Path,
) -> None:
    """A copy holds the words too; a link is the weekly file itself."""
    latest = vault / STATE / "latest.md"
    latest.symlink_to("2026-W07.md")
    linked = _places(PurgeEngine(vault, dry_run=True).purge_fragment(ERASED))
    latest.unlink()
    latest.write_bytes((vault / WEEKLY).read_bytes())
    copied = _places(PurgeEngine(vault, dry_run=True).purge_fragment(ERASED))

    assert f"{STATE}/latest.md" not in linked
    assert copied[f"{STATE}/latest.md"] == copied[WEEKLY] == linked[WEEKLY]


def test_a_page_named_after_the_note_is_looked_for_too(vault: Path) -> None:
    """A practice page's title is the note's first sentence, which lint lists."""
    page = vault / "04-Praxis/keep-the-lamp-trimmed.md"
    page.parent.mkdir(exist_ok=True)
    page.write_text(
        "---\ntype: praxis\nid: praxis-1\ntitle: Keep the lamp trimmed\n"
        f"derived_from: [{ERASED}]\n---\nx\n",
        encoding="utf-8",
    )
    _report(vault, LINT, "- `04-Praxis/keep-the-lamp-trimmed.md` (suggestion: review)")

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert result.praxis_pages_removed == 1
    assert _places(result)[LINT] == "1"


def test_other_files_in_the_folders_are_no_reports(vault: Path) -> None:
    """Only a dated log is a report there, and a folder below State is not."""
    note = _report(vault, f"{LOG}/mine.md", f"[[{TITLE}]] and more")
    _report(vault, f"{STATE}/deeper/x.md", f"[[{TITLE}]]")

    result = PurgeEngine(vault).purge_fragment(ERASED)

    assert set(_places(result)) == {WEEKLY, LINT, QUEUE}
    assert result.wikilinks_removed == 2
    assert TITLE not in note.read_text(encoding="utf-8")


def test_a_whole_vault_purge_deletes_the_reports_and_lists_none(vault: Path) -> None:
    """There is nothing left to look at."""
    (vault / "00-Creek-Meta/creek_config.yaml").touch()

    result = PurgeEngine(vault).purge_vault(VAULT_PURGE_CONFIRMATION)

    assert result.report_mentions == []
    assert _reports(vault) == {}


# -- What counts as a name ---------------------------------------------------


def _names(*names: str, note_id: str = "") -> ErasedNames:
    """Return the names of one erased page."""
    erased = ErasedNames()
    erased.add(names, note_id=note_id)
    return erased


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("Harbour lights", "- harbour LIGHTS — You wrote it"),
        ("Harbour lights", "- `01-Fragments/Notes/2026-harbour-lights.md`"),
        ("Harbour lights", "- `x` → `Harbour%20lights.md`"),
        ("Quillbright [draft]", "- [[Quillbright [draft]]] and"),
        ("Quillbright: a *draft*", r"- Quillbright: a \*draft\* — x"),
        ("Café à Mirrowfen", "- Cafe\u0301 a\u0300 Mirrowfen"),
        ("messages", "- `messages` (single use)"),
        ("messages", "- `01-Fragments/Notes/messages.md`"),
        ("messages", "- see [[Notes/messages#top|there]]"),
        ("messages", "- see [[other|Messages]]"),
        ("messages", "- see [it](Notes/messages.md)"),
        ("messages", "- You wrote 'Messages' during a rising stretch"),
        ("messages", "- You wrote “Messages” then"),
        ("messages", "- [ ] **Messages** (`x`)"),
        ("messages", "- Messages"),
        ("Don't", "- You wrote 'Don't' during a rising stretch"),
        ("2026-02-09", "- `01-Fragments/Notes/2026-02-09.md`"),
        ("🌊", "- You wrote '🌊' then"),
        ("日本語", "- `日本語`"),
    ],
)
def test_a_line_that_names_the_note_is_found(name: str, line: str) -> None:
    """However the report wrote it, and in any case."""
    assert _names(name).are_in(line)


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("Harbour lights", "- Harbour and lights"),
        ("Harbour lights", "- Harbour lightship"),
        ("Harbour lights", ""),
        ("messages", "- 12 messages were read, and messages were kept"),
        ("messages", "- `01-Fragments/Messages/other.md`"),
        ("to do", "- there is a lot to do here"),
        ("2026-02-09", "- Old thread — last seen 2026-02-09 (3 fragment(s))"),
        ("🌊", "- a wave 🌊 in a line"),
        ("", "- anything"),
        ("  ", "- anything"),
    ],
)
def test_a_line_that_only_shares_a_word_is_not(name: str, line: str) -> None:
    """A short or common title counts only where it stands as a name."""
    assert not _names(name).are_in(line)


def test_an_id_is_found_wherever_it_stands() -> None:
    """A paradox note's file name joins two ids."""
    names = _names(note_id="frag-A")

    assert names.are_in("- `10-Liminal/Paradoxes/2026-frag-A-frag-B.md`")
    assert not names.are_in("- `frag-AB`")
    assert not ErasedNames()


# -- What cannot be read -----------------------------------------------------


def test_a_report_that_is_not_all_text_is_searched_and_named(vault: Path) -> None:
    """What can be read is searched, and the owner is told to look for the rest."""
    (vault / LINT).write_bytes(b"- \xff\n- `" + TITLE.encode() + b"`\n")

    result = PurgeEngine(vault, dry_run=True).purge_fragment(ERASED)

    assert _places(result)[LINT] == "2"
    assert result.reports_unread == [LINT]


def test_a_report_that_cannot_be_opened_is_named(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never silence: an unread report is not one that names nothing."""
    outside = _report(tmp_path, "elsewhere.md", TITLE)
    (vault / STATE / "out.md").symlink_to(outside)
    (vault / STATE / "folder.md").mkdir()
    (vault / STATE / "gone.md").symlink_to("2025-W01.md")

    result = PurgeEngine(vault, dry_run=True).purge_fragment(ERASED)

    assert result.reports_unread == [f"{STATE}/folder.md", f"{STATE}/out.md"]
    assert WEEKLY in _places(result)


def test_a_report_folder_that_is_a_link_is_named_and_not_followed(
    vault: Path, tmp_path: Path
) -> None:
    """Creek does not read a folder kept outside the vault."""
    moved = tmp_path / "State"
    (vault / STATE).rename(moved)
    (vault / STATE).symlink_to(moved)

    mentions, unread = find_mentions(vault, _names(TITLE))

    assert unread == [STATE]
    assert {mention.path for mention in mentions} == {LINT, QUEUE}


# -- Line numbers ------------------------------------------------------------


def test_line_numbers_go_both_ways() -> None:
    """What a purge prints is what ``--lines`` takes."""
    assert line_ranges([1, 2, 3, 7, 9, 10]) == "1-3,7,9-10"
    assert line_ranges([]) == ""
    assert line_numbers("9-10, 1-3,7,2", 10) == [1, 2, 3, 7, 9, 10]


@pytest.mark.parametrize(
    "said", ["", "x", "3-", "5-2", "0", "11", "1,99999999999", "1-99999999999", "-3"]
)
def test_a_line_that_is_not_there_is_refused(said: str) -> None:
    """A report of ten lines has lines 1 to 10."""
    with pytest.raises(ValueError, match="line"):
        line_numbers(said, 10)


# -- Redacting ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "becomes"),
    [
        ("plain words", REDACTED),
        ("- a bullet", f"- {REDACTED}"),
        ("  * nested", f"  * {REDACTED}"),
        ("12. counted", f"12. {REDACTED}"),
        ("- [ ] **a task**", f"- [ ] {REDACTED}"),
        ("> quoted", f"> {REDACTED}"),
        ("## A heading", f"## {REDACTED}"),
        ("| a | b \\| c | d |", f"| {REDACTED} |  |  |"),
        ("ends in a return\r", f"{REDACTED}\r"),
        ("", ""),
    ],
)
def test_a_redacted_line_keeps_its_shape(vault: Path, line: str, becomes: str) -> None:
    """The list or table around it still reads as one, and it is done once."""
    page = _report(vault, LINT, "before é", line, "after")

    for _again in range(2):
        redact_report(vault, LINT, "2", apply=True)

    assert page.read_bytes().decode() == f"before é\n{becomes}\nafter\n"


def test_redacting_shows_first_and_writes_only_when_told(vault: Path) -> None:
    """Without ``apply`` nothing changes, not even the log."""
    before = _reports(vault)
    log = PurgeAuditLog(vault)

    shown = redact_report(vault, WEEKLY, "8,11", apply=False)

    assert [change.number for change in shown.changes] == [8, 11]
    assert TITLE.upper() in shown.changes[0].before
    assert shown.changes[0].after == f"- {REDACTED}"
    assert _reports(vault) == before
    assert not log.log_path.exists()

    redact_report(vault, WEEKLY, "8,11", apply=True)

    after = _reports(vault)
    assert after.pop(WEEKLY).count(b"\n") == before.pop(WEEKLY).count(b"\n")
    assert after == before
    intent, outcome = log.read()
    log.verify()
    assert (intent.phase, outcome.phase, outcome.status) == (
        "intent",
        "outcome",
        "complete",
    )
    assert intent.operation_id == outcome.operation_id != ""
    assert outcome.operation == "redact-report"
    assert outcome.criteria == {"report": WEEKLY, "lines": "8,11"}
    assert "quillbright" not in log.log_path.read_text(encoding="utf-8").casefold()


def test_a_later_purge_does_not_report_a_redacted_line(vault: Path) -> None:
    """Not even for a note whose title is the marker's own words."""
    _write_note(vault, "frag-2631cafe", "Redacted by owner")
    engine = PurgeEngine(vault, dry_run=True)
    redact_report(vault, WEEKLY, "8-10", apply=True)

    assert _places(engine.purge_fragment(ERASED))[WEEKLY] == "11"
    assert _places(engine.purge_fragment("frag-2631cafe")) == {}


def test_the_latest_link_is_redacted_through_and_stays_a_link(vault: Path) -> None:
    """The weekly file is what changes, and what the log names."""
    latest = vault / STATE / "latest.md"
    latest.symlink_to("2026-W07.md")

    done = redact_report(vault, f"{STATE}/latest.md", "8", apply=True)

    assert done.path == WEEKLY
    assert latest.is_symlink()
    assert REDACTED in (vault / WEEKLY).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "report",
    [
        "01-Fragments/Notes/2026-02-09-quillbright-draft.md",
        f"{STATE}/../creek_config.yaml",
        f"{STATE}/../../01-Fragments/Notes/{STEM}.md",
        f"{LOG}/mine.md",
        f"{STATE}/out.md",
        f"{STATE}/folder.md",
        f"{STATE}/2020-W01.md",
        "/etc/hosts",
        STATE,
        "",
        "bad\0name",
    ],
)
def test_only_a_report_of_this_vault_can_be_redacted(
    vault: Path, tmp_path: Path, report: str
) -> None:
    """Not by a path that climbs out, and not through a link."""
    (vault / "00-Creek-Meta/creek_config.yaml").write_text("x\n", encoding="utf-8")
    _report(vault, f"{LOG}/mine.md", "x")
    outside = _report(tmp_path, "elsewhere.md", "x")
    (vault / STATE / "out.md").symlink_to(outside)
    (vault / STATE / "folder.md").mkdir()

    with pytest.raises(ValueError, match="not a report"):
        redact_report(vault, report, "1", apply=True)

    assert outside.read_text(encoding="utf-8") == "x\n"
    assert not PurgeAuditLog(vault).log_path.exists()


def test_a_line_of_the_header_is_refused(vault: Path) -> None:
    """``creek.state.read`` reads the privacy level there."""
    before = _reports(vault)

    with pytest.raises(ValueError, match="header"):
        redact_report(vault, WEEKLY, "3,8", apply=True)
    with pytest.raises(ValueError, match="line"):
        redact_report(vault, WEEKLY, "8,13", apply=True)

    assert _reports(vault) == before


def test_a_write_that_fails_is_logged_as_partial(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log never says a line is gone that is still there."""

    def _fail(_page: Path, _data: bytes) -> None:
        raise PermissionError

    monkeypatch.setattr("creek.purge.report_redaction.atomic_rewrite_bytes", _fail)
    with pytest.raises(PermissionError):
        redact_report(vault, WEEKLY, "8", apply=True)
    code, said = _creek(
        *("purge", "redact-report", WEEKLY, "--lines", "8", "--apply"),
        *("--vault", str(vault)),
    )

    assert code == 1
    assert "(PermissionError)" in said

    outcome = PurgeAuditLog(vault).read()[-1]
    assert (outcome.status, outcome.failure_reason) == ("partial", "PermissionError")


# -- The command line --------------------------------------------------------


def _creek(*argv: str) -> tuple[int, str]:
    """Run ``creek`` in a narrow terminal and return its exit code and output."""
    ran = CliRunner().invoke(app, list(argv), env={"COLUMNS": "60"})
    return ran.exit_code, ran.output


def test_the_owner_can_go_from_the_purge_to_a_redacted_line(vault: Path) -> None:
    """The printed command runs as printed, and shows before it changes."""
    at = ("--vault", str(vault))
    before = _reports(vault)

    code, said = _creek("purge", "fragment", ERASED, "--dry-run", *at)
    assert code == 0
    line = next(row for row in said.splitlines() if WEEKLY in row)
    assert "lines 8-11" in line
    command = shlex.split(line[line.index("creek purge redact-report") :])
    assert command[1:] == ["purge", "redact-report", WEEKLY, "--lines", "8-11", *at]

    assert _creek("purge", "fragment", ERASED, "--yes", *at)[1].count(WEEKLY) == 2
    code, said = _creek(*command[1:])
    assert code == 0
    assert TITLE.upper() in said.replace("\n", " ")
    assert REDACTED in said
    assert "--apply" in said
    assert _reports(vault) == before

    code, said = _creek(*command[1:], "--apply")
    assert code == 0
    assert TITLE.upper() not in said
    text = (vault / WEEKLY).read_text(encoding="utf-8")
    assert text.count(REDACTED) == 4
    assert "Harbour lights" in text


def test_a_purge_that_finds_no_mention_says_that_too(vault: Path) -> None:
    """Only once it has read every report."""
    for relpath in (WEEKLY, LINT, QUEUE):
        _report(vault, relpath, "- nothing here")
    argv = ("purge", "fragment", ERASED, "--dry-run", "--vault", str(vault))

    assert "No kept report names" in _creek(*argv)[1].replace("\n", " ")

    (vault / LINT).write_bytes(b"\xff\n")
    said = _creek(*argv)[1].replace("\n", " ")
    assert "No kept report names" not in said
    assert "could not read all of" in said
    assert LINT in said

    said = _creek("purge", "fragment", "frag-none", "--dry-run", "--vault", str(vault))
    assert "kept report" not in said[1]


@pytest.mark.parametrize(
    ("report", "lines"), [(WEEKLY, "99"), (WEEKLY, "2"), ("nope.md", "1")]
)
def test_a_refusal_is_one_line_and_exit_1(vault: Path, report: str, lines: str) -> None:
    """No traceback, and nothing changed."""
    before = _reports(vault)
    argv = ("purge", "redact-report", report, "--lines", lines, "--apply")

    code, said = _creek(*argv, "--vault", str(vault))

    assert code == 1
    assert "Nothing was changed" in said.replace("\n", " ")
    assert _reports(vault) == before


def test_redacting_waits_for_the_vault_lock(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--apply`` holds the lock every purge holds; looking holds none."""
    held: list[bool] = []
    real = redact_report

    def _probed(*args: Any, **kwargs: Any) -> Any:
        held.append((vault / "00-Creek-Meta/locks/content-mutations.lock").exists())
        return real(*args, **kwargs)

    monkeypatch.setattr("creek.purge.report_redaction.redact_report", _probed)
    argv = ("purge", "redact-report", WEEKLY, "--lines", "8", "--vault", str(vault))
    _creek(*argv)
    _creek(*argv, "--apply")

    assert held == [False, True]
