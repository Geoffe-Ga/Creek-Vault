"""Bootstrap + registration tests for the creek-tools MCP server (FEAT-010)."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek._fslock import DEFAULT_LOCK_TIMEOUT_SECONDS
from creek_mcp.auth import ELEVATED_TOKEN_ENV
from creek_mcp.contract import CONTRACT_VERSION, ONTOLOGY_VERSION
from creek_mcp.policy import REMOTE_ADMITTED_CEILINGS, Transport
from creek_mcp.remote_auth import (
    CONSUMER_TOKENS_ENV,
    ConsumerTokenVerifier,
    load_consumer_tokens,
)
from creek_mcp.server import SERVER_NAME, build_server

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


# Low-entropy test literals, not real credentials.
_WEAK_ELEVATED_TOKEN = "weak-" + "a" * 6  # 11 chars, under the 32-char floor
_BOUNDARY_ELEVATED_TOKEN = "a" * 32  # exactly on the floor
_STRONG_CONSUMER_TOKEN = "server-test-consumer-" + "b" * 22  # 43 chars


EXPECTED_TOOLS = {
    "creek.handshake",
    "creek.reflect",
    "creek.wheel",
    "creek.journal",
    "creek.upload",
    "creek.state.read",
    "creek.state.render",
    "creek.lint",
    "creek.mine",
    "creek.draft",
    "creek.author",
    "creek.revoice",
    "creek.mission",
    "creek.save",
    "creek.drafts.read",
    "creek.praxis.read",
    "creek.jobs.read",
    "creek.ingest",
    "creek.redact.scan",
    "creek.classify",
    "creek.classify.entry",
    "creek.link",
    "creek.report",
    "creek.skills.refresh",
    "creek.compile",
    "creek.purge.fragment",
    "creek.purge.source",
    "creek.purge.classifications",
    "creek.purge.daterange",
    "creek.purge.vault",
}


@pytest.fixture
def vault(tmp_path: Path) -> Iterator[Path]:
    """Yield a freshly seeded vault for the server tests."""
    for sub in (
        "00-Creek-Meta/State",
        "00-Creek-Meta/Processing-Log",
        "00-Creek-Meta/audit",
        "01-Fragments/Notes",
        "02-Threads/Active",
        "03-Eddies",
        "creek-skills",
    ):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    yield tmp_path


def _structured(result: object) -> dict[str, object]:
    """Pull the structured-content dict out of a FastMCP ``call_tool`` result."""
    return result[1] if isinstance(result, tuple) else result  # type: ignore[return-value, index]


def test_build_server_returns_fastmcp_instance(vault: Path) -> None:
    """The bootstrap returns a configured :class:`FastMCP` instance."""
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    assert server.name == SERVER_NAME


def test_build_server_registers_all_tools(vault: Path) -> None:
    """All FEAT-010 read + FEAT-011 write tools surface via ``list_tools``."""
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names == EXPECTED_TOOLS


def test_call_tool_handshake_reflects_registered_tools(vault: Path) -> None:
    """End-to-end: ``creek.handshake`` negotiates versions + the live tool list.

    Its ``capabilities`` must equal the names of the tools actually registered
    (not a hardcoded list), proving the #750 acceptance criterion through the
    registered async handler rather than only the unit-level helper.
    """
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    registered = {tool.name for tool in asyncio.run(server.list_tools())}
    result = asyncio.run(
        server.call_tool("creek.handshake", {"privacy_tier_ceiling": "open"}),
    )
    structured = _structured(result)
    assert structured["status"] == "ok"
    assert structured["available"] is True
    assert structured["contract_version"] == CONTRACT_VERSION
    assert structured["ontology_version"] == ONTOLOGY_VERSION
    assert structured["tiers"] == ["open", "personal", "intimate"]
    assert set(structured["capabilities"]) == registered  # type: ignore[arg-type]
    for expected in ("creek.handshake", "creek.ingest", "creek.classify"):
        assert expected in structured["capabilities"]  # type: ignore[operator]


def test_call_tool_reflect_returns_verbatim_notes(vault: Path) -> None:
    """End-to-end: ``creek.reflect`` returns verbatim-quoted notes (injected factory).

    The tier-keyed LLM factory is injected (no live provider); the registered
    tool wires it through ``reflect_tool``, whose verbatim-quote guard keeps only
    spans copied from the entry.
    """
    entry = "I rest sometimes and the work survives."
    note = '{"quote": "I rest sometimes", "kind": "reframe", "note": "Yours."}'
    payload = '{"notes": [' + note + "]}"
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
        reflect_llm_factory=lambda: lambda tier, *, max_tokens: lambda prompt: payload,
    )
    result = asyncio.run(
        server.call_tool(
            "creek.reflect",
            {"content": entry, "privacy_tier_ceiling": "open"},
        ),
    )
    structured = _structured(result)
    assert structured["status"] == "ok"
    assert structured["tool"] == "creek.reflect"
    assert structured["notes"][0]["quote"] == "I rest sometimes"  # type: ignore[index]


def test_call_tool_reflect_escalates_on_acute_distress(vault: Path) -> None:
    """The registered ``creek.reflect`` wires the real care guard (#753).

    Acute-distress content must escalate with the structured care signal and
    never reach the (injected) LLM — proving ``server.py`` threads
    ``acute_distress_guard`` into ``reflect_tool``.
    """
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
        reflect_llm_factory=lambda: (
            lambda tier, *, max_tokens: lambda prompt: '{"notes": []}'
        ),
    )
    result = asyncio.run(
        server.call_tool(
            "creek.reflect",
            {
                "content": "I am going to kill myself tonight.",
                "privacy_tier_ceiling": "open",
            },
        ),
    )
    structured = _structured(result)
    assert structured["status"] == "escalate"
    assert structured["care_signal"]["kind"] == "acute_distress"  # type: ignore[index]


def test_call_tool_journal_ingests_entry_idempotently(vault: Path) -> None:
    """End-to-end: ``creek.journal`` ingests an entry as a fragment, idempotently.

    Re-sending the same external id through the registered tool yields the same
    fragment id and no duplicate — proving the ledger-backed path is wired.
    """
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    payload = {
        "content": "A registered journal entry.",
        "external_id": "adep-srv-1",
        "timestamp": "2026-06-20T10:00:00+00:00",
        "tier": "personal",
        "privacy_tier_ceiling": "personal",
    }
    first = _structured(
        asyncio.run(server.call_tool("creek.journal", payload)),
    )
    second = _structured(
        asyncio.run(server.call_tool("creek.journal", payload)),
    )
    assert first["status"] == "ok"
    assert first["tool"] == "creek.journal"
    assert second["fragment_id"] == first["fragment_id"]
    assert len(sorted((vault / "01-Fragments").rglob("*.md"))) == 1


def test_upload_is_registered_and_advertised_as_a_capability(vault: Path) -> None:
    """``creek.upload`` reaches the handshake through registration alone (#1023).

    Worth asserting separately from the set-equality above because the two
    statements are made by different code. ``handshake_tool`` never holds a
    tool list of its own — ``build_server`` derives ``capabilities`` from
    ``server.list_tools()`` — so a name that appears there appears *because*
    the closure was registered. Hardcoding ``creek.upload`` into the handshake
    would satisfy this test while the tool itself was missing, which is exactly
    the regression the derivation exists to prevent.
    """
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    names = {tool.name for tool in asyncio.run(server.list_tools())}
    assert "creek.upload" in names
    structured = _structured(
        asyncio.run(
            server.call_tool("creek.handshake", {"privacy_tier_ceiling": "open"}),
        ),
    )
    capabilities = structured["capabilities"]
    assert isinstance(capabilities, list)
    assert "creek.upload" in capabilities
    assert structured["contract_version"] == CONTRACT_VERSION


def test_upload_over_the_server_surface_ingests_bytes(vault: Path) -> None:
    """End-to-end: ``creek.upload`` stages bytes and ingests them, idempotently.

    Driven through ``call_tool`` rather than through ``upload_tool`` because
    the registered closure is the only path a remote consumer has: it is what
    binds the vault, resolves the per-call consumer, and decides which
    arguments the tool even accepts. ``tests/test_mcp_upload.py`` owns the
    tool's behaviour; what is proved here is that the wiring reaches it.

    The second identical send is the wiring's own idempotency claim: it can
    only answer ``unchanged`` if the ledger-backed pipeline — not a bespoke
    per-call write — is what the closure hands the bytes to.
    """
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    payload = {
        "filename": "notes.txt",
        "content_base64": base64.b64encode(
            b"An uploaded note that arrived as bytes.",
        ).decode("ascii"),
        "external_id": "srv-1",
        "timestamp": "2026-06-20T10:00:00+00:00",
        "tier": "personal",
        "privacy_tier_ceiling": "personal",
    }
    first = _structured(asyncio.run(server.call_tool("creek.upload", payload)))
    second = _structured(asyncio.run(server.call_tool("creek.upload", payload)))
    assert first["status"] == "ok"
    assert first["tool"] == "creek.upload"
    assert first["source_type"] == "document"
    assert first["fragment_id"]
    assert second["action"] == "unchanged"
    assert second["fragment_id"] == first["fragment_id"]


def test_call_tool_wheel_returns_complete_frequency_balance(vault: Path) -> None:
    """End-to-end: ``creek.wheel`` returns a complete F1-F10 balance map.

    Even with an empty corpus the wheel is present and all-zero (the new-user
    case), proving the read-only aggregation is reachable through the registry.
    """
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool("creek.wheel", {"privacy_tier_ceiling": "open"}),
    )
    structured = _structured(result)
    assert structured["status"] == "ok"
    assert structured["tool"] == "creek.wheel"
    assert list(structured["wheel"].keys()) == [f"F{n}" for n in range(1, 11)]  # type: ignore[union-attr]
    assert structured["total_classified"] == 0


def test_call_tool_save_through_mcp(vault: Path) -> None:
    """End-to-end: ``call_tool("creek.save")`` writes the note and returns path."""
    for relparts in (
        ("02-Threads", "Active"),
        ("00-Creek-Meta", "audit"),
    ):
        (vault.joinpath(*relparts)).mkdir(parents=True, exist_ok=True)
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool(
            "creek.save",
            {
                "target": "thread",
                "body": "Note worth keeping.",
                "title": "Saved thread",
                "tier": "open",
                "privacy_tier_ceiling": "open",
            },
        ),
    )
    structured = _structured(result)
    assert structured["status"] == "ok"
    assert structured["tool"] == "creek.save"


def test_call_tool_drafts_read_through_mcp(vault: Path) -> None:
    """End-to-end: ``call_tool("creek.drafts.read")`` lists and reads a draft."""
    drafts = vault / "07-Voice" / "Drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    (drafts / "2026-11-10-essay.md").write_text(
        "---\ntitle: Saved essay\nprivacy_tier: open\nprompt: HIDDEN\n---\n"
        "# Saved essay\n\nBody text.\n",
        encoding="utf-8",
    )
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )

    listed = _structured(
        asyncio.run(server.call_tool("creek.drafts.read", {})),
    )
    read = _structured(
        asyncio.run(
            server.call_tool(
                "creek.drafts.read", {"path": "07-Voice/Drafts/2026-11-10-essay.md"}
            ),
        ),
    )

    assert listed["documents"] == [
        {
            "path": "07-Voice/Drafts/2026-11-10-essay.md",
            "kind": "draft",
            "title": "Saved essay",
        }
    ]
    assert read["status"] == "ok"
    assert read["markdown"] == "# Saved essay\n\nBody text."
    assert "HIDDEN" not in str(read)


def test_call_tool_praxis_read_through_mcp(vault: Path) -> None:
    """End-to-end: ``call_tool("creek.praxis.read")`` lists and reads a page."""
    fragments = vault / "01-Fragments" / "Notes"
    fragments.mkdir(parents=True, exist_ok=True)
    (fragments / "frag-sit.md").write_text(
        "---\ntype: fragment\nid: frag-sit\ntitle: Morning sit\nsource:\n"
        "  platform: journal\nprivacy_tier: open\n---\nSOURCE BODY\n",
        encoding="utf-8",
    )
    daily = vault / "04-Praxis" / "Daily"
    daily.mkdir(parents=True, exist_ok=True)
    (daily / "sit.md").write_text(
        "---\ntype: praxis\nid: praxis-frag-sit\ntitle: Sit each morning\n"
        "praxis_type: habit\nstatus: proposed\nderived_from: [frag-sit]\n"
        "privacy_tier: open\nderived_by: model\n---\nPage body.\n",
        encoding="utf-8",
    )
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )

    listed = _structured(asyncio.run(server.call_tool("creek.praxis.read", {})))
    read = _structured(
        asyncio.run(
            server.call_tool("creek.praxis.read", {"path": "04-Praxis/Daily/sit.md"})
        ),
    )

    assert [page["path"] for page in listed["pages"]] == ["04-Praxis/Daily/sit.md"]
    assert listed["pages"][0]["sources"] == [{"id": "frag-sit", "title": "Morning sit"}]
    assert listed["keyword_derived"] == 0
    assert read["page"]["markdown"] == "Page body."
    assert "SOURCE BODY" not in str(read)


def test_call_tool_save_through_mcp_refuses_without_tier(vault: Path) -> None:
    """The registered tool must refuse an omitted ``tier``, not default it.

    ``creek_mcp.tools.save.save_tool`` dropping its ``tier="open"`` default
    is not enough on its own: ``build_server``'s ``creek.save`` wrapper
    carries a second, independent default and forwards it explicitly. If
    that one regressed to ``"open"``, every unit test against ``save_tool``
    would stay green while the actual MCP transport — the surface the
    deployed SKILL files instruct agents to call — kept filing
    intimate-derived bodies in the clear. This drives the real registered
    tool so both defaults are pinned (issue #1434).
    """
    for relparts in (
        ("10-Liminal", "Unnamed"),
        ("00-Creek-Meta", "audit"),
    ):
        (vault.joinpath(*relparts)).mkdir(parents=True, exist_ok=True)
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    body = "Derived from an intimate fragment; never file this in the clear."
    result = asyncio.run(
        server.call_tool(
            "creek.save",
            {
                "target": "unnamed",
                "body": body,
                "title": "Derived via MCP",
                "provenance": ["frag-intimate-001"],
                "privacy_tier_ceiling": "open",
            },
        ),
    )
    structured = _structured(result)
    assert structured["status"] == "refused"
    assert "tier is required" in str(structured["reason"])
    assert list((vault / "10-Liminal" / "Unnamed").glob("*.md")) == []


def test_call_tool_journal_through_mcp_refuses_without_tier(vault: Path) -> None:
    """``creek.journal`` must refuse an omitted ``tier``, not default it to open.

    The ``creek.journal`` wrapper ``_journal``, registered by
    ``creek_mcp.server._register_conversation_tools``, carries a SECOND,
    independent default. Before #1494 it declared its own ``tier: str =
    "open"`` and forwarded it explicitly, so the wrapper — not the tool —
    was what a caller who omitted the key actually got. It declares
    ``tier: str | None = None`` today; this test is what keeps it that way.
    Reverting only that wrapper — while keeping the fix in
    ``creek_mcp/tools/journal.py`` — was measured through this same transport
    to restore ``status: ok`` with ``privacy_tier: open`` stamped on the
    fragment on disk, while every tool-level unit test in
    ``tests/test_mcp_journal.py`` stayed green. Only a test driven through the
    registered tool can see that, which is why this one exists (#1494).

    The reason substring is load-bearing, not cosmetic: ``PrivacyTier(None)``
    raises ``ValueError``, so deleting the ``tier is None`` guard still yields
    ``status: refused`` — with reason ``unknown tier None``. A status-only
    assertion cannot tell the fix from its absence.

    The payload carries content no vault should hold in the clear, and the
    filesystem is asserted on directly: a refusal that had already staged the
    entry would be a correct-looking response over a leak.
    """
    for relparts in (
        ("01-Fragments", "Journal"),
        ("00-Creek-Meta", "adepthood", "journal"),
        ("00-Creek-Meta", "audit"),
    ):
        (vault.joinpath(*relparts)).mkdir(parents=True, exist_ok=True)
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool(
            "creek.journal",
            {
                "content": "I relapsed last night and I have not told anyone.",
                "external_id": "j-no-tier-1",
                "privacy_tier_ceiling": "open",
            },
        ),
    )
    structured = _structured(result)
    assert structured["status"] == "refused"
    assert "tier is required" in str(structured["reason"])
    assert list((vault / "01-Fragments" / "Journal").glob("*.md")) == []
    assert list((vault / "00-Creek-Meta" / "adepthood" / "journal").glob("*")) == []
    # The whole tree, not only the expected leaf: which subdirectory the
    # markdown ingestor files a journal entry under is its business, and a
    # glob aimed at the wrong folder would pass while the entry sat in
    # another one.
    assert list((vault / "01-Fragments").rglob("*.md")) == []


def test_call_tool_upload_through_mcp_refuses_without_tier(vault: Path) -> None:
    """``creek.upload`` must refuse an omitted ``tier``, not default it to open.

    The twin of the journal case, and it needs its own test because the
    defaults are its own: the ``creek.upload`` wrapper ``_upload``, also
    registered by ``creek_mcp.server._register_conversation_tools``, carried a
    pre-#1494 ``tier: str = "open"`` independent both of
    ``creek_mcp/tools/upload.py``'s and of the journal wrapper's, and declares
    ``tier: str | None = None`` today. Fixing three of the four and shipping is
    how this defect survives, so all four are pinned separately (#1494).

    ``"tier is required"`` is asserted rather than only ``refused`` because
    ``PrivacyTier(None)`` raises, so the guard's absence still produces a
    refusal — reading ``unknown tier None`` — and a status-only assertion
    would pass over the restored default.

    The staging dir and the fragment tree are both asserted empty: the upload
    tool stages bytes to disk before ingesting them, so a document that
    reached staging under a defaulted ``open`` is on disk in the clear
    whatever the response says.
    """
    for relparts in (
        ("00-Creek-Meta", "adepthood", "uploads"),
        ("01-Fragments", "Unsorted"),
        ("00-Creek-Meta", "audit"),
    ):
        (vault.joinpath(*relparts)).mkdir(parents=True, exist_ok=True)
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool(
            "creek.upload",
            {
                "filename": "notes.md",
                "content_base64": base64.b64encode(b"# Note\n\nbody\n").decode(
                    "ascii",
                ),
                "external_id": "u-no-tier-1",
                "privacy_tier_ceiling": "open",
            },
        ),
    )
    structured = _structured(result)
    assert structured["status"] == "refused"
    assert "tier is required" in str(structured["reason"])
    assert list((vault / "00-Creek-Meta" / "adepthood" / "uploads").glob("*")) == []
    assert list((vault / "01-Fragments" / "Unsorted").glob("*.md")) == []
    # As above: the routed subdirectory is the ingestor's choice, so the
    # emptiness claim is made over the whole fragment tree as well.
    assert list((vault / "01-Fragments").rglob("*.md")) == []


def test_every_tool_requires_privacy_tier_ceiling_parameter(vault: Path) -> None:
    """The FEAT-010 acceptance criterion: ceiling is in every tool's schema.

    FEAT-012 carve-out: ``creek.purge.*`` tools don't read vault
    content — they take an elevated ``auth_token`` instead — so the
    tier-ceiling invariant doesn't apply to them.
    """
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    tools = asyncio.run(server.list_tools())
    for tool in tools:
        if tool.name.startswith("creek.purge."):
            continue
        schema = tool.inputSchema
        assert "privacy_tier_ceiling" in schema["properties"], (
            f"{tool.name} missing privacy_tier_ceiling in its input schema"
        )


def test_the_upload_tool_says_what_a_busy_vault_does(vault: Path) -> None:
    """An agent reads only the description, and ``/v1`` behaves differently (#2325)."""
    server = build_server(transport=Transport.STDIO, vault_path=vault)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}

    description = " ".join((tools["creek.upload"].description or "").split())

    assert (
        f"waited for up to {DEFAULT_LOCK_TIMEOUT_SECONDS:.0f} seconds, then "
        "refused with nothing written"
    ) in description


def test_no_write_tool_advertises_a_default_tier(vault: Path) -> None:
    """No registered tool may publish a ``default`` for ``tier`` (#1494).

    The forcing function, and the only assertion here that catches the *class*
    rather than the instance. The published input schema is the surface MCP
    clients read: a ``default`` on ``tier`` tells every client that omitting
    the field is a supported call whose meaning the server has already chosen.
    That default is generated from the ``build_server`` wrapper's own signature
    and is independent of the tool function's, so a guard added in
    ``creek_mcp/tools/*.py`` alone leaves the advertised contract unchanged.

    It would have caught both #1434 (``creek.save``) and #1494
    (``creek.journal`` / ``creek.upload``) at the point either was written, and
    it catches the next one: a write verb added in a year with ``tier: str =
    "open"`` fails HERE, with nobody involved having to remember this issue.

    The subset floor is what keeps the loop honest. Asserting only "every tool
    that has a ``tier`` property has no default" is vacuously true of an empty
    set, so renaming the schema key — or moving the tier into a nested object
    — would silently retire the whole gate. Naming the three write verbs that
    must be in it means such a rename fails loudly instead.
    """
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    tools = asyncio.run(server.list_tools())
    tier_tools = {
        tool.name: tool.inputSchema["properties"]["tier"]
        for tool in tools
        if "tier" in tool.inputSchema["properties"]
    }
    assert {"creek.save", "creek.journal", "creek.upload"} <= tier_tools.keys()
    for name, schema in tier_tools.items():
        assert schema.get("default") is None, (
            f"{name} advertises a default tier: {schema}"
        )


def test_purge_tools_require_auth_token_parameter(vault: Path) -> None:
    """FEAT-012: every ``creek.purge.*`` tool exposes an ``auth_token`` slot."""
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    tools = asyncio.run(server.list_tools())
    purge_tools = [t for t in tools if t.name.startswith("creek.purge.")]
    assert len(purge_tools) == 5
    for tool in purge_tools:
        schema = tool.inputSchema
        assert "auth_token" in schema["properties"], (
            f"{tool.name} missing auth_token in its input schema"
        )


def test_call_tool_state_read_through_mcp(vault: Path) -> None:
    """End-to-end: ``call_tool("creek.state.read")`` returns the report bytes.

    The fixture carries the ``privacy_tier: open`` stamp that
    ``StateReportGenerator.write`` writes since #969. Only the *fixture*
    changed: every assertion below is the one this test has always made. An
    unstamped report now reads as ``intimate`` — ``raw_privacy_tier`` fails
    closed on a missing key, which is an accurate statement about bytes that
    were rendered with no ceiling at all — so leaving the fixture unstamped
    would have quietly turned this end-to-end read-path test into a second copy
    of the refusal test below.
    """
    (vault / "00-Creek-Meta" / "State" / "latest.md").write_text(
        "---\ntype: state-report\nprivacy_tier: open\ntier_ceiling: open\n---\n\n"
        "# Audit\n\nhello\n",
        encoding="utf-8",
    )
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool("creek.state.read", {"privacy_tier_ceiling": "open"}),
    )
    structured = _structured(result)
    assert structured["status"] == "ok"
    assert structured["tool"] == "creek.state.read"
    assert "Audit" in structured["content"]  # type: ignore[operator]


def test_call_tool_state_read_refuses_a_legacy_report_through_mcp(vault: Path) -> None:
    """The #969 fail-closed path is reachable end to end, not just in-process.

    Added alongside the test above rather than replacing its coverage: the
    stamped-``open`` fixture there only means something if an *unstamped* report
    is not also served. Pinning both halves on the real ``call_tool`` boundary
    is what proves the refusal survives MCP's response serialisation — a
    refusal that only exists inside ``state_read_tool`` would be no gate at all
    if the transport layer re-shaped it.
    """
    (vault / "00-Creek-Meta" / "State" / "latest.md").write_text(
        "# Audit\n\nhello\n",
        encoding="utf-8",
    )
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool("creek.state.read", {"privacy_tier_ceiling": "open"}),
    )
    structured = _structured(result)
    assert structured["status"] == "refused"
    assert "hello" not in json.dumps(structured, default=str)


def test_call_tool_state_render_through_mcp(vault: Path) -> None:
    """The render path is reachable via ``call_tool``."""
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool(
            "creek.state.render",
            {"privacy_tier_ceiling": "open"},
        ),
    )
    structured = _structured(result)
    assert structured["status"] == "ok"


def test_call_tool_lint_through_mcp(vault: Path) -> None:
    """The lint path is reachable via ``call_tool`` and returns ``checks``."""
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool("creek.lint", {"privacy_tier_ceiling": "open"}),
    )
    structured = _structured(result)
    assert structured["status"] == "ok"
    assert "checks" in structured


def test_call_tool_mine_through_mcp(vault: Path) -> None:
    """The mine path is reachable via ``call_tool``."""
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool(
            "creek.mine",
            {"privacy_tier_ceiling": "open", "phase": "rising", "limit": 3},
        ),
    )
    structured = _structured(result)
    assert structured["status"] == "ok"


def test_call_tool_draft_through_mcp(vault: Path) -> None:
    """The draft path is reachable via ``call_tool``."""
    server = build_server(
        transport=Transport.STDIO,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    result = asyncio.run(
        server.call_tool(
            "creek.draft",
            {"privacy_tier_ceiling": "open", "phase": "rising"},
        ),
    )
    structured = _structured(result)
    # Empty vault → no seeds; tool returns structured ``empty``.
    assert structured["status"] == "empty"


def test_build_server_falls_back_to_load_config(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an explicit ``vault_path``, the bootstrap reads ``load_config``."""

    class _StubConfig:
        vault_path = vault

    monkeypatch.setattr("creek_mcp.server.load_config", lambda: _StubConfig())
    server = build_server(
        transport=Transport.STDIO, draft_llm_factory=lambda tier: lambda prompt: "x"
    )
    assert server.name == SERVER_NAME


# The two ``_build_draft_llm`` unit tests that used to sit here monkeypatched
# ``creek.classify.llm.LLMClassifier`` with a stub accepting any config, then
# called the untiered ``_build_draft_llm()``. That stub is what hid #958: the
# real ``LLMClassifier`` reads ``.provider`` off the ``LLMRoutingConfig`` it is
# handed and raises ``AttributeError`` on every production call, and the
# router's Intimate-never-cloud gate was never in the path at all. Both
# properties they claimed to pin ("returns a usable callable when the provider
# is available" / "raises a clear RuntimeError when it is not") are asserted
# against the *routed* factory by
# ``test_build_draft_llm_routes_by_tier_then_degrades`` below.


def test_main_invokes_server_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """``main()`` calls ``FastMCP.run(transport='stdio')``."""
    from creek_mcp import server as server_module

    runs: list[tuple[object, ...]] = []

    class _StubServer:
        def run(self, transport: str) -> None:
            runs.append((transport,))

    monkeypatch.setattr(server_module, "build_server", lambda **_kwargs: _StubServer())
    server_module.main([])
    assert runs == [("stdio",)]


def test_main_config_flag_sets_env_var_before_build_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``--config <path>`` sets ``CREEK_CONFIG`` before tools register (INC-008)."""
    from creek.config import CONFIG_PATH_ENV_VAR
    from creek_mcp import server as server_module

    config_file = tmp_path / "vault-config.yaml"
    config_file.write_text("vault_path: /vaults/x\n")
    monkeypatch.delenv(CONFIG_PATH_ENV_VAR, raising=False)

    captured_env: dict[str, str | None] = {}

    class _StubServer:
        def run(self, transport: str) -> None:
            del transport

    def _capture_build(**_kwargs: object) -> _StubServer:
        captured_env[CONFIG_PATH_ENV_VAR] = os.environ.get(CONFIG_PATH_ENV_VAR)
        return _StubServer()

    monkeypatch.setattr(server_module, "build_server", _capture_build)
    server_module.main(["--config", str(config_file)])

    assert captured_env[CONFIG_PATH_ENV_VAR] == str(config_file.resolve())


def test_main_config_flag_missing_file_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--config`` pointing at a missing file exits nonzero with a clear message."""
    from creek_mcp import server as server_module

    missing = tmp_path / "no-such-config.yaml"

    # build_server must not be called when --config is invalid.
    def _explode(**_kwargs: object) -> object:  # pragma: no cover - non-invocation
        msg = "build_server should not run when --config is missing"
        raise AssertionError(msg)

    monkeypatch.setattr(server_module, "build_server", _explode)

    with pytest.raises(SystemExit) as exc_info:
        server_module.main(["--config", str(missing)])

    assert exc_info.value.code != 0
    err = capsys.readouterr().err
    assert "file not found" in err.lower()


def test_main_vault_flag_names_the_vault_to_serve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``--vault`` reaches ``build_server`` as an absolute path.

    An assistant starts the server from a directory of its own choosing, where
    the config's default ``vault_path: .`` points at nothing.
    """
    from creek_mcp import server as server_module

    (tmp_path / "vault" / "00-Creek-Meta").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    served: list[object] = []

    class _StubServer:
        def run(self, transport: str) -> None:
            del transport

    def _capture_build(**kwargs: object) -> _StubServer:
        served.append(kwargs["vault_path"])
        return _StubServer()

    monkeypatch.setattr(server_module, "build_server", _capture_build)
    server_module.main(["--vault", "vault"])
    server_module.main([])

    assert served == [(tmp_path / "vault").resolve(), None]


def test_main_vault_flag_refuses_a_folder_that_is_not_a_vault(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A wrong folder stops the server and is left as it was."""
    from creek_mcp import server as server_module

    monkeypatch.setattr(server_module, "build_server", lambda **_kwargs: pytest.fail())
    with pytest.raises(SystemExit) as exc_info:
        server_module.main(["--vault", str(tmp_path)])

    assert exc_info.value.code == 2
    assert "no Creek vault at" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_main_without_config_flag_leaves_env_var_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting ``--config`` does not modify ``CREEK_CONFIG``."""
    from creek.config import CONFIG_PATH_ENV_VAR
    from creek_mcp import server as server_module

    monkeypatch.delenv(CONFIG_PATH_ENV_VAR, raising=False)

    class _StubServer:
        def run(self, transport: str) -> None:
            del transport

    monkeypatch.setattr(server_module, "build_server", lambda **_kwargs: _StubServer())
    server_module.main([])

    assert CONFIG_PATH_ENV_VAR not in os.environ


def test_build_reflect_llm_factory_routes_then_degrades(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The reflect factory returns a working callable, and raises when no provider.

    Exercises the production INTIMATE-routing seam without a live model: the
    router + provider are stubbed so both the available path (a usable callable)
    and the unavailable path (a clean ``RuntimeError`` the tool turns into a
    refusal) are covered.
    """
    from creek.models import PrivacyTier
    from creek_mcp import server as server_mod

    class _Cfg:
        provider = "ollama"
        model = "m"
        ollama_url = "http://localhost:11434"

    class _Router:
        def resolve(self, stage: str, tier: object) -> _Cfg:
            return _Cfg()

    class _Config:
        model_router = _Router()

    monkeypatch.setattr(
        server_mod,
        "load_vault_config",
        lambda _vault, **_kwargs: _Config(),
    )

    class _Completion:
        text = "reflected"
        stop_reason = "end_turn"

    class _Provider:
        available = True
        calls = 0
        max_tokens: int | None = None

        def complete(
            self, prompt: str, *, max_tokens: int | None = None
        ) -> _Completion:
            self.calls += 1
            self.max_tokens = max_tokens
            return _Completion()

    provider = _Provider()
    monkeypatch.setattr(
        "creek.classify.llm.providers.build_provider",
        lambda cfg: provider,
    )
    factory = server_mod._build_reflect_llm_factory(tmp_path)
    assert factory(PrivacyTier.OPEN, max_tokens=160)("p") == "reflected"
    assert provider.max_tokens == 160

    class _TruncatedCompletion:
        text = '{"notes": ['
        stop_reason = "max_tokens"

    class _TruncatingProvider(_Provider):
        def complete(
            self, prompt: str, *, max_tokens: int | None = None
        ) -> _TruncatedCompletion:
            self.calls += 1
            self.max_tokens = max_tokens
            return _TruncatedCompletion()

    truncating = _TruncatingProvider()
    monkeypatch.setattr(
        "creek.classify.llm.providers.build_provider",
        lambda cfg: truncating,
    )
    with pytest.raises(RuntimeError):
        server_mod._build_reflect_llm_factory(tmp_path)(
            PrivacyTier.OPEN, max_tokens=32
        )("p")
    assert truncating.calls == 1

    class _Unavailable:
        available = False

    monkeypatch.setattr(
        "creek.classify.llm.providers.build_provider",
        lambda cfg: _Unavailable(),
    )
    with pytest.raises(RuntimeError):
        server_mod._build_reflect_llm_factory(tmp_path)(
            PrivacyTier.OPEN, max_tokens=160
        )


# --------------------------------------------------------------------------- #
# Compile LLM: tier-routed production factory (#928) + real wiring (#929)
# --------------------------------------------------------------------------- #


class _CompletionStub:
    """A provider completion exposing the ``.text`` and ``.stop_reason`` fields."""

    def __init__(self, text: str, stop_reason: str = "end_turn") -> None:
        """Store the completion *text* and why the model stopped."""
        self.text = text
        self.stop_reason = stop_reason


class _ProviderSpy:
    """A ``build_provider`` stand-in recording the configs it was handed.

    Doubles as the provider it returns so one object covers construction
    (which resolved config the router produced) and use (which prompts were
    completed). ``available`` mirrors the real provider flag so the
    degraded path can be exercised without a live backend.
    """

    def __init__(
        self,
        *,
        available: bool = True,
        text: str = "{}",
        stop_reason: str = "end_turn",
    ) -> None:
        """Start with empty recordings, the given availability and response."""
        self.configs: list[object] = []
        self.prompts: list[str] = []
        self.max_tokens: list[int | None] = []
        self.available = available
        self.text = text
        self.stop_reason = stop_reason

    def build(self, config: object) -> _ProviderSpy:
        """Record *config* and return this spy as the constructed provider."""
        self.configs.append(config)
        return self

    def complete(
        self, prompt: str, *, max_tokens: int | None = None
    ) -> _CompletionStub:
        """Record *prompt* and its ceiling, and return the canned completion."""
        self.prompts.append(prompt)
        self.max_tokens.append(max_tokens)
        return _CompletionStub(self.text, self.stop_reason)

    @property
    def provider_names(self) -> list[object]:
        """Return the ``provider`` of every recorded config, in call order."""
        return [getattr(config, "provider", None) for config in self.configs]


def _patch_build_provider(monkeypatch: pytest.MonkeyPatch, spy: _ProviderSpy) -> None:
    """Route every ``build_provider`` import path through *spy*.

    The factory is reachable as ``creek.classify.llm.providers.build_provider``
    (the router/reflect import) and via the ``creek.classify.llm`` re-export
    (what :func:`creek.compile.engine.default_llm` imports), so both names are
    patched and the spy records whichever path production actually takes.
    ``creek.author.client`` binds a third copy at import time, which is the one
    the Writing Desk's voice factory calls.
    """
    monkeypatch.setattr("creek.classify.llm.providers.build_provider", spy.build)
    monkeypatch.setattr("creek.classify.llm.build_provider", spy.build)
    monkeypatch.setattr("creek.author.client.build_provider", spy.build)


def _split_routing_config(*_args: object, **_kwargs: object) -> object:
    """Return a config stub whose ``default`` is local and ``generation`` cloud.

    The two stages deliberately disagree so a resolved ``ollama`` proves the
    ``Intimate``-never-cloud redirect ran, while a resolved ``anthropic``
    proves the ``generation`` stage (not the ``default``) was consulted.

    Signature-permissive because it stands in for ``load_vault_config(vault)``
    since #1409 — the builders now resolve against the vault the server was
    built for rather than the process cwd, and the vault argument is
    irrelevant to what these tests assert.
    """
    from creek.classify.llm.router import ModelRouter
    from creek.config import AuthorConfig, DraftConfig, LLMConfig, LLMRoutingConfig

    routing = LLMRoutingConfig(
        default=LLMConfig(provider="ollama"),
        generation=LLMConfig(provider="anthropic"),
    )

    class _Config:
        """Minimal ``CreekConfig`` stand-in exposing the LLM routing surface."""

        llm = routing
        model_router = ModelRouter(routing)
        # ``_build_author_llm`` reads the author block for the legacy
        # ``voice_model`` fallback; the defaults leave the routing above in
        # charge, which is what these assertions are about.
        author = AuthorConfig()
        # ``_build_draft_llm`` reads the draft block for its output ceiling.
        draft = DraftConfig()

    return _Config()


def _write_open_fragment(vault: Path, frag_id: str) -> None:
    """Write one ``open``-tier fragment under ``01-Fragments/Notes``."""
    metadata = {
        "type": "fragment",
        "id": frag_id,
        "title": f"Title {frag_id}",
        "created": datetime(2026, 5, 1, tzinfo=UTC).isoformat(),
        "ingested": datetime(2026, 5, 1, tzinfo=UTC).isoformat(),
        "source": {"platform": "journal", "author": "self"},
        "frequency": {"primary": "F1", "secondary": []},
        "privacy_tier": "open",
        "eddies": [],
    }
    target = vault / "01-Fragments" / "Notes" / f"{frag_id}.md"
    target.write_text(
        frontmatter.dumps(frontmatter.Post(content="Body text.", **metadata)),
        encoding="utf-8",
    )


def test_build_compile_llm_routes_by_tier_then_degrades(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The compile factory is tier-keyed and honours the router (#928/#929).

    Mirrors :func:`test_build_reflect_llm_factory_routes_then_degrades`, but
    against a *real* :class:`~creek.classify.llm.router.ModelRouter` so the
    ``Intimate``-never-cloud redirect under test is the production one and
    not a stub's opinion.

    Three properties, each of which the pre-fix ``_build_compile_llm``
    violates: it takes no tier at all, it builds straight from
    ``load_config().llm`` (never touching the router), and it imports a name
    (``creek.compile.engine._default_llm``) that does not exist — so every
    production ``creek.compile`` call raises ``ImportError``.
    """
    from creek.models import PrivacyTier
    from creek_mcp import server as server_mod

    monkeypatch.setattr(server_mod, "load_vault_config", _split_routing_config)
    spy = _ProviderSpy(text="compiled")
    _patch_build_provider(monkeypatch, spy)

    # INTIMATE: the cloud ``generation`` stage is redirected to local default.
    compile_intimate = server_mod._build_compile_llm(tmp_path, PrivacyTier.INTIMATE)
    assert compile_intimate("p") == "compiled"
    assert spy.provider_names == ["ollama"]

    # OPEN: no redirect, and the ``generation`` stage (not ``default``) wins.
    assert server_mod._build_compile_llm(tmp_path, PrivacyTier.OPEN)("p") == "compiled"
    assert spy.provider_names == ["ollama", "anthropic"]
    assert spy.prompts == ["p", "p"]

    unavailable = _ProviderSpy(available=False)
    _patch_build_provider(monkeypatch, unavailable)
    with pytest.raises(RuntimeError) as excinfo:
        server_mod._build_compile_llm(tmp_path, PrivacyTier.OPEN)
    assert "unavailable" in str(excinfo.value).lower()


def test_build_author_llm_routes_the_voice_role_through_the_router(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The production author factory obeys the same chokepoint as its siblings.

    ``_build_author_llm`` is the seam #1254 extracted out of ``author_tool`` so
    ``build_server`` could be handed a different one. Extracting it must not
    quietly change what production does, so the same two-arm assertion the
    draft and compile factories carry is made here: an ``Intimate`` run is
    redirected onto the local ``default`` model, and an ``Open`` run resolves
    the cloud ``generation`` stage.

    The third arm has no sibling. Where draft and compile raise on an
    unavailable provider, the desk *degrades*: the factory answers ``None`` and
    the voice node renders deterministically. That is the fallback #460/#649/
    #658 hid behind, so it is asserted rather than assumed.
    """
    from creek.models import PrivacyTier
    from creek_mcp import server as server_mod

    monkeypatch.setattr(server_mod, "load_vault_config", _split_routing_config)
    spy = _ProviderSpy()
    _patch_build_provider(monkeypatch, spy)

    assert server_mod._build_author_llm(tmp_path, PrivacyTier.INTIMATE) is not None
    assert spy.provider_names == ["ollama"]

    assert server_mod._build_author_llm(tmp_path, PrivacyTier.OPEN) is not None
    assert spy.provider_names == ["ollama", "anthropic"]

    _patch_build_provider(monkeypatch, _ProviderSpy(available=False))
    assert server_mod._build_author_llm(tmp_path, None) is None


def test_build_server_wires_the_production_author_llm_factory(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``creek.author`` reaches the production factory with none injected (#1254).

    #958's lesson applied to the seam that closes #1254: every other test of
    this verb now injects ``author_llm_factory``, and an injected factory is
    exactly what lets a production builder rot while the suite stays green. So
    the injection point is deliberately left empty and the recording stand-in
    is installed one level down, on the module attribute ``build_server``
    resolves — proving the fallback is wired, not merely written.

    The stand-in answers ``None`` (the "no provider" reply), because what is
    under test is that the factory is *reached*; what it resolves to is the
    subject of the router test above.
    """
    from creek_mcp import server as server_mod

    reached: list[object] = []

    def _recording(_vault: Path, tier: object, **_scope: object) -> None:
        """Record the tier the desk asked for and decline to voice.

        Takes the vault ``build_server`` binds with ``functools.partial`` since
        #1409, and the call's request key and route recorder since #1967, so
        the stand-in has the production signature.
        """
        reached.append(tier)
        return None

    monkeypatch.setattr(server_mod, "_build_author_llm", _recording)

    server = build_server(transport=Transport.STDIO, vault_path=vault)
    result = _structured(asyncio.run(server.call_tool("creek.author", {"query": "q"})))

    assert result["status"] == "ok", result
    assert reached, (
        "creek.author never called the production voice factory — the verb is "
        "wired to whatever build_server was handed and nothing else."
    )


def test_build_server_wires_the_production_compile_llm_factory(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``creek.compile`` works with no ``compile_llm_factory`` injected (#929).

    This is the test that would have caught #929. Every existing compile
    test injects ``compile_llm_factory``, which is exactly what hid a
    production factory that raises ``ImportError`` on its first line — the
    registered tool was never once exercised against the code path real
    clients take.

    So the injection point is deliberately left empty: ``build_server`` must
    fall back to its own factory, and the tool must complete end to end
    through the registered FastMCP handler.
    """
    from creek_mcp import server as server_mod

    _write_open_fragment(vault, "frag-open")
    monkeypatch.setattr(server_mod, "load_vault_config", _split_routing_config)
    spy = _ProviderSpy()
    _patch_build_provider(monkeypatch, spy)

    server = build_server(transport=Transport.STDIO, vault_path=vault)
    result = asyncio.run(
        server.call_tool(
            "creek.compile",
            {
                "fragment_ids": ["frag-open"],
                "target_kind": "thread",
                "target_id": "thread-x",
                "target_title": "Thread X",
                "privacy_tier_ceiling": "open",
            },
        ),
    )

    structured = _structured(result)
    assert structured["status"] == "ok"
    assert structured["compiled_path"] == "02-Threads/Active/thread-x.md"
    assert (vault / "02-Threads" / "Active" / "thread-x.md").exists()
    # An ``open`` ceiling over ``open`` sources routes to the cloud
    # ``generation`` stage — the router ran, and did not over-restrict.
    assert spy.provider_names == ["anthropic"]


# --------------------------------------------------------------------------- #
# Draft LLM: tier-routed production factory + real wiring (#958)
# --------------------------------------------------------------------------- #


def _open_source_seed(frag_id: str) -> object:
    """Return an ``IdeaSeed`` whose single source fragment is *frag_id*."""
    from creek.generate.mining import IdeaSeed, MiningStrategy

    return IdeaSeed(
        strategy=MiningStrategy.THREAD_TERMINUS,
        title="Wired seed",
        source_fragments=(frag_id,),
        threads=(),
        eddies=(),
        frequency_affinity=(),
        brief_description="brief",
        score=0.5,
    )


def _patch_draft_miner(monkeypatch: pytest.MonkeyPatch, seed: object) -> None:
    """Force ``draft_tool``'s ``IdeaMiner`` to surface exactly *seed*.

    A bare fixture vault legitimately mines zero seeds, which would let
    ``creek.draft`` answer ``status="empty"`` before the LLM factory is ever
    consulted — and a provider assertion would then pass vacuously.
    """
    monkeypatch.setattr(
        "creek_mcp.tools.draft.IdeaMiner",
        lambda **kwargs: type(
            "_Miner",
            (),
            {"mine_all": lambda self, vault_path, *, current_phase: [seed]},
        )(),
    )


def test_build_draft_llm_routes_by_tier_then_degrades(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The draft factory is tier-keyed and honours the router (#958).

    Mirrors :func:`test_build_compile_llm_routes_by_tier_then_degrades`
    against a *real* :class:`~creek.classify.llm.router.ModelRouter`, so the
    ``Intimate``-never-cloud redirect under test is the production one and
    not a stub's opinion.

    Three properties, each of which the pre-fix ``_build_draft_llm``
    violates: it takes no tier at all, it builds straight from
    ``load_config().llm`` (never touching the router or ``build_provider``),
    and it hands that ``LLMRoutingConfig`` to ``LLMClassifier``, which reads
    ``.provider`` off it — so every production ``creek.draft`` call raises
    ``AttributeError: 'LLMRoutingConfig' object has no attribute 'provider'``
    and the tool is dead by accident rather than routed by design.
    """
    from creek.models import PrivacyTier
    from creek_mcp import server as server_mod

    monkeypatch.setattr(server_mod, "load_vault_config", _split_routing_config)
    spy = _ProviderSpy(text="drafted")
    _patch_build_provider(monkeypatch, spy)

    # INTIMATE: the cloud ``generation`` stage is redirected to local default.
    draft = server_mod._build_draft_llm(tmp_path, PrivacyTier.INTIMATE)
    assert draft("p").text == "drafted"
    assert spy.provider_names == ["ollama"]

    # OPEN: no redirect, and the ``generation`` stage (not ``default``) wins.
    assert server_mod._build_draft_llm(tmp_path, PrivacyTier.OPEN)("p").text == (
        "drafted"
    )
    assert spy.provider_names == ["ollama", "anthropic"]
    assert spy.prompts == ["p", "p"]

    unavailable = _ProviderSpy(available=False)
    _patch_build_provider(monkeypatch, unavailable)
    with pytest.raises(RuntimeError) as excinfo:
        server_mod._build_draft_llm(tmp_path, PrivacyTier.OPEN)
    assert "unavailable" in str(excinfo.value).lower()


def test_build_server_wires_the_production_draft_llm_factory(
    vault: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``creek.draft`` works with no ``draft_llm_factory`` injected (#958).

    This is the test that would have caught #958. Every other server test
    injects ``draft_llm_factory``, which is exactly what hid a production
    factory that raises ``AttributeError`` on its ``LLMClassifier(config.llm)``
    line — the registered tool was never once exercised against the code path
    real clients take. So the injection point is deliberately left empty:
    ``build_server`` must fall back to its own factory, that factory must go
    through :class:`~creek.classify.llm.router.ModelRouter`, and the tool must
    complete end to end through the registered FastMCP handler.

    The miner and the generator are stubbed so the call is *guaranteed* to
    reach the factory. Without that, a bare fixture vault answers
    ``status="empty"`` (no seeds) or a ``refused`` envelope from the generator
    scaffolding, the factory is never invoked, and every provider assertion
    below would hold vacuously while the production path stayed dead.
    """
    from creek.generate.drafts import Draft, DraftLLMResponse
    from creek_mcp import server as server_mod

    _write_open_fragment(vault, "frag-open")
    _patch_draft_miner(monkeypatch, _open_source_seed("frag-open"))
    monkeypatch.setattr(server_mod, "load_vault_config", _split_routing_config)
    spy = _ProviderSpy(text="drafted body")
    _patch_build_provider(monkeypatch, spy)

    recorded: list[Callable[[str], DraftLLMResponse]] = []

    class _RecordingGenerator:
        """A ``DraftGenerator`` stand-in recording the llm it was built with."""

        def __init__(
            self, *, llm: Callable[[str], DraftLLMResponse], **kwargs: object
        ) -> None:
            """Record *llm*; the remaining generator options are irrelevant."""
            del kwargs
            self._llm = llm
            recorded.append(llm)

        def generate_draft(self, idea: object, *, vault_path: Path) -> Draft:
            """Call the recorded llm once and return a minimal draft."""
            del idea, vault_path
            self._llm("draft prompt")
            return Draft(
                title="Wired seed",
                body="drafted body",
                idea_strategy="thread_terminus",
                source_fragments=("frag-open",),
                threads=(),
                eddies=(),
                skill_stack=(),
                prompt="draft prompt",
                generated_date=datetime(2026, 5, 11, tzinfo=UTC),
            )

        def save_draft(
            self,
            draft: Draft,
            vault_path: Path,
            *,
            inference_source: str | None = None,
            privacy_tier: object = None,
        ) -> Path:
            """Persist a placeholder file so the tool can report its path."""
            del draft
            target = vault_path / "07-Voice" / "Drafts" / "2026-05-11-wired.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("body", encoding="utf-8")
            return target

    monkeypatch.setattr("creek_mcp.tools.draft.DraftGenerator", _RecordingGenerator)

    server = build_server(transport=Transport.STDIO, vault_path=vault)
    result = asyncio.run(
        server.call_tool(
            "creek.draft",
            {"privacy_tier_ceiling": "open", "phase": "unclassified", "index": 0},
        ),
    )

    structured = _structured(result)
    assert structured["status"] == "ok"
    assert structured["draft_path"] == "07-Voice/Drafts/2026-05-11-wired.md"
    # An ``open`` ceiling over ``open`` sources routes to the cloud
    # ``generation`` stage — the router ran, and did not over-restrict.
    assert spy.provider_names == ["anthropic"]
    # ...and the callable the generator was handed is the routed provider's,
    # not some other object that merely happens to be callable.
    assert spy.prompts == ["draft prompt"]
    assert len(recorded) == 1
    assert recorded[0]("second prompt").text == "drafted body"
    assert spy.prompts == ["draft prompt", "second prompt"]


# --------------------------------------------------------------------------- #
# Elevated-token minimum-length floor at startup (#907)
# --------------------------------------------------------------------------- #


def test_main_rejects_short_elevated_token_on_stdio(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sub-minimum elevated token aborts stdio startup before any tool exists.

    ``CREEK_MCP_ELEVATED_TOKEN`` guards irreversible ``creek.purge.*``
    calls, so a guessable value must be a loud startup failure — not a
    quietly weak gate. Stubbing ``build_server`` with an exploding
    callable proves the refusal happens *before* the purge tools are
    ever registered or reachable.
    """
    from creek_mcp import server as server_module

    monkeypatch.setenv(ELEVATED_TOKEN_ENV, _WEAK_ELEVATED_TOKEN)
    monkeypatch.delenv(CONSUMER_TOKENS_ENV, raising=False)

    def _explode(**_kwargs: object) -> object:  # pragma: no cover - non-invocation
        msg = "build_server must not run with a weak elevated token"
        raise AssertionError(msg)

    monkeypatch.setattr(server_module, "build_server", _explode)

    with pytest.raises(SystemExit) as excinfo:
        server_module.main([])

    assert excinfo.value.code == 2  # argparse parser.error convention
    err = capsys.readouterr().err
    assert ELEVATED_TOKEN_ENV in err  # the offending setting is named
    assert "11" in err  # the observed length
    assert "32" in err  # the enforced minimum
    assert "secrets.token_urlsafe(32)" in err  # the rotation recipe
    assert _WEAK_ELEVATED_TOKEN not in err  # NEVER echo the token value


def test_main_rejects_short_elevated_token_on_network_transport(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The elevated-token check runs before the transport branch, so network too.

    Consumer tokens are valid here; only the elevated token is weak. The
    *elevated* message must be what surfaces, proving the check precedes
    the network branch rather than riding along inside it.
    """
    from creek_mcp import server as server_module

    monkeypatch.setenv(ELEVATED_TOKEN_ENV, _WEAK_ELEVATED_TOKEN)
    monkeypatch.setenv(CONSUMER_TOKENS_ENV, f"adepthood={_STRONG_CONSUMER_TOKEN}")

    def _explode(**_kwargs: object) -> object:  # pragma: no cover - non-invocation
        msg = "build_server must not run with a weak elevated token"
        raise AssertionError(msg)

    def _no_serve(server: object, args: object) -> None:  # pragma: no cover
        msg = "_serve_network must not run with a weak elevated token"
        raise AssertionError(msg)

    monkeypatch.setattr(server_module, "build_server", _explode)
    monkeypatch.setattr(server_module, "_serve_network", _no_serve)

    with pytest.raises(SystemExit) as excinfo:
        server_module.main(["--transport", "network", "--host", "127.0.0.1"])

    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert ELEVATED_TOKEN_ENV in err  # the elevated complaint, not the consumer one
    assert "adepthood" not in err  # the consumer token is fine; not the subject
    assert "32" in err  # the enforced minimum
    assert "secrets.token_urlsafe(32)" in err  # the rotation recipe
    assert _WEAK_ELEVATED_TOKEN not in err  # NEVER echo the token value


def test_main_starts_with_compliant_elevated_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token of exactly 32 chars sits on the floor and startup proceeds."""
    from creek_mcp import server as server_module

    monkeypatch.setenv(ELEVATED_TOKEN_ENV, _BOUNDARY_ELEVATED_TOKEN)
    monkeypatch.delenv(CONSUMER_TOKENS_ENV, raising=False)

    runs: list[str] = []

    class _StubServer:
        def run(self, transport: str) -> None:
            runs.append(transport)

    monkeypatch.setattr(server_module, "build_server", lambda **_kwargs: _StubServer())
    server_module.main([])

    assert runs == ["stdio"]


def test_main_starts_when_elevated_token_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absent elevated token is the supported 'purge disabled' posture.

    No token configured means every ``creek.purge.*`` call already fails
    closed in :func:`creek_mcp.auth.is_elevated`; refusing to boot would
    break every operator who never wanted purge enabled.
    """
    from creek_mcp import server as server_module

    monkeypatch.delenv(ELEVATED_TOKEN_ENV, raising=False)
    monkeypatch.delenv(CONSUMER_TOKENS_ENV, raising=False)

    runs: list[str] = []

    class _StubServer:
        def run(self, transport: str) -> None:
            runs.append(transport)

    monkeypatch.setattr(server_module, "build_server", lambda **_kwargs: _StubServer())
    server_module.main([])

    assert runs == ["stdio"]


def test_main_treats_empty_elevated_token_as_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty elevated token is 'unset', not 'zero chars, too short'."""
    from creek_mcp import server as server_module

    monkeypatch.setenv(ELEVATED_TOKEN_ENV, "")
    monkeypatch.delenv(CONSUMER_TOKENS_ENV, raising=False)

    runs: list[str] = []

    class _StubServer:
        def run(self, transport: str) -> None:
            runs.append(transport)

    monkeypatch.setattr(server_module, "build_server", lambda **_kwargs: _StubServer())
    server_module.main([])

    assert runs == ["stdio"]


# --------------------------------------------------------------------------- #
# Rotation-window startup notice (#895)
#
# A consumer may hold several currently-valid tokens so a secret can be rotated
# without a hard cutover. That window has to be *closed* again, and an operator
# who cannot see it is open will not close it — so network startup announces it.
#
# **On stderr, never stdout.** stdout on this entry point belongs to the stdio
# transport's JSON-RPC framing, and the sibling ``creek-tools-api`` prints its
# OpenAPI document there; an operator notice on stdout corrupts one and breaks
# every pipe consuming the other.
# --------------------------------------------------------------------------- #

# 43 chars each. Low-entropy test literals, not real credentials.
_ROTATION_TOKEN_A = "server-test-rotation-" + "c" * 22
_ROTATION_TOKEN_B = "server-test-rotation-" + "d" * 22


class _StubNetworkServer:
    """Socket-free stand-in for the built network server.

    ``main`` stamps ``settings.host``/``settings.port`` onto whatever
    ``build_server`` returns, so the stub only has to carry those.
    """

    def __init__(self) -> None:
        """Start with mutable settings and nothing bound."""
        self.settings = SimpleNamespace(host=None, port=None)


def _stub_network_startup(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Route the network branch away from sockets; return the served-server log.

    Mirrors ``_stub_build_server`` in ``tests/test_mcp_remote.py``: a guard that
    fails to fire then shows up as an unexpected entry in the log rather than as
    a real bind that hangs the run.

    Args:
        monkeypatch: The active monkeypatch fixture.

    Returns:
        A list that records each server handed to ``_serve_network``.
    """
    from creek_mcp import server as server_module

    served: list[object] = []
    monkeypatch.setattr(
        server_module, "build_server", lambda **_kwargs: _StubNetworkServer()
    )
    monkeypatch.setattr(
        server_module, "_serve_network", lambda server, _args: served.append(server)
    )
    return served


def test_network_startup_announces_an_open_rotation_window_on_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A consumer holding two tokens is announced — by name and count, on stderr.

    The notice is compared against the verifier's own ``rotation_notice()`` for
    the same configuration, so ``main`` is pinned to *emit the shared message*
    rather than to a second wording that could drift from it.
    """
    from creek_mcp import server as server_module

    raw = f"adepthood={_ROTATION_TOKEN_A},{_ROTATION_TOKEN_B}"
    monkeypatch.delenv(ELEVATED_TOKEN_ENV, raising=False)
    monkeypatch.setenv(CONSUMER_TOKENS_ENV, raw)
    served = _stub_network_startup(monkeypatch)

    server_module.main(["--transport", "network", "--host", "127.0.0.1"])

    captured = capsys.readouterr()
    assert len(served) == 1  # it announced and then served, not instead of serving
    expected = ConsumerTokenVerifier(
        load_consumer_tokens({CONSUMER_TOKENS_ENV: raw})
    ).rotation_notice()
    assert expected is not None
    assert expected in captured.err
    assert "adepthood" in captured.err  # the consumer mid-rotation is named
    assert "2" in captured.err  # ...with its token count
    assert _ROTATION_TOKEN_A not in captured.err  # NEVER echo a token value
    assert _ROTATION_TOKEN_B not in captured.err
    assert captured.out == ""  # stdout belongs to JSON-RPC, not to notices


def test_network_startup_is_silent_when_no_rotation_window_is_open(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One gated token per consumer is the steady state, and it says nothing.

    A notice on every start is a notice operators stop reading, at which point
    the one that matters goes unread too. Since #1964 the steady state also
    carries a grant suffix: a consumer without one is *ungated* and is named
    at startup until it is gated, which ``tests/test_mcp_tool_grants.py`` pins.
    """
    from creek_mcp import server as server_module

    monkeypatch.delenv(ELEVATED_TOKEN_ENV, raising=False)
    monkeypatch.setenv(
        CONSUMER_TOKENS_ENV,
        f"adepthood={_STRONG_CONSUMER_TOKEN}@vault:read+vault:desk+vault:journal",
    )
    served = _stub_network_startup(monkeypatch)

    server_module.main(["--transport", "network", "--host", "127.0.0.1"])

    captured = capsys.readouterr()
    assert len(served) == 1
    assert captured.err == ""
    assert captured.out == ""


# --------------------------------------------------------------------------- #
# #1583 — the handshake reports the channel the server is actually on
# --------------------------------------------------------------------------- #


def test_build_server_requires_the_transport_to_be_stated() -> None:
    """``build_server`` will not guess which channel it is being served on.

    No default, keyword-only. The value reaches ``creek.handshake``, which for
    two releases answered from a module-level ``"stdio"`` literal — so a
    defaulted parameter here would let the next adapter reintroduce #1583 simply
    by not mentioning it, the same fail-closed reasoning that gives
    :class:`~creek_mcp.policy.CallerIdentity` no default for ``is_remote``.
    """
    parameter = inspect.signature(build_server).parameters["transport"]
    assert parameter.default is inspect.Parameter.empty
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError, match="transport"):
        build_server()  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("transport", "expected"),
    [(Transport.STDIO, "stdio"), (Transport.NETWORK, "network")],
)
def test_the_registered_handshake_reports_the_servers_own_transport(
    vault: Path, transport: Transport, expected: str
) -> None:
    """End-to-end through the registered tool, both directions (#1583).

    Driven through ``server.call_tool`` rather than ``handshake_tool`` directly,
    because the registration closure is the seam that used to drop the answer:
    the tool knew nothing about the channel and the server never told it. Both
    directions are pinned so a fix that swapped one literal for the other fails.

    Args:
        vault: A scaffolded vault to negotiate against.
        transport: The channel the server is built on.
        expected: The wire value a consumer must read back.
    """
    server = build_server(
        transport=transport,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    structured = _structured(
        asyncio.run(
            server.call_tool("creek.handshake", {"privacy_tier_ceiling": "open"}),
        )
    )
    assert structured["transport"] == expected


def test_a_network_server_never_advertises_a_ceiling_it_would_refuse(
    vault: Path,
) -> None:
    """``tier_model.ceilings`` over the network is the remote cap, not the enum.

    The higher-stakes half of the same defect: ``_BoundedFastMCP.call_tool``
    refuses ``intimate`` and ``all`` from a remote caller before dispatch, while
    the handshake was telling that caller it could request all four.

    Args:
        vault: A scaffolded vault to negotiate against.
    """
    server = build_server(
        transport=Transport.NETWORK,
        vault_path=vault,
        draft_llm_factory=lambda tier: lambda prompt: "ignored",
    )
    structured = _structured(
        asyncio.run(
            server.call_tool("creek.handshake", {"privacy_tier_ceiling": "open"}),
        )
    )
    tier_model = structured["tier_model"]
    assert isinstance(tier_model, dict)
    assert set(tier_model["ceilings"]) == {
        ceiling.value for ceiling in REMOTE_ADMITTED_CEILINGS
    }


def test_build_server_refuses_a_token_verifier_on_a_local_transport(
    vault: Path,
) -> None:
    """The two assertions may not disagree: an authenticated stdio server is refused.

    ``transport`` and ``token_verifier`` are supplied separately, so nothing but
    this guard stops a caller stating ``stdio`` while wiring up the network
    verifier — at which point the handshake truthfully reports the lie it was
    told. Refused at build time rather than served.

    Args:
        vault: A scaffolded vault; never reached, the guard fires first.
    """
    with pytest.raises(ValueError, match="network"):
        build_server(
            transport=Transport.STDIO,
            vault_path=vault,
            token_verifier=ConsumerTokenVerifier({"adepthood": ("secret123abc",)}),
        )


@pytest.mark.parametrize(
    ("argv", "expected"),
    [([], Transport.STDIO), (["--transport", "stdio"], Transport.STDIO)],
)
def test_main_hands_build_server_the_transport_it_dispatched_on(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], expected: Transport
) -> None:
    """AC1: the reported channel comes from the value ``main`` branches on.

    ``main`` chooses the branch from ``args.transport`` and now passes that same
    object to ``build_server``. Capturing the kwarg is what pins "one source":
    a fix that re-derived the answer from, say, ``token_verifier is not None``
    would create a second place the truth is written down, which is the failure
    #1583 is about.

    Args:
        monkeypatch: Routes ``build_server`` to a capture and clears the env.
        argv: The operator's command line.
        expected: The transport that must reach ``build_server``.
    """
    from creek_mcp import server as server_module

    monkeypatch.delenv(ELEVATED_TOKEN_ENV, raising=False)
    monkeypatch.delenv(CONSUMER_TOKENS_ENV, raising=False)
    captured: list[object] = []

    class _StubServer:
        def run(self, transport: str) -> None:
            del transport

    def _capture(**kwargs: object) -> _StubServer:
        captured.append(kwargs["transport"])
        return _StubServer()

    monkeypatch.setattr(server_module, "build_server", _capture)
    server_module.main(argv)

    assert captured == [expected]


def test_main_hands_build_server_the_network_transport_it_dispatched_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The network branch reaches ``build_server`` with ``network``, not a default.

    Split from the stdio cases because the branch has its own preconditions —
    consumer tokens and a loopback bind — and because this is the direction the
    defect was actually visible in.

    Args:
        monkeypatch: Supplies consumer tokens and routes the branch off sockets.
    """
    from creek_mcp import server as server_module

    monkeypatch.delenv(ELEVATED_TOKEN_ENV, raising=False)
    monkeypatch.setenv(CONSUMER_TOKENS_ENV, f"adepthood={_STRONG_CONSUMER_TOKEN}")
    captured: list[object] = []

    def _capture(**kwargs: object) -> _StubNetworkServer:
        captured.append(kwargs["transport"])
        return _StubNetworkServer()

    monkeypatch.setattr(server_module, "build_server", _capture)
    monkeypatch.setattr(server_module, "_serve_network", lambda _server, _args: None)
    server_module.main(["--transport", "network", "--host", "127.0.0.1"])

    assert captured == [Transport.NETWORK]


def test_build_draft_llm_sends_an_essay_ceiling_and_reports_truncation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An MCP draft gets the essay ceiling and keeps the provider's stop reason.

    Before this, ``_build_draft_llm`` called ``provider.complete(prompt)`` with
    no ``max_tokens`` — the provider's 1024-token default, about 750 words — and
    returned only ``.text``, so every ``creek.draft`` essay stopped mid-sentence
    while its frontmatter said ``truncated: false``.
    """
    from creek.generate.drafts import DEFAULT_DRAFT_MAX_TOKENS
    from creek.models import PrivacyTier
    from creek_mcp import server as server_mod

    monkeypatch.setattr(server_mod, "load_vault_config", _split_routing_config)
    spy = _ProviderSpy(text="cut off mid", stop_reason="max_tokens")
    _patch_build_provider(monkeypatch, spy)

    response = server_mod._build_draft_llm(tmp_path, PrivacyTier.OPEN)("p")

    assert spy.max_tokens == [DEFAULT_DRAFT_MAX_TOKENS]
    assert DEFAULT_DRAFT_MAX_TOKENS == 4096
    assert response.text == "cut off mid"
    assert response.stop_reason == "max_tokens"
