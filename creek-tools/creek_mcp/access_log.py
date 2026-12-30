"""The content-free, separately chained access log (#2210, epic adepthood#3885).

``00-Creek-Meta/audit/mcp.jsonl`` (:mod:`creek_mcp.audit`) records every MCP
tool call and every ``/v1`` call that reaches a tool, but it cannot leave the
vault: its ``entry_hash`` and ``prev_hash`` are digests over whole entries, and
an entry keeps short argument strings verbatim, so a published hash would be a
guessable digest of what the owner typed. This module keeps a second log beside
it, ``00-Creek-Meta/audit/access.jsonl``, whose rows hold only what may be
published, and whose chain covers exactly those rows:

* ``seq`` — monotonic from 1, assigned here and never by a caller;
* ``at`` — the audited instant, UTC, whole seconds, ``Z``;
* ``consumer`` — the audit stamp (``adepthood``, an agent's client id);
* ``tool`` — the audited tool name;
* ``outcome`` — ``admitted``, ``refused``, ``accepted`` or ``completed``;
* ``returns_content`` — whether the answer may carry the owner's writing or
  prose derived from it, from two closed tables (below);
* ``on_behalf_of`` — the opaque session id the ``/v1`` caller asserted, or
  ``null``; recorded, never interpreted;
* ``prev`` — SHA-256 of the previous row's line, all zeroes for the first.

Every line is the row's **canonical** JSON (:func:`canonical_line`: sorted
keys, no whitespace, ASCII escapes), so anyone holding the rows can rebuild each
line and re-check the chain without ever seeing a byte the rows do not carry.
The hashes therefore reveal nothing beyond the rows themselves.

**One row per MCP entry, in the same locked section.**
:meth:`creek_mcp.audit.MCPAuditLog.append` is the only writer of ``mcp.jsonl``
and it calls :meth:`AccessLog.record`, which takes this log's lock, runs the
MCP append inside it, and only then appends the row. A failed MCP append writes
no row; two concurrent calls cannot interleave their pairs.

**Where ``seq`` and ``prev`` come from.** A small anchor,
``access.head.json``, holds the ``{seq, hash}`` of the last row written, and
the next row chains from it rather than from whatever the file now ends with.
So a truncated file is not silently re-anchored by the next append: the gap
stays in the file and :func:`verify_access_log` reports it. The one exception
is an append interrupted between its line and its anchor, recognised exactly
(the file's last row is the anchor's successor) and resumed.

**What this does not do.** Whoever can rewrite the file and the anchor together
can recompute every hash, as :mod:`creek.audit.log` says of its own chain. The
defence against that is off the vault: Adepthood copies the rows into its own
append-only table and the owner's device remembers the last head it saw.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Final, NamedTuple

from creek.audit.log import GENESIS_PREV_HASH, fcntl
from creek_mcp.api.routes import ROUTES
from creek_mcp.operator_grants import OperatorGrantReason

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from datetime import datetime

logger = logging.getLogger(__name__)

ACCESS_LOG_RELPATH: Final[Path] = Path("00-Creek-Meta/audit/access.jsonl")
"""The access log, beside ``mcp.jsonl``."""

ACCESS_HEAD_RELPATH: Final[Path] = Path("00-Creek-Meta/audit/access.head.json")
"""The anchor: ``{seq, hash}`` of the last row this vault wrote."""

GENESIS_HASH: Final[str] = GENESIS_PREV_HASH
"""``prev`` of the first row, and the head hash of an empty log."""

ACCESS_ROW_FIELDS: Final[tuple[str, ...]] = (
    "seq",
    "at",
    "consumer",
    "tool",
    "outcome",
    "returns_content",
    "on_behalf_of",
    "prev",
)
"""Every field every row carries."""

OPERATOR_REASON_FIELD: Final[str] = "operator_reason"
"""The one extra field a row written under an operator grant carries (#2213)."""

_OPERATOR_REASONS: Final[frozenset[str]] = frozenset(
    reason.value for reason in OperatorGrantReason
)
"""The values ``operator_reason`` may take."""

OUTCOME_ADMITTED: Final[str] = "admitted"
"""A call that reached its tool."""

_OUTCOMES: Final[dict[str | None, str]] = {
    None: OUTCOME_ADMITTED,
    "refused": "refused",
    "accepted": "accepted",
    "completed": "completed",
}
"""The MCP entry's ``outcome`` to the row's; anything else reads as admitted."""

_AT_FORMAT: Final[str] = "%Y-%m-%dT%H:%M:%SZ"
"""How ``at`` is spelled: UTC, whole seconds, a literal ``Z``."""

_HASH_HEX_CHARS: Final[int] = 64
"""Length of a hex SHA-256."""

_TAIL_CHUNK_BYTES: Final[int] = 64 * 1024
"""How much of the file is read at a time when reading it from its end."""

_LINES_FOR_A_WHOLE_LAST_LINE: Final[int] = 2
"""Newlines a tail chunk needs before its last line is known to be whole."""

RETURNS_CONTENT_BY_TOOL: Final[Mapping[str, bool]] = {
    # Answers that may carry the owner's writing or prose derived from it.
    "creek.reflect": True,
    "creek.wheel": True,
    "creek.drafts.read": True,
    "creek.praxis.read": True,
    "creek.jobs.read": True,
    "creek.draft": True,
    "creek.author": True,
    "creek.revoice": True,
    "creek.mission": True,
    "creek.mine": True,
    "creek.report": True,
    "creek.state.read": True,
    "creek.state.render": True,
    "creek.lint": True,
    "creek.redact.scan": True,
    "creek.compile": True,
    # Writes, counts, labels and handshakes: nothing of the owner's prose.
    "creek.handshake": False,
    "creek.journal": False,
    "creek.upload": False,
    "creek.save": False,
    "creek.ingest": False,
    "creek.classify": False,
    "creek.classify.entry": False,
    "creek.link": False,
    "creek.skills.refresh": False,
    "creek.purge.fragment": False,
    "creek.purge.source": False,
    "creek.purge.classifications": False,
    "creek.purge.daterange": False,
    "creek.purge.vault": False,
    "<unregistered>": False,
}
"""Whether an MCP tool's answer may carry content, for every registered tool.

Closed: a test walks ``list_tools()`` on both transports and fails on a tool
missing here. ``/v1`` requests are classified by their route instead
(:attr:`creek_mcp.api.routes.RouteSpec.returns_content`, required on every
route). A name in neither — never expected — is assumed to return content, so
an unclassified read is over-reported to the owner rather than hidden.
"""

_RETURNS_CONTENT_BY_OPERATION: Final[dict[str, bool]] = {
    spec.operation_id: spec.returns_content for spec in ROUTES
}
"""Each ``/v1`` operation's classification, read off the route table."""


class AccessHead(NamedTuple):
    """The chain head: the last row's ``seq`` and the SHA-256 of its line.

    Attributes:
        seq: The last row's ``seq``; 0 for an empty log.
        hash: SHA-256 of the last row's line; :data:`GENESIS_HASH` when empty.
    """

    seq: int
    hash: str


_GENESIS_HEAD: Final[AccessHead] = AccessHead(seq=0, hash=GENESIS_HASH)


class AccessPage(NamedTuple):
    """One page of rows, and the head of the whole log.

    Attributes:
        rows: Decoded rows after the requested ``seq``, in file order.
        head: The head of the log as read, whatever the page holds.
    """

    rows: list[dict[str, Any]]
    head: AccessHead


@dataclass(frozen=True, slots=True)
class _BoundRequest:
    """What the ``/v1`` request in flight contributes to its rows."""

    operation_id: str
    on_behalf_of: str | None


@dataclass(frozen=True, slots=True)
class OperatorGrant:
    """The operator grant a call arrived under (#2213).

    Attributes:
        consumer: The grant's ``client_id``, ``operator-grant:<id>``.
        reason: Why the grant was opened, from the closed set.
    """

    consumer: str
    reason: str


_OPERATOR_GRANT: ContextVar[OperatorGrant | None] = ContextVar(
    "creek_access_operator_grant", default=None
)
"""The operator grant in flight, if any; stamps its reason on its rows."""


@contextmanager
def bound_operator_grant(grant: OperatorGrant | None) -> Iterator[None]:
    """Attribute the rows written inside the block to *grant*, if any.

    Args:
        grant: The verified grant the call arrived under, or ``None``.

    Yields:
        Nothing; the binding holds for the block.
    """
    token = _OPERATOR_GRANT.set(grant)
    try:
        yield
    finally:
        _OPERATOR_GRANT.reset(token)


_REQUEST: ContextVar[_BoundRequest | None] = ContextVar(
    "creek_access_request", default=None
)
"""The ``/v1`` request in flight, if any; copied into worker threads and tasks."""


@contextmanager
def bound_request(*, operation_id: str, on_behalf_of: str | None) -> Iterator[None]:
    """Attribute the rows written inside the block to one ``/v1`` request.

    Args:
        operation_id: The route's ``operation_id``, which classifies the rows.
        on_behalf_of: The validated session id the caller asserted, or ``None``.

    Yields:
        Nothing; the binding holds for the block.
    """
    token = _REQUEST.set(_BoundRequest(operation_id, on_behalf_of))
    try:
        yield
    finally:
        _REQUEST.reset(token)


def returns_content(
    *, tool: str, outcome: str | None, operation_id: str | None
) -> bool:
    """Return whether a row's answer may carry the owner's content.

    Args:
        tool: The audited tool name.
        outcome: The MCP entry's ``outcome``; only an admitted call (``None``)
            can have returned anything.
        operation_id: The ``/v1`` operation in flight, or ``None`` over MCP.

    Returns:
        The route's classification for a ``/v1`` request, else the tool's, else
        ``True``.
    """
    if outcome is not None:
        return False
    if operation_id is not None and operation_id in _RETURNS_CONTENT_BY_OPERATION:
        return _RETURNS_CONTENT_BY_OPERATION[operation_id]
    return RETURNS_CONTENT_BY_TOOL.get(tool, True)


def canonical_line(row: Mapping[str, Any]) -> str:
    """Return the one spelling of *row* that is written and hashed.

    Args:
        row: A row's fields.

    Returns:
        Sorted keys, no whitespace, ASCII escapes.
    """
    return json.dumps(
        dict(row), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )


def _sha(line: str) -> str:
    """Return the hex SHA-256 of *line*."""
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


def format_at(stamp: datetime) -> str:
    """Return *stamp*, an aware UTC instant, in the published ``at`` spelling."""
    return stamp.strftime(_AT_FORMAT)


# --------------------------------------------------------------------------- #
# Reading the anchor and the tail
# --------------------------------------------------------------------------- #


class _Tail(NamedTuple):
    """The file's last line: its hash, and its ``seq`` and ``prev`` if legible."""

    hash: str
    seq: int | None
    prev: str | None


def _decoded(line: str) -> dict[str, Any] | None:
    """Return the JSON object on *line*, or ``None``."""
    try:
        decoded = json.loads(line)
    except json.JSONDecodeError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _int_field(row: Mapping[str, Any], name: str) -> int | None:
    """Return ``row[name]`` when it is an integer (never a boolean), else ``None``."""
    value = row.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str_field(row: Mapping[str, Any], name: str) -> str | None:
    """Return ``row[name]`` when it is a string, else ``None``."""
    value = row.get(name)
    return value if isinstance(value, str) else None


def _anchor(vault: Path) -> AccessHead | None:
    """Return the stored anchor, or ``None`` when absent or illegible."""
    try:
        decoded = _decoded((vault / ACCESS_HEAD_RELPATH).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    if decoded is None:
        return None
    seq = _int_field(decoded, "seq")
    digest = _str_field(decoded, "hash")
    if seq is None or digest is None:
        return None
    return AccessHead(seq=seq, hash=digest)


def _last_line(path: Path) -> str | None:
    """Return the last non-empty line of *path*, reading from its end."""
    if not path.exists():
        return None
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - _TAIL_CHUNK_BYTES))
        chunk = handle.read()
        if (
            size > _TAIL_CHUNK_BYTES
            and chunk.count(b"\n") < _LINES_FOR_A_WHOLE_LAST_LINE
        ):
            handle.seek(0)
            chunk = handle.read()
    lines = [line for line in chunk.decode("utf-8", "replace").splitlines() if line]
    return lines[-1] if lines else None


def _tail(path: Path) -> _Tail | None:
    """Return the legible parts of *path*'s last line, or ``None`` when empty."""
    line = _last_line(path)
    if line is None:
        return None
    row = _decoded(line) or {}
    return _Tail(
        hash=_sha(line), seq=_int_field(row, "seq"), prev=_str_field(row, "prev")
    )


def read_head(vault: Path) -> AccessHead | None:
    """Return the vault's recorded head.

    Args:
        vault: The vault root.

    Returns:
        The anchor; the genesis head when neither anchor nor rows exist; or
        ``None`` when the anchor is missing or illegible beside existing rows.
    """
    anchor = _anchor(vault)
    if anchor is not None:
        return anchor
    if (vault / ACCESS_HEAD_RELPATH).exists():
        return None
    return _GENESIS_HEAD if _last_line(vault / ACCESS_LOG_RELPATH) is None else None


def _chain_base(anchor: AccessHead | None, tail: _Tail | None) -> AccessHead:
    """Return what the next row chains from.

    The anchor when there is one, so a truncated file keeps its gap; the file's
    last row when it is exactly the anchor's successor (an append interrupted
    before its anchor was written); the file's last row when there is no anchor.
    """
    if anchor is None:
        if tail is None:
            return _GENESIS_HEAD
        return AccessHead(seq=tail.seq or 0, hash=tail.hash)
    if tail is not None and tail.seq == anchor.seq + 1 and tail.prev == anchor.hash:
        return AccessHead(seq=tail.seq, hash=tail.hash)
    return anchor


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #

_LOCKS: dict[Path, threading.Lock] = {}
"""One in-process lock per resolved log path; ``flock`` covers other processes."""

_LOCKS_GUARD: Final[threading.Lock] = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    """Return the one in-process lock for *path*."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(path, threading.Lock())


def _write_anchor(vault: Path, head: AccessHead) -> None:
    """Replace the anchor atomically with *head*, durably."""
    anchor = vault / ACCESS_HEAD_RELPATH
    staged = anchor.with_name(anchor.name + ".tmp")
    with staged.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps({"seq": head.seq, "hash": head.hash}, sort_keys=True))
        handle.flush()
        os.fsync(handle.fileno())
    staged.replace(anchor)


def _operator_fields(consumer: str) -> dict[str, str]:
    """Return the ``operator_reason`` field for a row written under a grant.

    Present only on a row whose consumer is the grant in flight, so every
    other row is byte-identical to a 0.53 row.

    Args:
        consumer: The row's audit stamp.

    Returns:
        ``{"operator_reason": reason}``, or ``{}``.
    """
    grant = _OPERATOR_GRANT.get()
    if grant is None or grant.consumer != consumer:
        return {}
    return {OPERATOR_REASON_FIELD: grant.reason}


class AccessLog:
    """The access log of one vault.

    Args:
        vault_path: The vault root.
    """

    def __init__(self, vault_path: Path) -> None:
        """Resolve the log's paths; no I/O."""
        self.vault_path = vault_path
        self.log_path = vault_path / ACCESS_LOG_RELPATH
        self._lock = _lock_for(self.log_path.resolve(strict=False))

    def record(
        self,
        *,
        tool: str,
        consumer: str,
        outcome: str | None,
        at: str,
        alongside: Callable[[], None],
    ) -> None:
        """Run *alongside*, then append its row, both under this log's lock.

        ``seq`` and ``prev`` are not parameters: they are read from the anchor
        inside the lock, so no caller can place a row out of order.

        Args:
            tool: The audited tool name.
            consumer: The audit stamp.
            outcome: The MCP entry's ``outcome`` (``None`` when the tool ran).
            at: The audited instant, in the published spelling.
            alongside: The MCP append this row mirrors. When it raises, no row
                is written and the error propagates.
        """
        bound = _REQUEST.get()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.log_path.open("a", encoding="utf-8") as handle:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                alongside()
                base = _chain_base(_anchor(self.vault_path), _tail(self.log_path))
                row = {
                    "seq": base.seq + 1,
                    "at": at,
                    "consumer": consumer,
                    "tool": tool,
                    "outcome": _OUTCOMES.get(outcome, OUTCOME_ADMITTED),
                    "returns_content": returns_content(
                        tool=tool,
                        outcome=outcome,
                        operation_id=None if bound is None else bound.operation_id,
                    ),
                    "on_behalf_of": None if bound is None else bound.on_behalf_of,
                    "prev": base.hash,
                } | _operator_fields(consumer)
                line = canonical_line(row)
                handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
                _write_anchor(
                    self.vault_path, AccessHead(seq=base.seq + 1, hash=_sha(line))
                )
            finally:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# --------------------------------------------------------------------------- #
# Reading a page
# --------------------------------------------------------------------------- #


def _lines_from_the_end(handle: BinaryIO) -> Iterator[bytes]:
    """Yield *handle*'s non-empty lines, last first, a chunk at a time."""
    position = handle.seek(0, os.SEEK_END)
    partial = b""
    while position > 0:
        start = max(0, position - _TAIL_CHUNK_BYTES)
        handle.seek(start)
        partial, *whole = (handle.read(position - start) + partial).split(b"\n")
        position = start
        yield from (line for line in reversed(whole) if line)
    if partial:
        yield partial


def _rows_after(path: Path, *, after: int, limit: int) -> AccessPage | None:
    """Return the page by reading back from the end, if the chain is whole there.

    Whole means that every line from the end back to row *after* is a row, each
    one ``seq`` below the next and hashing to the next one's ``prev``. The rows
    that follow *after* are then exactly the ones passed, and nothing before it
    has to be read.

    Args:
        path: The log.
        after: The ``seq`` the reader already holds.
        limit: The most rows to return.

    Returns:
        The page, or ``None`` when row *after* is not reached over a whole
        chain, which only a pass from the start can answer.
    """
    head: AccessHead | None = None
    newer: dict[str, Any] | None = None
    # Appended oldest-last, so what falls off is the newest: past the limit.
    kept: deque[dict[str, Any]] = deque(maxlen=limit)
    with path.open("rb") as handle:
        for raw in _lines_from_the_end(handle):
            line = raw.decode("utf-8")
            row = _decoded(line)
            seq = None if row is None else _int_field(row, "seq")
            if row is None or seq is None or "\r" in line:
                return None
            link = AccessHead(seq=seq, hash=_sha(line))
            if newer is not None and link != (newer["seq"] - 1, newer.get("prev")):
                return None
            head = head or link
            if seq <= after:
                break
            kept.append(row)
            newer = row
        else:
            return None
    if head is None or seq != after:
        return None
    return AccessPage(rows=list(reversed(kept)), head=head)


def read_rows(vault: Path, *, after: int, limit: int) -> AccessPage | None:
    """Return up to *limit* rows with ``seq`` above *after*, and the head.

    A reader that keeps up pays for the rows it has not seen, not for the
    log's whole length: the file is read back from its end to row *after*
    (:func:`_rows_after`). Adepthood polls this, and its handshake appends a
    row each time, so a full pass per poll made every poll dearer than the one
    before.

    Where the chain back to *after* is not whole (a row dropped, edited or
    illegible, a log cut below *after*), the whole file is read in one pass in
    file order instead, so a reader re-checking the chain sees the break.
    Lines that are not JSON objects are then not returned, and still move the
    head. Damage before *after*, in rows the reader already holds, is
    :func:`verify_access_log`'s to report.

    Args:
        vault: The vault root.
        after: Return rows whose ``seq`` is greater than this.
        limit: The most rows to return.

    Returns:
        The page — empty at the genesis head when there is no log — or
        ``None`` when the log exists but cannot be read.
    """
    path = vault / ACCESS_LOG_RELPATH
    if not path.exists():
        return AccessPage(rows=[], head=_GENESIS_HEAD)
    try:
        page = _rows_after(path, after=after, limit=limit) if after > 0 else None
        return page or _rows_from_the_start(path, after=after, limit=limit)
    except (OSError, UnicodeDecodeError):
        return None


def _rows_from_the_start(path: Path, *, after: int, limit: int) -> AccessPage:
    """Return the page by reading every line of *path*, in file order."""
    rows: list[dict[str, Any]] = []
    head = _GENESIS_HEAD
    with path.open("r", encoding="utf-8") as handle:
        for raw in handle:
            line = raw.rstrip("\n")
            if not line:
                continue
            row = _decoded(line)
            seq = None if row is None else _int_field(row, "seq")
            head = AccessHead(seq=head.seq if seq is None else seq, hash=_sha(line))
            if (
                row is not None
                and seq is not None
                and seq > after
                and len(rows) < limit
            ):
                rows.append(row)
    return AccessPage(rows=rows, head=head)


# --------------------------------------------------------------------------- #
# Verifying
# --------------------------------------------------------------------------- #


class IntegrityProblem(StrEnum):
    """What the once-per-start verifier can find, named by type only.

    Attributes:
        MALFORMED: A line that is not a row of exactly the published fields.
        OUT_OF_ORDER: A row whose ``seq`` is not its predecessor's plus one.
        BROKEN_LINK: A row whose ``prev`` is not the hash of the line before.
        HEAD_MISMATCH: The file does not end at the anchor: truncated, or its
            last row edited.
        HEAD_MISSING: Rows exist but the anchor is gone or illegible.
        UNREADABLE: The log exists and cannot be read at all.
    """

    MALFORMED = "malformed"
    OUT_OF_ORDER = "out_of_order"
    BROKEN_LINK = "broken_link"
    HEAD_MISMATCH = "head_mismatch"
    HEAD_MISSING = "head_missing"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class AccessLogVerdict:
    """The verifier's finding: a count per problem type, empty when clean.

    Attributes:
        problems: Problem type to number of occurrences.
    """

    problems: dict[IntegrityProblem, int]


def _has_published_keys(row: Mapping[str, Any]) -> bool:
    """Return whether *row* has every row field, plus at most a valid reason."""
    if set(row) - {OPERATOR_REASON_FIELD} != set(ACCESS_ROW_FIELDS):
        return False
    return (
        OPERATOR_REASON_FIELD not in row
        or row[OPERATOR_REASON_FIELD] in _OPERATOR_REASONS
    )


def _as_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return *row* when it is exactly the published shape, else ``None``."""
    if row is None or not _has_published_keys(row):
        return None
    seq = _int_field(row, "seq")
    prev = _str_field(row, "prev")
    on_behalf_of = row["on_behalf_of"]
    shaped = (
        seq is not None
        and seq >= 1
        and all(isinstance(row[name], str) for name in ("at", "consumer", "tool"))
        and row["outcome"] in _OUTCOMES.values()
        and isinstance(row["returns_content"], bool)
        and (on_behalf_of is None or isinstance(on_behalf_of, str))
        and prev is not None
        and len(prev) == _HASH_HEX_CHARS
    )
    return row if shaped else None


def _walk(lines: Iterable[str], found: Counter[IntegrityProblem]) -> AccessHead | None:
    """Check every row's ``seq`` and ``prev``; return the file's own head.

    Returns:
        The last row's ``seq`` and line hash, the genesis head for no lines,
        or ``None`` when the last line is not a row.
    """
    previous_hash = GENESIS_HASH
    expected: int | None = 1
    head: AccessHead | None = _GENESIS_HEAD
    for line in lines:
        row = _as_row(_decoded(line))
        if row is None:
            found[IntegrityProblem.MALFORMED] += 1
            expected = None
            head = None
        else:
            if expected is not None and row["seq"] != expected:
                found[IntegrityProblem.OUT_OF_ORDER] += 1
            if row["prev"] != previous_hash:
                found[IntegrityProblem.BROKEN_LINK] += 1
            expected = row["seq"] + 1
            head = AccessHead(seq=row["seq"], hash=_sha(line))
        previous_hash = _sha(line)
    return head


class LogMark(NamedTuple):
    """Where the log ended at one moment, so it can be checked as it was then.

    Attributes:
        size: The file's length in bytes, or ``None`` when there was no file.
        anchor: The stored anchor, or ``None`` when absent or illegible.
    """

    size: int | None
    anchor: AccessHead | None


def mark_log_end(vault: Path) -> LogMark:
    """Return where the log ends now, reading its size and anchor but no row.

    Taken under the log's in-process lock, so the two agree while this process
    is appending.

    Args:
        vault: The vault root.

    Returns:
        The mark to hand :func:`verify_access_log`.
    """
    path = vault / ACCESS_LOG_RELPATH
    with _lock_for(path.resolve(strict=False)):
        size = path.stat().st_size if path.exists() else None
        return LogMark(size=size, anchor=_anchor(vault))


def _started_over(vault: Path, mark: LogMark) -> bool:
    """Return whether the log was removed and begun again since *mark*.

    The anchor only ever moves forward, except when a vault purge
    (:mod:`creek.purge.meta`) removes it with the log it anchors.
    """
    if mark.anchor is None:
        return False
    now = _anchor(vault)
    return now is None or now.seq < mark.anchor.seq


def _lines_before(path: Path, size: int | None) -> Iterator[str]:
    """Yield the non-empty lines in the first *size* bytes of *path*.

    One at a time: a small vault is checked beside its requests, and a long log
    held whole would take memory from them.
    """
    if size is None or not path.exists():
        return
    with path.open("rb") as handle:
        left = size
        while raw := handle.readline(left):
            left -= len(raw)
            yield from (line for line in raw.decode("utf-8").splitlines() if line)


def verify_access_log(vault: Path, mark: LogMark | None = None) -> AccessLogVerdict:
    """Walk the log against its chain and its anchor, as both stood at *mark*.

    Rows appended since *mark* are not read. That is what lets a running vault
    be checked while it writes, and the answer still be the one its start would
    have given: an append renews the anchor, so a missing one would otherwise
    be repaired before anybody noticed. Where the log has been purged and begun
    again since *mark*, there is nothing left of what was marked, and the log is
    checked as it stands.

    Args:
        vault: The vault root.
        mark: Where the log ended when it was marked, or ``None`` to check it
            as it stands.

    Returns:
        A count per problem type; empty for an untouched log or no log.
    """
    if mark is None or _started_over(vault, mark):
        mark = mark_log_end(vault)
    found: Counter[IntegrityProblem] = Counter()
    try:
        file_head = _walk(_lines_before(vault / ACCESS_LOG_RELPATH, mark.size), found)
    except (OSError, UnicodeDecodeError):
        return AccessLogVerdict(problems={IntegrityProblem.UNREADABLE: 1})
    if mark.anchor is None:
        if file_head != _GENESIS_HEAD:
            found[IntegrityProblem.HEAD_MISSING] += 1
    elif file_head != mark.anchor:
        found[IntegrityProblem.HEAD_MISMATCH] += 1
    return AccessLogVerdict(problems=dict(found))


def alert_on_tampering(vault: Path, mark: LogMark | None = None) -> AccessLogVerdict:
    """Verify the log and log one alert per problem type, by type and count.

    Nothing else is logged: no path, no row, no consumer.

    Args:
        vault: The vault root.
        mark: Where the log ended when it was marked, or ``None`` to check it
            as it stands.

    Returns:
        The verdict, for a caller that wants it.
    """
    verdict = verify_access_log(vault, mark)
    for problem in sorted(verdict.problems):
        logger.warning(
            "access log integrity alert type=%s count=%d",
            problem.value,
            verdict.problems[problem],
        )
    return verdict
