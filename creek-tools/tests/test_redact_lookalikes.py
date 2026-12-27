"""Ordinary words are not masked, and real secrets are (#2518, #2524, #2525)."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

import pytest

from creek.config import RedactionConfig
from creek.redact.patterns import PATTERN_METADATA
from creek.redact.redactor import Redactor
from creek.redact.scanner import RedactionScanner

if TYPE_CHECKING:
    from pathlib import Path

_RANDOM = "aB3xK9mQ7zR2vN5tL8wYcD4e"  # pragma: allowlist secret
_LOOSE = ["api_key", "env_secret", "named_secret", "password"]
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
    "token = get_token()",
    "token = (token",
    "user_token = tokens.fetch({",
    "token = login(user",
    'token = input("Enter',
    "token = _read_token(messages)",
    "secret = load.my_first(as_dict=True)",
    "tokens = [word",
    "tokens = [nlp.make_.run()",
    "token = b64encode(pair.encode('ascii')).decode('ascii')",
    "token_headers = {'Authorization':",
    'token = f"{user}:{key}"',
    "token = user+':'+key",
    "secret==1.2.3",
    "API_KEY=\u29c9",
    'password: ""',
    "password = ''",
    "password: ':****'",
    "password: '('",
    "password=$PASSWORD",
    "password: your-password",
    f'"next_page_token": "{_RANDOM}"',
    f'"asset_pointer": "file-service://file-{_RANDOM}"',
    f'"token": "https://weirs.example/{_RANDOM}"',
    '"token": "the-name-of-the-access-token-2"',
    '"secret": "${{secrets.DEPLOY_TOKEN_V2}}"',
    '"api_key": "sixteen-ordinary-words"',
    '"token": "aaaaaaaaaaaaaaaaaaaaaaaa1"',
    '"token_count": 12345678901234567890',
    '"token": "12345678901234567890"',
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
    "SECRET=pass(word",
    "SECRET=[abc",
    "SECRET=1.2.3",
    "SECRET=$!",
    "SECRET = hunter2",
    "token = abc+def+ghi",
    "token = login('hunter')",
    f"token = '{_RANDOM}'",
    f'token = decrypt("{_RANDOM}")',
    f"token = decrypt({_RANDOM}",
    f'token = f"{{user}}:{_RANDOM}"',
    f"token = {{'Authorization':'{_RANDOM}'",
    "password: hunter2",
    "password: 'test'",
    "password: !!!!",
    f'"access_token": "{_RANDOM * 2}"',
    f"'api_key': '{_RANDOM}'",
    f'\\"client_secret\\":\\"{_RANDOM}\\"',
    f'"refreshToken" : "{_RANDOM}"',
    f'apiKey: "{_RANDOM}"',
    f'"oauth2_token": "{_RANDOM}"',
    f'"secret": "${_RANDOM}"',
    '"secret": "abcd-1234-qwer-5678-zxcv"',
    f'"token": "abc://{_RANDOM[:4]}"\n"token": "{_RANDOM}"',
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

    found = {match.match_type for match in scanner.scan_file(path)}

    assert found.isdisjoint(_LOOSE)
    assert redactor.redact_tokens(text, _LOOSE) == text


@pytest.mark.parametrize("text", _SECRET)
def test_what_could_be_a_value_is_still_masked(
    tools: tuple[RedactionScanner, Redactor], text: str
) -> None:
    """A literal, or anything written flush against a reference."""
    masked = tools[1].redact_tokens(text, _LOOSE)

    assert "[REDACTED:" in masked
    assert _RANDOM[:12] not in masked
    assert _LETTERS[:16] not in masked


def test_a_file_whose_secret_is_masked_is_still_json(
    tools: tuple[RedactionScanner, Redactor],
) -> None:
    """The name stays, and a second run changes nothing."""
    masked = tools[1].redact_tokens(
        json.dumps({"id": 1, "access_token": _RANDOM}), _LOOSE
    )

    assert json.loads(masked) == {"id": 1, "access_token": "[REDACTED:named_secret]"}
    assert tools[1].redact_tokens(masked, _LOOSE) == masked


@pytest.mark.parametrize("text", ["a" * 5000, "a-" * 5000, '"token":"' * 5000])
def test_a_long_run_of_letters_takes_no_time(text: str) -> None:
    """A first form of the pattern took seconds for 200 letters (#2524)."""
    start = time.perf_counter()

    assert PATTERN_METADATA["named_secret"].pattern.search(text) is None
    assert time.perf_counter() - start < 1
