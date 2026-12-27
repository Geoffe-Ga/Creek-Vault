"""Ordinary words are not masked, and real secrets still are (#2518)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from creek.config import RedactionConfig
from creek.redact.redactor import Redactor
from creek.redact.scanner import RedactionScanner

if TYPE_CHECKING:
    from pathlib import Path

_RANDOM = "aB3xK9mQ7zR2vN5tL8wYcD4e"  # pragma: allowlist secret
_LETTERS = "qwmzkrvhtplxnbgdjsfc"

_NOT_SECRET = [
    '{"risk_management_strategy_overview": 1}',
    "see /task-list-for-the-release-of-the-creek/",
    "disk_usage_of_every_folder_",
    "export API_KEY=$API_KEY",
    'TOKEN="${GITHUB_TOKEN}"',
    "TOKEN=$(cat",
    "token={token}",
    "TOKEN=%GITHUB_TOKEN%",
    "TOKEN: x\nTOKEN = ${{ secrets.TOKEN }}",
    'api_key=os.environ["OPENAI_API_KEY"],',
    "api_key=os.environ.get('OPENAI_API_KEY')",
    'api_key = os.getenv("OPENAI_API_KEY")',
    "const token = process.env.GITHUB_TOKEN;",
    'client = Client(api_key="your-api-key")',
    "API_KEY=YOUR_API_KEY_HERE",
    "API_KEY=<your-key>",
    'API_KEY="sk-..."',
    "API_KEY=xxxxxxxx",
    "Client(api_key=api_key)",
    "Client(api_key=settings.openai_api_key)",
    "const token = authToken;",
    "max_tokens=4096,",
    "token = None",
    'secret = ""',
    "if token == null",
]

_SECRET = [
    f"sk-{_RANDOM}",
    f"risk_sk-{_RANDOM}",
    f"sk-{_LETTERS}",
    f"sk_live_{_LETTERS[:16]}",
    "sk_test_only_words_after_a_known_start",
    f"sk_management_{_RANDOM[:12]}",
    f"API_KEY={_RANDOM}",
    f'API_KEY="{_RANDOM}"',
    f"API_KEY=$API_KEY{_RANDOM}",
    f"TOKEN=${{TOKEN:-{_RANDOM}}}",
    f'api_key=os.getenv("API_KEY","{_RANDOM}")',
    f"API_KEY=API_KEY={_RANDOM}",
    "SECRET=correct-horse-battery",
    "SECRET=$ecret!",
    "SECRET=hunter2",
    "SECRET=mysecret",
    "SECRET=4096",
    'TOKEN="access_token"',
    "TOKEN=<abc123>",
]


@pytest.fixture()
def tools() -> tuple[RedactionScanner, Redactor]:
    """A scanner and a redactor with the defaults, for one run."""
    config = RedactionConfig()
    scanner = RedactionScanner(config=config)
    return scanner, Redactor(config=config, salt=scanner.salt)


@pytest.mark.parametrize("text", _NOT_SECRET)
def test_ordinary_words_are_left_alone(
    tools: tuple[RedactionScanner, Redactor], tmp_path: Path, text: str
) -> None:
    """The scan reports no key, and the rewriting changes none."""
    scanner, redactor = tools
    path = tmp_path / "one.txt"
    path.write_text(text, encoding="utf-8")
    loose = {"api_key", "env_secret"}

    assert loose.isdisjoint(match.match_type for match in scanner.scan_file(path))
    assert redactor.redact_tokens(text, sorted(loose)) == text


@pytest.mark.parametrize("text", _SECRET)
def test_what_could_be_a_value_is_still_masked(
    tools: tuple[RedactionScanner, Redactor], text: str
) -> None:
    """A literal, or anything written flush against a reference."""
    masked = tools[1].redact_tokens(text, ["api_key", "env_secret"])

    assert "[REDACTED:" in masked
    assert _RANDOM[:12] not in masked
    assert _LETTERS[:16] not in masked
