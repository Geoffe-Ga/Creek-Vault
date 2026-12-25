"""Tests for creek.generate.judged_ledger, what reports remember of a model's noes."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from creek.generate.judged_ledger import read_ledger, text_digest, write_ledger

if TYPE_CHECKING:
    from pathlib import Path


def test_what_is_written_is_read_back(tmp_path: Path) -> None:
    """The ledger lands in the vault's state folder, which it makes if needed."""
    ledger = {"frag-b": text_digest("two"), "frag-a": text_digest("one")}

    write_ledger(tmp_path, "x.json", ledger)

    assert read_ledger(tmp_path, "x.json") == ledger
    assert (tmp_path / "00-Creek-Meta" / "State" / "x.json").is_file()


def test_two_ledgers_do_not_share_their_noes(tmp_path: Path) -> None:
    """A note that is no decision may still be about a plan given up."""
    write_ledger(tmp_path, "decisions.json", {"frag-a": "digest"})

    assert read_ledger(tmp_path, "compost.json") == {}


@pytest.mark.parametrize("content", ["", "{", "[]", "null", '"frag-a"'])
def test_a_ledger_that_cannot_be_read_is_empty(tmp_path: Path, content: str) -> None:
    """The cost is asking again, never skipping a note nobody judged."""
    write_ledger(tmp_path, "x.json", {})
    path = tmp_path / "00-Creek-Meta" / "State" / "x.json"
    path.write_text(content, encoding="utf-8")

    assert read_ledger(tmp_path, "x.json") == {}


def test_a_digest_changes_with_the_text() -> None:
    """An edited note is judged again, and one left alone is not."""
    assert text_digest("caf\u00e9") == text_digest("caf\u00e9")
    assert text_digest("caf\u00e9") != text_digest("cafe")
