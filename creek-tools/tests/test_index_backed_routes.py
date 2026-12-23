"""The foreground routes read fragment metadata from the sidecar index (#2200).

``GET /v1/wheel``, the reflection's ``entry_ref`` resolution, the compiled-page
provenance behind ``related`` and the praxis routes, classify-entry, the journal
``PUT`` overwrite gate, the journal ``DELETE`` source lookup and
``GET /v1/pipeline/status`` used to parse every fragment file to answer one
request. These tests pin the acceptance criteria of #2200:

* each seam opens a bounded number of fragment files, and the bound is the same
  for a 20-fragment and a 2,000-fragment vault;
* each answers exactly what the walking implementation answers on a fixture
  vault that holds every tier (a missing key included), a duplicate id, a
  non-fragment note and an unreadable file, so tier ceilings and withheld
  counts are unchanged;
* when the index cannot answer, the seam walks the vault rather than allowing;
* a row whose file changed underneath it is re-read, never served;
* a row whose stored value does not parse never answers: the seam walks (#2292).
"""

from __future__ import annotations

import builtins
import io
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest

from creek.classify.privacy_filter import fragment_tier
from creek.ingest.pipeline import derive_source_key
from creek.ingest.upload_receipts import record_upload_receipts
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    PrivacyTier,
    SourcePlatform,
)
from creek.vault.index import index_path, open_index
from creek.vault.reader import iter_vault_fragments
from creek.vault.writer import VaultWriter
from creek_mcp import pipeline_status
from creek_mcp.compiled_pages import read_corpus
from creek_mcp.httpapi.journal import _fragment_ids_for_source
from creek_mcp.tier_ceiling import TierCeiling, frontmatter_tier
from creek_mcp.tools.classify_entry import _read_entry
from creek_mcp.tools.journal import _existing_tier, journal_staged_path
from creek_mcp.tools.reflect import _resolve_entry
from creek_mcp.tools.upload import _existing_tier as _upload_tier
from creek_mcp.tools.wheel import wheel_tool

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

_SMALL: Final[int] = 20
"""Fragments in the small vault of the corpus-independence comparison."""

_LARGE: Final[int] = 2000
"""Fragments in the large vault: the issue's seeded corpus size."""

_CONSUMER: Final[str] = "consumer-2200"
"""The journal and upload consumer the fixtures write as."""

_TIERS: Final[tuple[PrivacyTier, ...]] = (
    PrivacyTier.OPEN,
    PrivacyTier.PERSONAL,
    PrivacyTier.INTIMATE,
    PrivacyTier.UNCLASSIFIED,
)
"""The tiers the seeded fragments rotate through."""

_FREQUENCIES: Final[tuple[Frequency, ...]] = (
    Frequency.F1,
    Frequency.F4,
    Frequency.F7,
    Frequency.UNCLASSIFIED,
)
"""The primary frequencies the seeded fragments rotate through."""

_CEILINGS: Final[tuple[TierCeiling, ...]] = tuple(TierCeiling)
"""Every declared ceiling a parity check runs at."""

_WIRE_CEILINGS: Final[tuple[TierCeiling, ...]] = (
    TierCeiling.OPEN,
    TierCeiling.PERSONAL,
)
"""The ceilings ``/v1`` can declare, and so the ones pipeline status takes."""

_UPLOADS: Final[int] = 6
"""Upload receipts the pipeline-status page lists."""


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a minimal vault ``VaultWriter`` accepts."""
    return _empty_vault(tmp_path / "vault")


def _empty_vault(root: Path) -> Path:
    """Scaffold an empty vault at *root* and return it."""
    for relative in (
        "00-Creek-Meta/Processing-Log",
        "01-Fragments",
        "10-Liminal/Orphaned",
    ):
        (root / relative).mkdir(parents=True)
    (root / "00-Creek-Meta" / "creek_config.yaml").write_text("{}\n", encoding="utf-8")
    return root


def _source_key(vault: Path, external_id: str) -> str:
    """Return the ``origin_key`` a journal entry's fragments carry."""
    staged = journal_staged_path(vault, external_id, consumer_scope=_CONSUMER)
    return derive_source_key(str(staged), vault)


def _fragment(vault: Path, number: int) -> Fragment:
    """Return the *number*-th seeded fragment: tier, frequency and links rotate."""
    return Fragment(
        id=f"frag-r{number:06d}",
        title=f"Routed note {number}",
        source=FragmentSource(
            platform=SourcePlatform.MARKDOWN,
            origin_key=_source_key(vault, f"entry-{number % 7}"),
        ),
        privacy_tier=_TIERS[number % len(_TIERS)],
        frequency=FrequencyClassification(
            primary=_FREQUENCIES[number % len(_FREQUENCIES)]
        ),
        eddies=[f"[[Eddy {number % 3}]]"],
        threads=[f"[[Thread {number % 2}]]"],
    )


def _seed(vault: Path, count: int) -> VaultWriter:
    """Write *count* fragments through the writer and return it."""
    writer = VaultWriter(vault_path=vault)
    for number in range(count):
        writer.write_fragment(_fragment(vault, number), f"Body of note {number}.")
    return writer


def _path_of(vault: Path, fragment_id: str) -> Path:
    """Return the file the writer filed *fragment_id* under."""
    found = VaultWriter(vault_path=vault).find_fragment(fragment_id)
    assert found is not None
    return found


def _edit(path: Path, **changes: Any) -> None:
    """Rewrite *path*'s front matter outside Creek, moving its mtime forward."""
    post = frontmatter.load(str(path))
    for key, value in changes.items():
        if value is None:
            post.metadata.pop(key, None)
        else:
            post.metadata[key] = value
    before = path.stat().st_mtime_ns
    path.write_text(frontmatter.dumps(post) + "\n", encoding="utf-8")
    later = before + 1_000_000_000
    os.utime(path, ns=(later, later))


def _mixed_vault(vault: Path) -> Path:
    """Seed every case the walk and the index must agree on.

    Twelve fragments over every tier and frequency, one with its
    ``privacy_tier`` key removed (fails closed to ``intimate``), a second file
    carrying an existing id at a stricter tier, a non-fragment note carrying a
    fragment-shaped ``id`` and ``origin_key``, and an unreadable file.
    """
    writer = _seed(vault, 12)
    _edit(_path_of(vault, "frag-r000004"), privacy_tier=None)
    duplicate = vault / "01-Fragments" / "Elsewhere" / "copy-of-r1.md"
    duplicate.parent.mkdir(parents=True)
    duplicate.write_text(
        _path_of(vault, "frag-r000001")
        .read_text(encoding="utf-8")
        .replace("privacy_tier: personal", "privacy_tier: intimate"),
        encoding="utf-8",
    )
    note = vault / "01-Fragments" / "Loose" / "plain-note.md"
    note.parent.mkdir(parents=True)
    note.write_text(
        "---\nid: frag-loose\nsource:\n  origin_key: "
        f"{_source_key(vault, 'entry-1')}\n---\nA loose note.\n",
        encoding="utf-8",
    )
    (vault / "01-Fragments" / "Loose" / "broken.md").write_text(
        "---\nid: [unclosed\n---\n", encoding="utf-8"
    )
    del writer
    return vault


@dataclass
class _Opens:
    """Every fragment file opened while it was recording."""

    root: Path
    paths: list[str]

    def count(self) -> int:
        """Return how many fragment-file opens were recorded."""
        return len(self.paths)


@contextmanager
def _counting_opens(vault: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Opens]:
    """Record each open of a ``.md`` file under a corpus subtree of *vault*.

    Both spellings of the builtin are wrapped, because ``frontmatter.load``
    reaches ``builtins.open`` through :func:`codecs.open` while
    :meth:`pathlib.Path.open` calls ``io.open``. SQLite opens its own file in
    C, so the index itself is never counted.
    """
    real_open = builtins.open
    roots = tuple(
        str(vault / subdir)
        for subdir in ("01-Fragments", "09-Reference", "11-Other-Authors")
    )
    opens = _Opens(vault, [])

    def _open(file: Any, *args: Any, **kwargs: Any) -> Any:
        """Record a corpus markdown path, then open it for real."""
        name = os.fspath(file) if isinstance(file, (str, os.PathLike)) else ""
        if isinstance(name, str) and name.endswith(".md") and name.startswith(roots):
            opens.paths.append(name)
        return real_open(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", _open)
        patch.setattr(io, "open", _open)
        yield opens


def _build_index(vault: Path) -> None:
    """Build the vault's index, as the first request after an upgrade would."""
    open_index(vault).close()


def _without_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every index open fail, so each seam must fall back to its walk."""

    def _unavailable(_vault: Path) -> Any:
        """Stand in for an index SQLite cannot open."""
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr("creek_mcp.vault_index.open_index", _unavailable)


def _record_uploads(vault: Path, fragment_ids: list[str]) -> None:
    """Record one upload receipt per fragment id, newest last."""
    start = datetime(2026, 11, 1, tzinfo=UTC)
    for number, fragment_id in enumerate(fragment_ids):
        record_upload_receipts(
            vault,
            consumer=_CONSUMER,
            external_id=f"upload-{number}",
            filename=f"upload-{number}.md",
            tier="open",
            fragment_ids=[fragment_id],
            at=start + timedelta(minutes=number),
        )


def _status(vault: Path, ceiling: TierCeiling) -> tuple[list[Any], int]:
    """Return the pipeline-status rows and withheld count at *ceiling*."""
    pipeline_status._CACHES.tiers.clear()
    response = pipeline_status.build_status(
        vault,
        consumer=_CONSUMER,
        ceiling=ceiling,
        limit=_UPLOADS,
        worker_id="worker-2200",
        active_job_ids=frozenset(),
        with_totals=False,
    )
    return list(response.documents), response.documents_withheld


def _wheel(vault: Path, ceiling: TierCeiling) -> dict[str, Any]:
    """Return the wheel at *ceiling*."""
    return wheel_tool(vault_path=vault, privacy_tier_ceiling=ceiling)


def _entry(vault: Path, entry_ref: str) -> tuple[str, PrivacyTier | None]:
    """Return what reflecting on *entry_ref* resolves."""
    return _resolve_entry(None, entry_ref, vault)


def _classify(vault: Path, entry_ref: str) -> tuple[PrivacyTier, Any]:
    """Return classify-entry's gate tier and record for *entry_ref*."""
    tier, record = _read_entry(vault, entry_ref)
    return tier, None if record is None else (record[0].id, record[1])


def _withdrawal(vault: Path, external_id: str) -> tuple[list[str], bool]:
    """Return the journal ``DELETE`` lookup of *external_id*'s fragments."""
    staged = journal_staged_path(vault, external_id, consumer_scope=_CONSUMER)
    return _fragment_ids_for_source(vault, staged)


def _compiled(vault: Path) -> Any:
    """Return the compiled-page provenance index."""
    return read_corpus(vault)


_ROUTE_READS: Final[dict[str, Callable[[Path], object]]] = {
    "wheel": lambda vault: _wheel(vault, TierCeiling.PERSONAL),
    "reflection entry_ref": lambda vault: _entry(vault, "frag-r000003"),
    "compiled provenance": _compiled,
    "classify-entry": lambda vault: _classify(vault, "frag-r000003"),
    "journal PUT gate": lambda vault: _existing_tier(vault, "frag-r000003"),
    "upload overwrite gate": lambda vault: _upload_tier(vault, ["frag-r000003"]),
    "journal DELETE lookup": lambda vault: _withdrawal(vault, "entry-3"),
    "pipeline status": lambda vault: _status(vault, TierCeiling.PERSONAL),
}
"""One read per foreground seam, each naming an existing fragment."""

_OPEN_BOUNDS: Final[dict[str, int]] = {
    "wheel": 0,
    "reflection entry_ref": 1,
    "compiled provenance": 0,
    "classify-entry": 1,
    "journal PUT gate": 0,
    "upload overwrite gate": 0,
    "journal DELETE lookup": 0,
    "pipeline status": 0,
}
"""The most fragment files each seam may open: the files it returns."""


def _opens_per_route(vault: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Return how many fragment files each seam opens on *vault*."""
    counts: dict[str, int] = {}
    for name, read in _ROUTE_READS.items():
        with _counting_opens(vault, monkeypatch) as opens:
            read(vault)
        counts[name] = opens.count()
    return counts


def _sized_vault(root: Path, count: int) -> Path:
    """Return a vault of *count* fragments, uploads recorded, index built."""
    vault = _empty_vault(root)
    _seed(vault, count)
    _record_uploads(vault, [f"frag-r{n:06d}" for n in range(_UPLOADS)])
    _build_index(vault)
    return vault


def test_each_route_opens_a_bounded_number_of_files_at_2000_fragments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seams open the files they return, at 20 and at 2,000 fragments alike."""
    small = _opens_per_route(_sized_vault(tmp_path / "small", _SMALL), monkeypatch)
    large = _opens_per_route(_sized_vault(tmp_path / "large", _LARGE), monkeypatch)

    assert large == small
    assert large == _OPEN_BOUNDS


@contextmanager
def _counting_stats(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record each ``stat`` and ``lstat`` made, of any path.

    A walk of ``01-Fragments`` stats every file in it, on every supported
    Python, so the count is what a walk costs whatever the wall clock on a
    loaded machine says. It is counted at the ``os`` functions because a
    directory listing has no stable seam to count at: :mod:`glob` binds its
    own reference to ``os.scandir`` when it is imported. SQLite works on its
    own file in C and is never counted.
    """
    stats: list[str] = []
    real_stat, real_lstat = os.stat, os.lstat

    def _stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        """Record one stat, then make it."""
        stats.append(os.fspath(path) if isinstance(path, os.PathLike) else str(path))
        return real_stat(path, *args, **kwargs)

    def _lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        """Record one lstat, then make it."""
        stats.append(os.fspath(path) if isinstance(path, os.PathLike) else str(path))
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", _stat)
        patch.setattr(os, "lstat", _lstat)
        yield stats


def _gate_stats(vault: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    """Return how many stats one journal ``PUT`` overwrite-gate lookup makes."""
    _existing_tier(vault, "frag-r000003")
    with _counting_stats(monkeypatch) as stats:
        _existing_tier(vault, "frag-r000003")
    return len(stats)


def test_the_journal_gate_never_walks_the_fragment_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The #970 overwrite gate costs the same at 20 and at 2,000 fragments (#1081).

    It used to refresh the whole index first: a ``stat`` of every corpus file
    on every journal update, linear in the vault and about two seconds at
    35,000 fragments. Now it stats only what the id lookup itself needs, the
    files carrying that id among them, and opens none.
    """
    small = _gate_stats(_sized_vault(tmp_path / "small", _SMALL), monkeypatch)
    large = _gate_stats(_sized_vault(tmp_path / "large", _LARGE), monkeypatch)

    assert large == small
    assert large < _SMALL


def _upload_gate_stats(vault: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    """Return how many stats one ``creek.upload`` overwrite-gate lookup makes."""
    _upload_tier(vault, ["frag-r000003"])
    with _counting_stats(monkeypatch) as stats:
        _upload_tier(vault, ["frag-r000003"])
    return len(stats)


def test_the_upload_gate_never_walks_the_fragment_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``creek.upload``'s #970 gate costs the same at 20 and at 2,000 fragments (#2327).

    It used to call ``source_tiers`` directly: a ``stat`` and a parse of every
    fragment file on every upload update and idempotent re-send, about 14
    seconds at 35,000 fragments. Now it stats only what the id lookup needs.
    """
    small = _upload_gate_stats(_sized_vault(tmp_path / "small", _SMALL), monkeypatch)
    large = _upload_gate_stats(_sized_vault(tmp_path / "large", _LARGE), monkeypatch)

    assert large == small
    assert large < _SMALL


def _parity_reads(vault: Path) -> dict[str, object]:
    """Return every seam's answer on *vault*, at every ceiling and target."""
    answers: dict[str, object] = {}
    for ceiling in _CEILINGS:
        answers[f"wheel@{ceiling}"] = _wheel(vault, ceiling)
    for ceiling in _WIRE_CEILINGS:
        answers[f"status@{ceiling}"] = _status(vault, ceiling)
    for ref in ("frag-r000001", "frag-r000004", "frag-r000007", "frag-loose", "nope"):
        answers[f"entry:{ref}"] = _entry(vault, ref)
        answers[f"classify:{ref}"] = _classify(vault, ref)
        answers[f"gate:{ref}"] = _existing_tier(vault, ref)
        answers[f"upload-gate:{ref}"] = _upload_tier(vault, [ref])
    answers["upload-gate:set"] = _upload_tier(
        vault, ["frag-r000001", "frag-r000004", "frag-r000007", "nope"]
    )
    answers["upload-gate:none-resolve"] = _upload_tier(vault, ["nope", "frag-gone"])
    for number in range(7):
        answers[f"withdraw:{number}"] = _withdrawal(vault, f"entry-{number}")
    answers["compiled"] = _compiled(vault)
    return answers


def test_the_index_answers_exactly_what_the_walk_answers(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every seam's answer, tier ceilings and withheld counts included, is unchanged."""
    _mixed_vault(vault)
    _record_uploads(
        vault,
        ["frag-r000000", "frag-r000001", "frag-r000002", "frag-r000004", "frag-gone"],
    )
    _build_index(vault)

    indexed = _parity_reads(vault)
    with monkeypatch.context() as patch:
        _without_index(patch)
        walked = _parity_reads(vault)

    assert indexed == walked
    withheld = {ceiling: _status(vault, ceiling)[1] for ceiling in _WIRE_CEILINGS}
    assert withheld == {TierCeiling.OPEN: 4, TierCeiling.PERSONAL: 2}


def test_a_row_whose_file_changed_underneath_is_re_read_never_served(
    vault: Path,
) -> None:
    """An edit made outside Creek after the index was built is what every seam sees."""
    _seed(vault, 8)
    _record_uploads(vault, ["frag-r000000"])
    _build_index(vault)
    target = _path_of(vault, "frag-r000000")
    assert _existing_tier(vault, "frag-r000000") == PrivacyTier.OPEN

    _edit(target, privacy_tier="intimate", frequency={"primary": "F9"})

    assert _existing_tier(vault, "frag-r000000") == PrivacyTier.INTIMATE
    assert _upload_tier(vault, ["frag-r000000"]) == PrivacyTier.INTIMATE
    assert _classify(vault, "frag-r000000")[0] == PrivacyTier.INTIMATE
    assert _entry(vault, "frag-r000000")[1] == PrivacyTier.INTIMATE
    assert _status(vault, TierCeiling.PERSONAL) == ([], 1)
    assert _compiled(vault).tier_by_id["frag-r000000"] == PrivacyTier.INTIMATE
    assert _wheel(vault, TierCeiling.ALL)["wheel"]["F9"]["count"] == 1


def test_a_fragment_written_outside_creek_is_found(vault: Path) -> None:
    """A file the index has never seen is still found by id and by source."""
    _seed(vault, 4)
    _build_index(vault)
    outside = vault / "01-Fragments" / "Hand" / "made.md"
    outside.parent.mkdir(parents=True)
    outside.write_text(
        _path_of(vault, "frag-r000003")
        .read_text(encoding="utf-8")
        .replace("frag-r000003", "frag-hand")
        .replace("privacy_tier: unclassified", "privacy_tier: intimate"),
        encoding="utf-8",
    )

    assert _existing_tier(vault, "frag-hand") == PrivacyTier.INTIMATE
    assert _upload_tier(vault, ["frag-hand"]) == PrivacyTier.INTIMATE
    assert _classify(vault, "frag-hand")[1] is not None
    assert "frag-hand" in _withdrawal(vault, "entry-3")[0]
    assert _compiled(vault).tier_by_id["frag-hand"] == PrivacyTier.INTIMATE


def test_an_unavailable_index_walks_rather_than_allows(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no index to ask, the gates still read the vault and refuse above ceiling."""
    _seed(vault, 4)
    _without_index(monkeypatch)

    assert _existing_tier(vault, "frag-r000002") == PrivacyTier.INTIMATE
    assert _existing_tier(vault, "frag-missing") == PrivacyTier.INTIMATE
    assert _upload_tier(vault, ["frag-r000002"]) == PrivacyTier.INTIMATE
    assert _upload_tier(vault, ["frag-missing"]) == PrivacyTier.INTIMATE
    assert _classify(vault, "frag-r000002")[0] == PrivacyTier.INTIMATE


_SET_COLUMN: Final[dict[str, str]] = {
    "declared_tier": "UPDATE fragments SET declared_tier = ?",
    "privacy_tier": "UPDATE fragments SET privacy_tier = ?",
    "eddies": "UPDATE fragments SET eddies = ?",
}
"""The columns a route parses, each with the statement that overwrites it."""


def _set_every_row(vault: Path, column: str, value: str) -> None:
    """Overwrite *column* on every index row, as a hand edit would.

    The files are untouched, so each row's stamp still matches and no refresh
    re-reads it: the bad value is what a route would be served.

    Args:
        vault: A vault whose index is built.
        column: One of :data:`_SET_COLUMN`'s columns.
        value: The value to store.
    """
    with closing(sqlite3.connect(index_path(vault))) as connection, connection:
        changed = connection.execute(
            _SET_COLUMN[column],
            (value,),
        ).rowcount
    assert changed


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("declared_tier", "secret"),
        ("privacy_tier", "secret"),
        ("eddies", "[[Eddy 1]"),
    ],
)
def test_a_row_that_does_not_parse_never_answers(
    vault: Path, monkeypatch: pytest.MonkeyPatch, column: str, value: str
) -> None:
    """Every route walks past a row whose stored value names nothing (#2292)."""
    _mixed_vault(vault)
    _record_uploads(vault, ["frag-r000000", "frag-r000001", "frag-r000002"])
    _build_index(vault)
    _set_every_row(vault, column, value)

    answered = _parity_reads(vault)
    with monkeypatch.context() as patch:
        _without_index(patch)
        walked = _parity_reads(vault)

    assert answered == walked


def test_a_bad_row_is_logged_by_type_and_never_by_value(
    vault: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The stored value is vault-side text, so the log names the error's type only."""
    _seed(vault, 4)
    _build_index(vault)
    _set_every_row(vault, "declared_tier", "canary-tier-value")

    with caplog.at_level("WARNING", logger="creek_mcp.vault_index"):
        assert _existing_tier(vault, "frag-r000000") == PrivacyTier.OPEN

    assert "ValueError" in caplog.text
    assert "canary-tier-value" not in caplog.text


def test_the_indexed_gate_tier_is_the_shared_fail_closed_reading(
    vault: Path,
) -> None:
    """The index's ``declared_tier`` equals both raw-front-matter tier readers."""
    _mixed_vault(vault)
    with open_index(vault) as index:
        stored = {row.path: row for row in index.iter()}
    assert stored
    for path, fragment, _body, raw in iter_vault_fragments(vault / "01-Fragments"):
        row = stored[path.relative_to(vault).as_posix()]
        assert row.declared_tier == fragment_tier(fragment, raw)
        assert row.declared_tier == frontmatter_tier(raw)
        assert row.primary_frequency == str(fragment.frequency.primary)
