"""The content-free, separately chained access log (#2210).

Every ``mcp.jsonl`` entry is mirrored, in the same locked section, by one row
of ``00-Creek-Meta/audit/access.jsonl`` holding only the published fields. These
tests drive the store directly: no app, no network, no clock assertions beyond
the published shape.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import threading
from typing import TYPE_CHECKING, Any, Final

import pytest

from creek_mcp import access_log
from creek_mcp.access_log import (
    ACCESS_HEAD_RELPATH,
    ACCESS_LOG_RELPATH,
    ACCESS_ROW_FIELDS,
    GENESIS_HASH,
    RETURNS_CONTENT_BY_TOOL,
    AccessLog,
    IntegrityProblem,
    alert_on_tampering,
    bound_request,
    canonical_line,
    mark_log_end,
    read_head,
    read_rows,
    returns_content,
    verify_access_log,
)
from creek_mcp.api.routes import ROUTES
from creek_mcp.audit import (
    AUDIT_OUTCOME_ACCEPTED,
    AUDIT_OUTCOME_COMPLETED,
    AUDIT_OUTCOME_REFUSED,
    MCP_AUDIT_RELPATH,
    MCPAuditLog,
)
from creek_mcp.server import UNREGISTERED_TOOL_AUDIT_NAME, Transport, build_server
from creek_mcp.tier_ceiling import TierCeiling

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_AT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
)
"""The published ``at`` spelling: UTC, whole seconds, a literal ``Z``."""

_SECRET: Final[str] = "my-private-journal-words"
"""A short argument the MCP log keeps verbatim and the access log must not."""

_THREADS: Final[int] = 8
_APPENDS_PER_THREAD: Final[int] = 25

_BEHIND: Final[int] = 2
"""Rows a poll is behind when only its own handshake and one call came since."""

_LONGER_THAN_A_CHUNK: Final[int] = 700
"""Rows that need several reads from the end (about 230 bytes each)."""


def _append(
    vault: Path,
    *,
    tool: str = "creek.reflect",
    consumer: str = "adepthood",
    outcome: str | None = None,
    args: dict[str, Any] | None = None,
) -> None:
    """Append one MCP audit entry, which mirrors one access row."""
    MCPAuditLog(vault).append(
        tool=tool,
        args={"entry_ref": _SECRET} if args is None else args,
        tier_ceiling=TierCeiling.PERSONAL,
        consumer=consumer,
        created_path="01-Fragments/Notes/secret.md",
        affected_fragment_ids=["frag-3f9a1c7e40b2"],
        outcome=outcome,
    )


def _lines(vault: Path) -> list[str]:
    """Return the access log's non-empty lines."""
    raw = (vault / ACCESS_LOG_RELPATH).read_text(encoding="utf-8")
    return [line for line in raw.splitlines() if line]


def _sha(line: str) -> str:
    """Return the hex SHA-256 of *line*."""
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


def _write_log(vault: Path, length: int) -> None:
    """Write *length* chained rows straight to the log, as ``record`` spells them."""
    prev = GENESIS_HASH
    lines: list[str] = []
    for seq in range(1, length + 1):
        lines.append(
            canonical_line(
                {
                    "seq": seq,
                    "at": "2026-12-24T05:00:07Z",
                    "consumer": "adepthood",
                    "tool": "creek.handshake",
                    "outcome": "admitted",
                    "returns_content": False,
                    "on_behalf_of": None,
                    "prev": prev,
                }
            )
        )
        prev = _sha(lines[-1])
    path = vault / ACCESS_LOG_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class _DiskFullError(OSError):
    """The MCP log write failing, as a disk that is full would."""


# --------------------------------------------------------------------------- #
# One row per MCP entry, published fields only
# --------------------------------------------------------------------------- #


def test_each_mcp_entry_writes_exactly_one_access_row(tmp_path: Path) -> None:
    _append(tmp_path)
    _append(tmp_path, tool="creek.wheel")
    mcp_lines = (tmp_path / MCP_AUDIT_RELPATH).read_text().splitlines()
    assert len(mcp_lines) == 2
    assert len(_lines(tmp_path)) == 2


def test_a_row_carries_exactly_the_published_fields(tmp_path: Path) -> None:
    _append(tmp_path)
    (row,) = (json.loads(line) for line in _lines(tmp_path))
    assert set(row) == set(ACCESS_ROW_FIELDS)
    assert set(ACCESS_ROW_FIELDS) == {
        "seq",
        "at",
        "consumer",
        "tool",
        "outcome",
        "returns_content",
        "on_behalf_of",
        "prev",
    }
    assert row["seq"] == 1
    assert row["consumer"] == "adepthood"
    assert row["tool"] == "creek.reflect"
    assert row["outcome"] == "admitted"
    assert row["returns_content"] is True
    assert row["on_behalf_of"] is None
    assert row["prev"] == GENESIS_HASH
    assert _AT_PATTERN.match(row["at"])


def test_no_argument_path_fragment_id_or_hash_reaches_the_access_log(
    tmp_path: Path,
) -> None:
    _append(tmp_path)
    raw = (tmp_path / ACCESS_LOG_RELPATH).read_text(encoding="utf-8")
    mcp_entry = json.loads((tmp_path / MCP_AUDIT_RELPATH).read_text())
    assert _SECRET in json.dumps(mcp_entry)
    for leaked in (
        _SECRET,
        "secret.md",
        "frag-3f9a1c7e40b2",
        mcp_entry["entry_hash"],
        "personal",
        "args_summary",
    ):
        assert leaked not in raw


def test_lines_are_canonical_json_so_a_device_can_rehash_them(
    tmp_path: Path,
) -> None:
    _append(tmp_path)
    _append(tmp_path)
    first, second = _lines(tmp_path)
    assert canonical_line(json.loads(first)) == first
    assert json.loads(second)["prev"] == _sha(first)


def test_seq_is_contiguous_and_the_chain_links_every_row(tmp_path: Path) -> None:
    for _ in range(5):
        _append(tmp_path)
    lines = _lines(tmp_path)
    rows = [json.loads(line) for line in lines]
    assert [row["seq"] for row in rows] == [1, 2, 3, 4, 5]
    assert rows[0]["prev"] == GENESIS_HASH
    for previous, row in zip(lines, rows[1:], strict=False):
        assert row["prev"] == _sha(previous)


def test_the_head_anchor_names_the_last_row(tmp_path: Path) -> None:
    _append(tmp_path)
    _append(tmp_path)
    head = read_head(tmp_path)
    assert head is not None
    assert head.seq == 2
    assert head.hash == _sha(_lines(tmp_path)[-1])
    stored = json.loads((tmp_path / ACCESS_HEAD_RELPATH).read_text())
    assert stored == {"seq": 2, "hash": head.hash}


def test_an_empty_vault_has_the_genesis_head(tmp_path: Path) -> None:
    head = read_head(tmp_path)
    assert head is not None
    assert (head.seq, head.hash) == (0, GENESIS_HASH)


@pytest.mark.parametrize(
    ("outcome", "wire"),
    [
        (None, "admitted"),
        (AUDIT_OUTCOME_REFUSED, "refused"),
        (AUDIT_OUTCOME_ACCEPTED, "accepted"),
        (AUDIT_OUTCOME_COMPLETED, "completed"),
    ],
)
def test_outcome_is_projected_onto_the_closed_set(
    tmp_path: Path, outcome: str | None, wire: str
) -> None:
    _append(tmp_path, outcome=outcome)
    (row,) = (json.loads(line) for line in _lines(tmp_path))
    assert row["outcome"] == wire


@pytest.mark.parametrize(
    "outcome", [AUDIT_OUTCOME_REFUSED, AUDIT_OUTCOME_ACCEPTED, AUDIT_OUTCOME_COMPLETED]
)
def test_only_an_admitted_call_can_return_content(tmp_path: Path, outcome: str) -> None:
    _append(tmp_path, tool="creek.reflect", outcome=outcome)
    (row,) = (json.loads(line) for line in _lines(tmp_path))
    assert row["returns_content"] is False


def test_a_failed_mcp_append_writes_no_access_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = MCPAuditLog(tmp_path)

    def _boom(_payload: dict[str, Any]) -> None:
        raise _DiskFullError

    monkeypatch.setattr(log._audit, "append", _boom)
    with pytest.raises(_DiskFullError):
        log.append(
            tool="creek.wheel",
            args={},
            tier_ceiling=TierCeiling.OPEN,
            consumer="adepthood",
        )
    assert _lines(tmp_path) == []
    assert not (tmp_path / ACCESS_HEAD_RELPATH).exists()


# --------------------------------------------------------------------------- #
# Ordering: a row cannot be appended out of order
# --------------------------------------------------------------------------- #


def test_concurrent_appends_keep_seq_contiguous_and_the_chain_whole(
    tmp_path: Path,
) -> None:
    def _worker() -> None:
        for _ in range(_APPENDS_PER_THREAD):
            _append(tmp_path)

    threads = [threading.Thread(target=_worker) for _ in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    total = _THREADS * _APPENDS_PER_THREAD
    rows = [json.loads(line) for line in _lines(tmp_path)]
    assert [row["seq"] for row in rows] == list(range(1, total + 1))
    assert verify_access_log(tmp_path).problems == {}
    mcp_lines = (tmp_path / MCP_AUDIT_RELPATH).read_text().splitlines()
    assert len(mcp_lines) == total


def test_the_store_offers_no_way_to_choose_a_seq_or_prev() -> None:
    parameters = set(inspect.signature(AccessLog.record).parameters)
    assert parameters.isdisjoint({"seq", "prev"})


def test_a_row_chains_from_the_anchor_not_from_a_truncated_file(
    tmp_path: Path,
) -> None:
    for _ in range(3):
        _append(tmp_path)
    lines = _lines(tmp_path)
    (tmp_path / ACCESS_LOG_RELPATH).write_text(lines[0] + "\n", encoding="utf-8")
    _append(tmp_path)
    rows = [json.loads(line) for line in _lines(tmp_path)]
    assert [row["seq"] for row in rows] == [1, 4]
    assert verify_access_log(tmp_path).problems == {
        IntegrityProblem.OUT_OF_ORDER: 1,
        IntegrityProblem.BROKEN_LINK: 1,
    }


def test_an_append_interrupted_before_its_anchor_is_resumed_not_forked(
    tmp_path: Path,
) -> None:
    _append(tmp_path)
    _append(tmp_path)
    anchor = tmp_path / ACCESS_HEAD_RELPATH
    first = _lines(tmp_path)[0]
    anchor.write_text(json.dumps({"seq": 1, "hash": _sha(first)}), encoding="utf-8")
    _append(tmp_path)
    rows = [json.loads(line) for line in _lines(tmp_path)]
    assert [row["seq"] for row in rows] == [1, 2, 3]
    assert verify_access_log(tmp_path).problems == {}


def test_a_lost_anchor_resumes_from_the_file_and_is_reported(
    tmp_path: Path,
) -> None:
    _append(tmp_path)
    (tmp_path / ACCESS_HEAD_RELPATH).unlink()
    assert verify_access_log(tmp_path).problems == {IntegrityProblem.HEAD_MISSING: 1}
    _append(tmp_path)
    rows = [json.loads(line) for line in _lines(tmp_path)]
    assert [row["seq"] for row in rows] == [1, 2]


def test_an_unreadable_anchor_is_treated_as_missing(tmp_path: Path) -> None:
    _append(tmp_path)
    (tmp_path / ACCESS_HEAD_RELPATH).write_text("not json", encoding="utf-8")
    assert read_head(tmp_path) is None
    _append(tmp_path)
    assert [json.loads(line)["seq"] for line in _lines(tmp_path)] == [1, 2]


# --------------------------------------------------------------------------- #
# Verifier
# --------------------------------------------------------------------------- #


def test_an_untouched_log_verifies_clean(tmp_path: Path) -> None:
    for _ in range(3):
        _append(tmp_path)
    assert verify_access_log(tmp_path).problems == {}


def test_a_vault_with_no_access_log_verifies_clean(tmp_path: Path) -> None:
    assert verify_access_log(tmp_path).problems == {}


def test_truncating_the_tail_is_detected_against_the_anchor(
    tmp_path: Path,
) -> None:
    for _ in range(3):
        _append(tmp_path)
    lines = _lines(tmp_path)
    (tmp_path / ACCESS_LOG_RELPATH).write_text(
        "\n".join(lines[:2]) + "\n", encoding="utf-8"
    )
    assert verify_access_log(tmp_path).problems == {IntegrityProblem.HEAD_MISMATCH: 1}


def test_emptying_the_log_is_detected_against_the_anchor(tmp_path: Path) -> None:
    _append(tmp_path)
    (tmp_path / ACCESS_LOG_RELPATH).write_text("", encoding="utf-8")
    assert verify_access_log(tmp_path).problems == {IntegrityProblem.HEAD_MISMATCH: 1}


def test_removing_the_first_row_is_detected(tmp_path: Path) -> None:
    for _ in range(3):
        _append(tmp_path)
    lines = _lines(tmp_path)
    (tmp_path / ACCESS_LOG_RELPATH).write_text(
        "\n".join(lines[1:]) + "\n", encoding="utf-8"
    )
    assert verify_access_log(tmp_path).problems == {
        IntegrityProblem.OUT_OF_ORDER: 1,
        IntegrityProblem.BROKEN_LINK: 1,
    }


def test_editing_a_middle_row_breaks_the_next_link(tmp_path: Path) -> None:
    for _ in range(3):
        _append(tmp_path)
    lines = _lines(tmp_path)
    edited = json.loads(lines[1]) | {"consumer": "someone-else"}
    lines[1] = canonical_line(edited)
    (tmp_path / ACCESS_LOG_RELPATH).write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    assert verify_access_log(tmp_path).problems == {IntegrityProblem.BROKEN_LINK: 1}


def test_editing_the_last_row_is_detected_against_the_anchor(
    tmp_path: Path,
) -> None:
    _append(tmp_path)
    _append(tmp_path)
    lines = _lines(tmp_path)
    lines[-1] = canonical_line(json.loads(lines[-1]) | {"returns_content": False})
    (tmp_path / ACCESS_LOG_RELPATH).write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    assert verify_access_log(tmp_path).problems == {IntegrityProblem.HEAD_MISMATCH: 1}


@pytest.mark.parametrize(
    "bad_line",
    [
        "not json",
        "[1, 2]",
        '{"seq": 1}',
    ],
)
def test_a_malformed_row_is_counted(tmp_path: Path, bad_line: str) -> None:
    _append(tmp_path)
    lines = _lines(tmp_path)
    (tmp_path / ACCESS_LOG_RELPATH).write_text(
        "\n".join([*lines, bad_line]) + "\n", encoding="utf-8"
    )
    problems = verify_access_log(tmp_path).problems
    assert problems[IntegrityProblem.MALFORMED] == 1


def test_a_row_with_an_extra_field_is_malformed(tmp_path: Path) -> None:
    _append(tmp_path)
    lines = _lines(tmp_path)
    lines[0] = canonical_line(json.loads(lines[0]) | {"path": "secret.md"})
    (tmp_path / ACCESS_LOG_RELPATH).write_text(lines[0] + "\n", encoding="utf-8")
    assert IntegrityProblem.MALFORMED in verify_access_log(tmp_path).problems


def test_the_alert_names_types_and_counts_and_nothing_else(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for _ in range(3):
        _append(tmp_path)
    lines = _lines(tmp_path)
    (tmp_path / ACCESS_LOG_RELPATH).write_text(
        "\n".join(lines[1:]) + "\n", encoding="utf-8"
    )
    with caplog.at_level(logging.WARNING, logger="creek_mcp.access_log"):
        alert_on_tampering(tmp_path)
    messages = sorted(record.getMessage() for record in caplog.records)
    assert messages == [
        "access log integrity alert type=broken_link count=1",
        "access log integrity alert type=out_of_order count=1",
    ]
    for record in caplog.records:
        assert str(tmp_path) not in record.getMessage()
        assert "adepthood" not in record.getMessage()


def test_a_clean_log_raises_no_alert(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _append(tmp_path)
    with caplog.at_level(logging.WARNING, logger="creek_mcp.access_log"):
        alert_on_tampering(tmp_path)
    assert caplog.records == []


def test_an_unreadable_log_is_its_own_alert(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / ACCESS_LOG_RELPATH).mkdir(parents=True)
    with caplog.at_level(logging.WARNING, logger="creek_mcp.access_log"):
        alert_on_tampering(tmp_path)
    assert [record.getMessage() for record in caplog.records] == [
        "access log integrity alert type=unreadable count=1"
    ]


def _drop_the_first_row(vault: Path) -> None:
    """Rewrite the log without its first row."""
    kept = _lines(vault)[1:]
    (vault / ACCESS_LOG_RELPATH).write_text("\n".join(kept) + "\n", encoding="utf-8")


def _drop_the_last_row(vault: Path) -> None:
    """Truncate the log by one row, leaving the anchor."""
    kept = _lines(vault)[:-1]
    (vault / ACCESS_LOG_RELPATH).write_text("\n".join(kept) + "\n", encoding="utf-8")


def _edit_the_last_row(vault: Path) -> None:
    """Change one field of the last row, leaving the anchor."""
    lines = _lines(vault)
    lines[-1] = canonical_line(json.loads(lines[-1]) | {"consumer": "someone-else"})
    (vault / ACCESS_LOG_RELPATH).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _delete_the_log(vault: Path) -> None:
    """Remove the log, leaving the anchor."""
    (vault / ACCESS_LOG_RELPATH).unlink()


def _delete_the_anchor(vault: Path) -> None:
    """Remove the anchor, leaving the log."""
    (vault / ACCESS_HEAD_RELPATH).unlink()


@pytest.mark.parametrize(
    ("tamper", "expected"),
    [
        (
            _drop_the_first_row,
            {IntegrityProblem.OUT_OF_ORDER: 1, IntegrityProblem.BROKEN_LINK: 1},
        ),
        (_drop_the_last_row, {IntegrityProblem.HEAD_MISMATCH: 1}),
        (_edit_the_last_row, {IntegrityProblem.HEAD_MISMATCH: 1}),
        (_delete_the_log, {IntegrityProblem.HEAD_MISMATCH: 1}),
        (_delete_the_anchor, {IntegrityProblem.HEAD_MISSING: 1}),
    ],
)
def test_rows_written_after_the_mark_do_not_change_what_is_found(
    tmp_path: Path,
    tamper: Callable[[Path], None],
    expected: dict[IntegrityProblem, int],
) -> None:
    """A check made after the first answers finds what one before them would.

    The next append writes a new anchor, so without the mark a missing anchor
    would be repaired, unreported, by the first request of the process.
    """
    for _ in range(3):
        _append(tmp_path)
    tamper(tmp_path)
    assert verify_access_log(tmp_path).problems == expected

    mark = mark_log_end(tmp_path)
    for _ in range(2):
        _append(tmp_path)

    assert verify_access_log(tmp_path, mark).problems == expected


@pytest.mark.parametrize("rows", [0, 3])
def test_a_row_half_written_during_the_check_is_not_a_problem(
    tmp_path: Path, rows: int
) -> None:
    """A row whose anchor is not written yet lies after the mark, so is not read."""
    for _ in range(rows):
        _append(tmp_path)
    mark = mark_log_end(tmp_path)
    (tmp_path / ACCESS_LOG_RELPATH).parent.mkdir(parents=True, exist_ok=True)
    with (tmp_path / ACCESS_LOG_RELPATH).open("a", encoding="utf-8") as handle:
        handle.write('{"seq": ')

    assert verify_access_log(tmp_path, mark).problems == {}


def test_a_log_cut_after_the_mark_is_still_found(tmp_path: Path) -> None:
    for _ in range(3):
        _append(tmp_path)
    mark = mark_log_end(tmp_path)
    _drop_the_last_row(tmp_path)

    assert verify_access_log(tmp_path, mark).problems == {
        IntegrityProblem.HEAD_MISMATCH: 1
    }


@pytest.mark.parametrize("rows_since", [0, 1])
def test_a_vault_purge_after_the_mark_is_not_tampering(
    tmp_path: Path, rows_since: int
) -> None:
    """A purge removes the log and its anchor, and its own row starts a new one."""
    for _ in range(3):
        _append(tmp_path)
    mark = mark_log_end(tmp_path)
    _delete_the_log(tmp_path)
    _delete_the_anchor(tmp_path)
    for _ in range(rows_since):
        _append(tmp_path)

    assert verify_access_log(tmp_path, mark).problems == {}


def test_a_marked_log_that_cannot_be_read_is_its_own_problem(tmp_path: Path) -> None:
    path = tmp_path / ACCESS_LOG_RELPATH
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\n")

    assert verify_access_log(tmp_path, mark_log_end(tmp_path)).problems == {
        IntegrityProblem.UNREADABLE: 1
    }


# --------------------------------------------------------------------------- #
# Reading rows
# --------------------------------------------------------------------------- #


def test_read_rows_returns_rows_after_a_seq_in_order(tmp_path: Path) -> None:
    for _ in range(5):
        _append(tmp_path)
    page = read_rows(tmp_path, after=2, limit=2)
    assert page is not None
    assert [row["seq"] for row in page.rows] == [3, 4]
    assert page.head.seq == 5
    assert page.head.hash == _sha(_lines(tmp_path)[-1])


def test_read_rows_of_an_absent_log_is_empty_at_genesis(tmp_path: Path) -> None:
    page = read_rows(tmp_path, after=0, limit=10)
    assert page is not None
    assert page.rows == []
    assert (page.head.seq, page.head.hash) == (0, GENESIS_HASH)


def test_read_rows_of_an_unreadable_log_is_none(tmp_path: Path) -> None:
    (tmp_path / ACCESS_LOG_RELPATH).mkdir(parents=True)
    assert read_rows(tmp_path, after=0, limit=10) is None


def test_read_rows_skips_a_line_that_is_not_an_object(tmp_path: Path) -> None:
    _append(tmp_path)
    lines = _lines(tmp_path)
    (tmp_path / ACCESS_LOG_RELPATH).write_text(
        "\n".join(["[]", *lines, "garbage"]) + "\n", encoding="utf-8"
    )
    page = read_rows(tmp_path, after=0, limit=10)
    assert page is not None
    assert [row["seq"] for row in page.rows] == [1]
    assert page.head.hash == _sha("garbage")


def _count_decoded(vault: Path, monkeypatch: pytest.MonkeyPatch, *, after: int) -> int:
    """Return how many lines one read decodes."""
    decoded: list[str] = []
    real = access_log._decoded

    def spy(line: str) -> dict[str, Any] | None:
        decoded.append(line)
        return real(line)

    with monkeypatch.context() as patched:
        patched.setattr(access_log, "_decoded", spy)
        read_rows(vault, after=after, limit=100)
    return len(decoded)


def test_a_caught_up_read_costs_the_same_however_long_the_log_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll that is two rows behind reads those rows, not the whole history.

    Counted, never timed. The poll used to decode and hash every row ever
    written, and a poll's own handshake adds a row, so polling a vault kept
    making the next poll dearer until it used the machine's whole CPU allowance.
    """
    costs = []
    for name, length in (("short", 10), ("long", 1_000)):
        _write_log(tmp_path / name, length)
        costs.append(
            _count_decoded(tmp_path / name, monkeypatch, after=length - _BEHIND)
        )

    # The rows not yet seen, plus the one the reader already holds.
    assert costs == [_BEHIND + 1, _BEHIND + 1]


@pytest.mark.parametrize("limit", [1, 3, 500])
def test_every_cursor_gets_the_rows_that_follow_it(tmp_path: Path, limit: int) -> None:
    """Reading from the end returns what reading from the start would."""
    _write_log(tmp_path, _LONGER_THAN_A_CHUNK)
    lines = _lines(tmp_path)
    rows = [json.loads(line) for line in lines]
    last = len(rows)

    for after in (0, 1, last // 2, last - limit, last - 1, last, last + 1):
        page = read_rows(tmp_path, after=after, limit=limit)
        assert page is not None
        assert page.rows == [row for row in rows if row["seq"] > after][:limit]
        assert page.head == (last, _sha(lines[-1]))


def _drop_a_row(lines: list[str]) -> list[str]:
    """Remove one row the reader has not seen."""
    return [*lines[:6], *lines[7:]]


def _edit_a_row(lines: list[str]) -> list[str]:
    """Rewrite one row the reader has not seen, leaving its neighbours."""
    edited = json.loads(lines[6]) | {"consumer": "someone-else"}
    return [*lines[:6], canonical_line(edited), *lines[7:]]


def _garble_a_row(lines: list[str]) -> list[str]:
    """Make one row the reader has not seen illegible."""
    return [*lines[:6], "garbage", *lines[7:]]


def _garble_the_end(lines: list[str]) -> list[str]:
    """Leave a line that is not a row at the end."""
    return [*lines, "garbage"]


def _tear_the_end(lines: list[str]) -> list[str]:
    """Leave the last row half written."""
    return [*lines[:-1], lines[-1][:40]]


def _cut_the_end(lines: list[str]) -> list[str]:
    """Truncate the log below what the reader has already seen."""
    return lines[:2]


@pytest.mark.parametrize(
    "damage",
    [
        _drop_a_row,
        _edit_a_row,
        _garble_a_row,
        _garble_the_end,
        _tear_the_end,
        _cut_the_end,
    ],
)
def test_damage_after_the_cursor_is_still_served_as_it_stands(
    tmp_path: Path, damage: Callable[[list[str]], list[str]]
) -> None:
    """A break the reader has not passed reaches it, so its own check finds it.

    Every legible row after the cursor is returned in file order, and the head
    is the file's own last line, exactly as one pass from the start reads them.
    """
    _write_log(tmp_path, 10)
    lines = damage(_lines(tmp_path))
    (tmp_path / ACCESS_LOG_RELPATH).write_text("\n".join(lines), encoding="utf-8")
    legible = [
        json.loads(line)
        for line in lines
        if line.startswith("{") and line.endswith("}")
    ]

    page = read_rows(tmp_path, after=4, limit=100)

    assert page is not None
    assert page.rows == [row for row in legible if row["seq"] > 4]
    assert page.head == (legible[-1]["seq"], _sha(lines[-1]))


def test_a_log_that_is_not_text_is_none_for_a_reader_who_has_not_passed_it(
    tmp_path: Path,
) -> None:
    """Bytes that are not UTF-8 after the cursor are unreadable, not skipped."""
    _write_log(tmp_path, 5)
    with (tmp_path / ACCESS_LOG_RELPATH).open("ab") as handle:
        handle.write(b"\xff\xfe\n")

    assert read_rows(tmp_path, after=5, limit=10) is None


# --------------------------------------------------------------------------- #
# Request binding: on_behalf_of and route classification
# --------------------------------------------------------------------------- #


def test_a_bound_session_id_is_recorded_verbatim(tmp_path: Path) -> None:
    with bound_request(operation_id="getWheel", on_behalf_of="s_7f3a"):
        _append(tmp_path, tool="creek.wheel")
    _append(tmp_path, tool="creek.wheel")
    first, second = (json.loads(line) for line in _lines(tmp_path))
    assert first["on_behalf_of"] == "s_7f3a"
    assert second["on_behalf_of"] is None


def test_a_bound_request_reaches_a_worker_thread(tmp_path: Path) -> None:
    async def _run() -> None:
        with bound_request(operation_id="getWheel", on_behalf_of="s_thread"):
            await asyncio.to_thread(_append, tmp_path, tool="creek.wheel")

    asyncio.run(_run())
    (row,) = (json.loads(line) for line in _lines(tmp_path))
    assert row["on_behalf_of"] == "s_thread"


def test_a_v1_request_is_classified_by_its_route(tmp_path: Path) -> None:
    with bound_request(operation_id="upsertJournalEntry", on_behalf_of=None):
        _append(tmp_path, tool="creek.reflect")
    (row,) = (json.loads(line) for line in _lines(tmp_path))
    assert row["returns_content"] is False


# --------------------------------------------------------------------------- #
# The classification is a closed table
# --------------------------------------------------------------------------- #


def _registered(transport: Transport, vault: Path) -> set[str]:
    """Return the tool names a server over *vault* registers."""
    server = build_server(
        transport=transport,
        vault_path=vault,
        draft_llm_factory=lambda _tier: lambda _prompt: "ignored",
    )
    return {tool.name for tool in asyncio.run(server.list_tools())}


@pytest.mark.parametrize("transport", [Transport.STDIO, Transport.NETWORK])
def test_every_registered_tool_is_classified(
    tmp_path: Path, transport: Transport
) -> None:
    unclassified = _registered(transport, tmp_path) - set(RETURNS_CONTENT_BY_TOOL)
    assert unclassified == set()


def test_the_unregistered_stamp_is_classified_as_returning_nothing() -> None:
    assert RETURNS_CONTENT_BY_TOOL[UNREGISTERED_TOOL_AUDIT_NAME] is False


def test_every_route_is_classified() -> None:
    for spec in ROUTES:
        assert isinstance(spec.returns_content, bool), spec.operation_id


@pytest.mark.parametrize(
    ("operation_id", "expected"),
    [
        ("createReflection", True),
        ("writeLetter", True),
        ("getVoiceDraft", True),
        ("exportVault", True),
        ("getWheel", True),
        ("recommendReading", True),
        ("listPraxis", True),
        ("getPraxis", True),
        ("getPipelineStatus", False),
        ("getPipelineJob", False),
        ("upsertJournalEntry", False),
        ("getAgentActivity", False),
        ("getAccessLog", False),
        ("getCapabilities", False),
    ],
)
def test_route_classification(operation_id: str, *, expected: bool) -> None:
    (spec,) = (spec for spec in ROUTES if spec.operation_id == operation_id)
    assert spec.returns_content is expected


@pytest.mark.parametrize(
    ("tool", "expected"),
    [
        ("creek.reflect", True),
        ("creek.wheel", True),
        ("creek.drafts.read", True),
        ("creek.draft", True),
        ("creek.jobs.read", True),
        ("creek.classify", False),
        ("creek.journal", False),
        ("creek.handshake", False),
        ("creek.purge.vault", False),
    ],
)
def test_tool_classification(tool: str, *, expected: bool) -> None:
    assert returns_content(tool=tool, outcome=None, operation_id=None) is expected


def test_an_unclassified_tool_is_assumed_to_return_content() -> None:
    assert returns_content(tool="creek.future", outcome=None, operation_id=None)


def test_an_unknown_operation_falls_back_to_the_tool() -> None:
    assert not returns_content(
        tool="creek.classify", outcome=None, operation_id="noSuchOperation"
    )
