"""A connected assistant on the owner's own computer cannot read Intimate notes.

``creek-tools-mcp`` over stdio is what Claude Desktop, Claude Code and similar
assistants start. Such a caller declares its own ``privacy_tier_ceiling`` and
sends every answer to its own model provider, so an uncapped local server let
an assistant ask for ``intimate`` and carry the note off the machine. A local
server is now held to ``personal`` unless the owner starts it with
``--allow-intimate``.

These tests go through the public boundary — ``build_server`` with
``server.call_tool``, and ``main`` — over a saved note marked ``intimate`` whose
body is a sentinel, so a pass means the text did not come back. The verdict
table itself lives in ``tests/test_mcp_policy.py``.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Final

import pytest

from creek_mcp import server as server_mod
from creek_mcp.audit import MCP_AUDIT_RELPATH
from creek_mcp.auth import ELEVATED_TOKEN_ENV
from creek_mcp.policy import Transport
from creek_mcp.remote_auth import CONSUMER_TOKENS_ENV
from creek_mcp.server import build_server, main

if TYPE_CHECKING:
    from pathlib import Path

    from mcp.server.fastmcp import FastMCP

_INTIMATE_BODY: Final = "CANARY-LOCAL-INTIMATE-51ce"
_PERSONAL_BODY: Final = "CANARY-LOCAL-PERSONAL-88ab"
_INTIMATE_PATH: Final = "07-Voice/Drafts/2026-12-24-intimate.md"
_PERSONAL_PATH: Final = "07-Voice/Drafts/2026-12-24-personal.md"

# Spelled out rather than imported, so a reword is a deliberate edit.
_REFUSAL_REASON: Final = (
    "this server may not be asked for a ceiling above 'personal'; the vault's "
    "owner has not allowed intimate content for connected assistants"
)


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """Return a vault holding one intimate and one personal saved draft."""
    (tmp_path / "00-Creek-Meta" / "audit").mkdir(parents=True)
    (tmp_path / "07-Voice" / "Drafts").mkdir(parents=True)
    for rel, tier, body in (
        (_INTIMATE_PATH, "intimate", _INTIMATE_BODY),
        (_PERSONAL_PATH, "personal", _PERSONAL_BODY),
    ):
        (tmp_path / rel).write_text(
            f"---\ntype: draft\ntitle: Saved {tier}\nprivacy_tier: {tier}\n---\n"
            f"# Saved\n\n{body}\n",
            encoding="utf-8",
        )
    return tmp_path


def _read(server: FastMCP, path: str, ceiling: str) -> str:
    """Read the saved draft at *path* and return the whole answer, serialised.

    Args:
        server: The built server under test.
        path: The draft's vault-relative path.
        ceiling: The ceiling the caller declares.

    Returns:
        Everything the caller was sent, as text to search.
    """
    result = asyncio.run(
        server.call_tool(
            "creek.drafts.read", {"path": path, "privacy_tier_ceiling": ceiling}
        )
    )
    return json.dumps(result, default=str)


def _audit_entries(vault: Path) -> list[dict[str, object]]:
    """Return every parsed MCP audit entry under *vault*, in write order."""
    lines = (vault / MCP_AUDIT_RELPATH).read_text("utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


# --------------------------------------------------------------------------- #
# The default server
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("ceiling", ["intimate", "all"])
def test_a_local_assistant_cannot_read_an_intimate_note(
    vault: Path, ceiling: str
) -> None:
    """Asking for ``intimate`` or ``all`` is refused, and the note stays put.

    Args:
        vault: The seeded vault.
        ceiling: The over-cap ceiling the assistant declares.
    """
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    answer = _read(server, _INTIMATE_PATH, ceiling)

    assert _INTIMATE_BODY not in answer
    assert _REFUSAL_REASON in answer


@pytest.mark.parametrize("ceiling", ["open", "personal"])
def test_an_admitted_ceiling_still_withholds_the_intimate_note(
    vault: Path, ceiling: str
) -> None:
    """The ceilings that do dispatch withhold the note, as they always did.

    Args:
        vault: The seeded vault.
        ceiling: An admitted ceiling.
    """
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    assert _INTIMATE_BODY not in _read(server, _INTIMATE_PATH, ceiling)


def test_a_local_assistant_still_reads_a_personal_note(vault: Path) -> None:
    """The cap takes nothing else away: ``personal`` still returns the text."""
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    assert _PERSONAL_BODY in _read(server, _PERSONAL_PATH, "personal")


def test_the_refusal_is_recorded_for_the_owner(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused attempt is audited under the assistant's name, content-free.

    Args:
        vault: The seeded vault.
        monkeypatch: Names the local consumer.
    """
    monkeypatch.setenv("CREEK_MCP_CONSUMER", "claude-desktop")
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    _read(server, _INTIMATE_PATH, "intimate")

    (entry,) = _audit_entries(vault)
    assert entry["tool"] == "creek.drafts.read"
    assert entry["consumer"] == "claude-desktop"
    assert entry["outcome"] == "refused"
    assert entry["args_summary"] == {}
    assert entry["tier_ceiling"] == "open"


# --------------------------------------------------------------------------- #
# The owner's setting
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("ceiling", ["intimate", "all"])
def test_the_owner_can_allow_intimate_content(vault: Path, ceiling: str) -> None:
    """With the owner's setting the same call returns the note.

    Also the positive control for the refusals above: the sentinel is genuinely
    in the document those calls addressed.

    Args:
        vault: The seeded vault.
        ceiling: The ceiling the caller declares.
    """
    server = build_server(
        transport=Transport.STDIO, vault_path=vault, allow_intimate=True
    )

    assert _INTIMATE_BODY in _read(server, _INTIMATE_PATH, ceiling)


@pytest.mark.parametrize(
    ("allow_intimate", "expected"),
    [
        (False, ["open", "personal"]),
        (True, ["open", "personal", "intimate", "all"]),
    ],
)
def test_the_handshake_offers_what_the_server_will_serve(
    vault: Path, allow_intimate: bool, expected: list[str]
) -> None:
    """The registered handshake is told the setting, so its menu is honest.

    Args:
        vault: The seeded vault.
        allow_intimate: The owner's setting.
        expected: The ceilings the handshake must publish.
    """
    server = build_server(
        transport=Transport.STDIO, vault_path=vault, allow_intimate=allow_intimate
    )
    result = asyncio.run(server.call_tool("creek.handshake", {}))
    structured = result[1] if isinstance(result, tuple) else result
    assert isinstance(structured, dict)

    assert structured["tier_model"]["ceilings"] == expected


def test_build_server_refuses_the_setting_on_the_network(vault: Path) -> None:
    """No setting makes intimate content reachable over the network.

    Args:
        vault: A vault; never read, the guard fires first.
    """
    with pytest.raises(ValueError, match="never reachable over the network"):
        build_server(transport=Transport.NETWORK, vault_path=vault, allow_intimate=True)


@pytest.mark.parametrize(
    ("argv", "expected"), [([], False), (["--allow-intimate"], True)]
)
def test_main_passes_the_owners_flag_to_the_server(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], expected: bool
) -> None:
    """The command line is where the owner decides, and off is the default.

    Args:
        monkeypatch: Routes ``build_server`` to a capture and clears the env.
        argv: The command line the assistant's config starts the server with.
        expected: The setting that must reach ``build_server``.
    """
    monkeypatch.delenv(ELEVATED_TOKEN_ENV, raising=False)
    captured: list[object] = []

    class _StubServer:
        def run(self, transport: str) -> None:
            del transport

    def _capture(**kwargs: object) -> _StubServer:
        captured.append(kwargs["allow_intimate"])
        return _StubServer()

    monkeypatch.setattr(server_mod, "build_server", _capture)
    main(argv)

    assert captured == [expected]


def test_main_refuses_the_flag_with_the_network_transport(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The combination exits naming both flags rather than ignoring one.

    Args:
        monkeypatch: Clears the credentials, which are never consulted.
        capsys: Captures argparse's message.
    """
    monkeypatch.delenv(ELEVATED_TOKEN_ENV, raising=False)
    monkeypatch.delenv(CONSUMER_TOKENS_ENV, raising=False)

    with pytest.raises(SystemExit) as excinfo:
        main(["--transport", "network", "--allow-intimate"])

    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "--allow-intimate is not available with --transport network" in err
