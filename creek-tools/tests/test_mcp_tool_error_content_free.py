"""An MCP tool's unexpected exception reaches the client content-free (#2255).

The pinned SDK wraps any exception a tool raises as ``ToolError(f"Error
executing tool {name}: {e}")`` and serves that string to the client as
``isError`` content. So an exception whose message quoted a fragment's title or
body — a parse error, a model failure echoing its prompt — handed the owner's
writing to the MCP client, which is often a model on a cloud route, past every
tier gate. #2211 keeps the same text out of the operator logs; the client
response is a separate channel, pinned here.

Every assertion reads the answer a real MCP client session receives over the
wire, never the library's string format, so a bump of ``mcp`` that changes how
the SDK words its error cannot silently re-open the leak. Deliberate refusals
(#2091, :mod:`creek_mcp.config_refusal`) are returned, not raised, and keep
their fixed text.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from starlette.testclient import TestClient

from creek.classify.llm.local_boundary import LOOPBACK_ONLY_ENV
from creek_mcp.model_package import MODEL_PACKAGE_FILE_ENV
from creek_mcp.server import Transport, build_server
from creek_mcp.tools import journal as journal_mod
from creek_mcp.tools import link as link_mod
from tests.mcp_http_support import open_session, rpc
from tests.test_mcp_provider_refusal_redaction import _unloadable_config
from tests.v1_api_support import (
    CONSUMER,
    STRONG_TOKEN,
    FakeModel,
    build_app,
    seed_vault,
    verifier,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from mcp.server.fastmcp import FastMCP
    from mcp.types import CallToolResult

    from creek.classify.llm import LLMClassificationResult
    from creek.models import Fragment

SENTINEL: Final[str] = "QUIETHERON2255"
"""Planted in a fragment's filename, title and body; never in a response."""

_FRAGMENT_RELPATH: Final[str] = f"01-Fragments/Notes/{SENTINEL}.md"
"""Where the sentinel-bearing fragment lives in the vault."""


class _LeakyError(RuntimeError):
    """The failure every forced seam raises, so its type can be found."""


def _raise_quoting(text: str) -> None:
    """Raise :class:`_LeakyError` quoting *text*, from a cause quoting it too.

    Args:
        text: What the failing code was processing.

    Raises:
        _LeakyError: Always.
    """
    try:
        raise ValueError(f"could not parse {text!r}")
    except ValueError as cause:
        raise _LeakyError(f"failed while processing {text!r}") from cause


def _fragment_text(vault: Path) -> str:
    """Return the planted fragment's title and body, as a failing parser would.

    Args:
        vault: The served vault.

    Returns:
        ``"<title>: <body>"``.
    """
    post = frontmatter.loads((vault / _FRAGMENT_RELPATH).read_text(encoding="utf-8"))
    return f"{post.metadata['title']}: {post.content}"


class _ExplodingModel(FakeModel):
    """A classifier that fails mid-fragment, quoting the fragment's body."""

    def classify_with_reasoning(
        self, fragment: Fragment, content: str = ""
    ) -> LLMClassificationResult:
        """Raise quoting the fragment's title and body.

        Args:
            fragment: The fragment as loaded.
            content: Its body.

        Raises:
            _LeakyError: Always.
        """
        _raise_quoting(f"{fragment.title}: {content}")
        raise AssertionError("unreachable")  # pragma: no cover


@pytest.fixture(name="vault")
def _vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a seeded vault holding one sentinel-bearing fragment.

    Args:
        tmp_path: pytest's per-test directory.
        monkeypatch: pytest's patcher.

    Returns:
        The vault root.
    """
    vault = seed_vault(tmp_path / "vault")
    monkeypatch.delenv(LOOPBACK_ONLY_ENV, raising=False)
    monkeypatch.delenv(MODEL_PACKAGE_FILE_ENV, raising=False)
    post = frontmatter.Post(
        content=f"I told my sister I was fine but {SENTINEL} was not.\n",
        type="fragment",
        id="frag-canary",
        title=f"Letter about {SENTINEL}",
        source={"platform": "markdown", "author": "self"},
        privacy_tier="personal",
    )
    (vault / _FRAGMENT_RELPATH).write_text(frontmatter.dumps(post), encoding="utf-8")
    return vault


def _force_failure(tool: str, vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make *tool* raise from inside its body, quoting the planted fragment.

    Args:
        tool: The tool to break.
        vault: The served vault, whose fragment the failure quotes.
        monkeypatch: pytest's patcher.
    """

    def _explode(*_args: object, **_kwargs: object) -> None:
        _raise_quoting(_fragment_text(vault))

    if tool == "creek.classify":
        monkeypatch.setattr(
            "creek.classify.classify_engine.LLMClassifier", _ExplodingModel
        )
    elif tool == "creek.link":
        monkeypatch.setattr(link_mod, "run_link", _explode)
    else:
        monkeypatch.setattr(journal_mod, "ledger_for_source", _explode)


_FAILING_CALLS: Final[list[tuple[str, dict[str, Any]]]] = [
    ("creek.classify", {"method": "llm"}),
    ("creek.link", {"method": "eddies"}),
    (
        "creek.journal",
        {
            "content": "A quiet morning.",
            "external_id": "adepthood:entry:canary-2255",
            "tier": "personal",
            "privacy_tier_ceiling": "personal",
        },
    ),
]
"""``(tool, arguments)`` for each tool driven to an unexpected failure."""


def _call_over_session(
    server: FastMCP, name: str, arguments: dict[str, Any]
) -> CallToolResult:
    """Call *name* through a real MCP client session connected to *server*.

    Args:
        server: The built server.
        name: The tool to call.
        arguments: Its arguments.

    Returns:
        What the client received.
    """

    async def _run() -> CallToolResult:
        async with create_connected_server_and_client_session(server) as session:
            return await session.call_tool(name, arguments)

    return asyncio.run(_run())


def _error_text(result: CallToolResult) -> str:
    """Return the text of an ``isError`` answer, asserting it is one.

    Args:
        result: What the client received.

    Returns:
        The joined text content.
    """
    assert result.isError is True
    return " ".join(getattr(block, "text", "") for block in result.content)


@pytest.mark.parametrize(
    ("tool", "arguments"), _FAILING_CALLS, ids=[t for t, _ in _FAILING_CALLS]
)
def test_an_unexpected_tool_failure_reaches_the_client_without_content(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    """The client is told the tool and the exception type, and nothing else."""
    _force_failure(tool, vault, monkeypatch)
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    result = _call_over_session(server, tool, arguments)

    text = _error_text(result)
    assert SENTINEL not in result.model_dump_json()
    assert "could not parse" not in text
    assert tool in text
    assert _LeakyError.__name__ in text


def test_a_tool_registered_later_is_covered_too(vault: Path) -> None:
    """The guard sits at dispatch, so no tool can be registered outside it."""
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    @server.tool(name="creek.probe")
    def _probe() -> dict[str, Any]:
        """Fail quoting the planted fragment."""
        _raise_quoting(_fragment_text(vault))
        raise AssertionError("unreachable")  # pragma: no cover

    result = _call_over_session(server, "creek.probe", {})

    text = _error_text(result)
    assert SENTINEL not in result.model_dump_json()
    assert "creek.probe" in text
    assert _LeakyError.__name__ in text


def test_an_unknown_tool_is_still_named_as_unknown(vault: Path) -> None:
    """A call to no tool raised nothing inside one, so its answer is unchanged."""
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    result = _call_over_session(server, "creek.nonexistent", {})

    assert "Unknown tool" in _error_text(result)


def test_a_deliberate_config_refusal_keeps_its_fixed_text(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A #2091 refusal is an answer, not an exception, so it is untouched."""
    _unloadable_config("stale-creek-config", vault, tmp_path, monkeypatch)
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    result = _call_over_session(server, "creek.classify", {"method": "llm"})

    assert result.isError is False
    assert result.structuredContent is not None
    assert result.structuredContent["status"] == "refused"
    assert (
        result.structuredContent["reason"]
        == "classification unavailable: FileNotFoundError"
    )


@pytest.fixture(name="api")
def _api(vault: Path) -> Iterator[TestClient]:
    """Yield a client over the managed-style app that mounts ``/mcp``.

    Args:
        vault: The served vault.

    Yields:
        A client whose lifespan is running.
    """
    app = build_app(vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)}))
    with TestClient(app, raise_server_exceptions=False) as opened:
        yield opened


def test_the_network_mount_answers_content_free_too(
    vault: Path, api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``/mcp`` mount a managed vault serves gets the same answer, no opt-out."""
    _force_failure("creek.link", vault, monkeypatch)
    session = open_session(api)

    result = rpc(
        api,
        session["headers"],
        "tools/call",
        {"name": "creek.link", "arguments": {"method": "eddies"}},
    )

    assert result["isError"] is True
    assert SENTINEL not in json.dumps(result)
    assert _LeakyError.__name__ in json.dumps(result)
