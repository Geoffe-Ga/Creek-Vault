"""Redacting an export leaves the ids that hold it together (#2511)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from uuid import UUID

import pytest

from creek.config import RedactionConfig
from creek.ingest.chatgpt import ChatGPTIngestor
from creek.redact.redactor import Redactor
from creek.redact.scanner import RedactionScanner

if TYPE_CHECKING:
    from pathlib import Path

_ID = "7f3c9b1e-52ad-4e80-9d6f-a1b8c2e4d507"
_KEY = "aB3xK9mQ7zR2vN5tL8wY"  # pragma: allowlist secret


@pytest.fixture()
def tools() -> tuple[RedactionScanner, Redactor]:
    """A scanner and a redactor with the defaults, for one run."""
    config = RedactionConfig()
    scanner = RedactionScanner(config=config)
    return scanner, Redactor(config=config, salt=scanner.salt)


@pytest.mark.parametrize("text", [_ID, _ID.upper(), f'{{"parent": "{_ID}"}}'])
def test_a_record_id_is_not_a_secret(
    tools: tuple[RedactionScanner, Redactor], tmp_path: Path, text: str
) -> None:
    """Neither the scan nor the rewriting takes it for one."""
    scanner, redactor = tools
    path = tmp_path / "one.txt"
    path.write_text(text, encoding="utf-8")

    assert not scanner.scan_file(path)
    assert redactor.redact_content(text) == text


@pytest.mark.parametrize(
    "text", [f"{_ID}{_KEY}", f"{_KEY}-{_ID}", _ID.replace("-", ""), f"{_ID}_{_ID}"]
)
def test_only_a_whole_id_is_spared(
    tools: tuple[RedactionScanner, Redactor], text: str
) -> None:
    """A secret beside an id is found, and so is a bare run of hex."""
    assert tools[1].redact_content(text) == "[REDACTED:high_entropy_string]"


def test_a_redacted_chatgpt_export_still_reads(
    tools: tuple[RedactionScanner, Redactor], tmp_path: Path
) -> None:
    """Every message is still tied to the one before it."""
    ids = [
        str(UUID(int=0x9E3779B97F4A7C15F39CC0605CEDC834 * n % 2**128))
        for n in range(1, 21)
    ]
    mapping = {
        one: {
            "parent": ids[at - 1] if at else None,
            "children": ids[at + 1 : at + 2],
            "message": {
                "author": {"role": "assistant" if at % 2 else "user"},
                "content": {"parts": [f"Line {at}, wren@example.com"]},
            },
        }
        for at, one in enumerate(ids)
    }
    talk = {"id": "c", "title": "T", "mapping": mapping, "current_node": ids[-1]}
    path = tmp_path / "conversations.json"
    path.write_text(tools[1].redact_content(json.dumps([talk])), encoding="utf-8")

    said = [one.content for one in ChatGPTIngestor().ingest(tmp_path).fragments]

    assert said == [f"Line {at}, [REDACTED:email]" for at in range(20)]
