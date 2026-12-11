"""An upload never carries the #1329 "run --pin-source-ids" advisory (#2139).

The advisory warns that a markdown *re-ingest* will mint new ids for
fragments whose sources were never pinned, and so leave duplicates behind.
An upload's identity is not that scheme: ``creek.upload`` and ``POST
/v1/uploads`` key every document on the ``upload`` ledger, so a re-sent
``external_id`` comes back ``unchanged`` or ``updated`` under the same id and
nothing duplicates. On a vault filled only through uploads the markdown ledger
is empty, so before #2139 every markdown upload after the first was told to
run a shell command a managed-vault caller cannot run, about a duplicate that
cannot happen.

The advisory is now scoped to the ledger the run writes under: a run whose
identity a caller forced onto another ledger is not warned. A markdown
``creek ingest`` of an un-pinned vault still is, which is the run the advice
is about.
"""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any, Final

from creek.ingest.journal_staging import UPLOAD_LEDGER_SOURCE
from creek.ingest.markdown import MarkdownIngestor
from creek.ingest.pipeline import (
    LEDGERED_SOURCE_TYPE,
    run_ingest,
    unpinned_vault_warning,
)
from tests.v1_api_support import client, envelope, headers, seed_vault

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

UPLOAD_PATH: Final[str] = "/v1/uploads"
"""The upload route."""

_PIN_ADVICE: Final[str] = "--pin-source-ids"
"""The remedy every #1329 advisory names."""


def _vault(tmp_path: Path) -> Path:
    """Return a fresh, seeded vault with an empty ``01-Fragments``."""
    root = seed_vault(tmp_path / "vault")
    (root / "01-Fragments").mkdir(parents=True, exist_ok=True)
    return root


def _upload(vault: Path, filename: str, text: str, external_id: str) -> httpx.Response:
    """POST one markdown upload to *vault* at the ``personal`` tier."""
    body: dict[str, Any] = {
        "filename": filename,
        "content_base64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
        "external_id": external_id,
        "tier": "personal",
    }
    with client(vault_path=vault) as api:
        response: httpx.Response = api.post(
            UPLOAD_PATH, json=body, headers=headers(ceiling="personal")
        )
    return response


def _advice(response: httpx.Response) -> list[str]:
    """Return every advisory on *response* that names the pin migration."""
    warnings = envelope(response).get("warnings") or []
    return [warning for warning in warnings if _PIN_ADVICE in warning]


def test_no_markdown_upload_on_an_upload_only_vault_is_told_to_pin(
    tmp_path: Path,
) -> None:
    """The issue's table: a second file, a resend and an edit all stay quiet."""
    vault = _vault(tmp_path)

    first = _upload(vault, "a.md", "# A\n\nThe first note.\n", "ext-a")
    second = _upload(vault, "b.md", "# B\n\nThe second note.\n", "ext-b")
    resent = _upload(vault, "a.md", "# A\n\nThe first note.\n", "ext-a")
    edited = _upload(vault, "a.md", "# A\n\nThe first note, edited.\n", "ext-a")

    assert [_advice(r) for r in (first, second, resent, edited)] == [[], [], [], []]
    first_id = envelope(first)["fragment_id"]
    assert envelope(resent)["fragment_id"] == first_id
    assert envelope(edited)["fragment_id"] == first_id


def _unpinned(tmp_path: Path) -> tuple[Path, Path]:
    """Return a vault holding one markdown fragment no ledger records, and a source."""
    vault = _vault(tmp_path)
    stray = vault / "01-Fragments" / "Notes" / "pre-existing.md"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_text("---\nid: frag-0ldc0ffee123\n---\nA note.\n", encoding="utf-8")
    source = tmp_path / "src" / "note.md"
    source.parent.mkdir()
    source.write_text("# Note\n\nA markdown source.\n", encoding="utf-8")
    return vault, source


def _ingest(vault: Path, source: Path, ledger_source: str | None) -> list[str]:
    """Ingest *source* as markdown under *ledger_source*; return its pin advice."""
    emitted: list[str] = []
    run_ingest(
        ingestor_cls=MarkdownIngestor,
        source_type="markdown",
        input_path=source,
        vault_path=vault,
        ledger_source=ledger_source,
        on_warning=emitted.append,
    )
    return [message for message in emitted if _PIN_ADVICE in message]


def test_a_markdown_ingest_of_an_unpinned_vault_still_warns(tmp_path: Path) -> None:
    """``creek ingest`` writes under markdown identity: the advice is for it."""
    vault, source = _unpinned(tmp_path)

    assert _ingest(vault, source, None) != []


def test_a_run_forcing_the_markdown_ledger_still_warns(tmp_path: Path) -> None:
    """Naming the markdown ledger explicitly is still markdown identity."""
    vault, source = _unpinned(tmp_path)

    assert _ingest(vault, source, LEDGERED_SOURCE_TYPE) != []


def test_an_upload_run_on_an_unpinned_vault_is_not_warned(tmp_path: Path) -> None:
    """The upload ledger keys this run; no re-mint of it can duplicate."""
    vault, source = _unpinned(tmp_path)

    assert _ingest(vault, source, UPLOAD_LEDGER_SOURCE) == []


def test_the_check_names_the_ledger_it_is_scoped_to(tmp_path: Path) -> None:
    """The predicate itself: markdown identity warns, borrowed identity does not."""
    vault, _source = _unpinned(tmp_path)

    assert unpinned_vault_warning("markdown", vault) is not None
    assert (
        unpinned_vault_warning("markdown", vault, ledger_source=LEDGERED_SOURCE_TYPE)
        is not None
    )
    assert (
        unpinned_vault_warning("markdown", vault, ledger_source=UPLOAD_LEDGER_SOURCE)
        is None
    )
