"""One whole-vault pass at a time for a remote MCP caller (#1606).

Owner decision, 2026-12-24: a remote agent may start a ``creek.classify`` or
``creek.link`` pass, but only one at a time. While one is running, another is
refused with one fixed reason. The rule holds on the network transport only.

The concurrency tests hold a stand-in tool body open with events, so no test
depends on timing; the one timeout is a safety bound a correct run never meets.
The content tests run the real tools over a vault holding an intimate fragment.
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import TYPE_CHECKING, Any, Final

import anyio
import pytest

from creek.link import embeddings as embeddings_module
from creek.surface_modes import LINK_METHODS
from creek_mcp import server as server_module
from creek_mcp.audit import AUDIT_OUTCOME_REFUSED, MCP_AUDIT_RELPATH
from creek_mcp.httpapi.job_runtime import JobRuntime
from creek_mcp.policy import VAULT_PASS_RUNNING_REASON, WHOLE_VAULT_PASS_TOOLS
from creek_mcp.server import Transport, build_server
from tests.canned_model import (
    CannedProvider,
    install_canned_namer,
    install_canned_provider,
)
from tests.generate.fake_vectors import word_vector
from tests.helpers import write_raw_fragment_file
from tests.v1_api_support import seed_vault

if TYPE_CHECKING:
    from pathlib import Path

    from mcp.server.fastmcp import FastMCP

_EVENT_WAIT_SECONDS: Final[float] = 10.0
"""Upper bound on an event wait; a correct run never comes near it."""

_BODIES: Final[dict[str, str]] = {
    "creek.classify": "classify_tool",
    "creek.link": "link_tool",
}
"""Each gated tool and the name its body is bound to in the server module."""

_ID: Final[str] = "frag-heldclose1606"
_TITLE: Final[str] = "Marigold confession"
_BODY: Final[str] = "marigold secret kept from everyone #heldclosetag"
_PRIVATE: Final[tuple[str, ...]] = (_ID, "arigold", "eldclose", "01-Fragments", ".md")
"""What no answer may hold: the id, the title, the body, the tag and the path."""


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded, empty vault."""
    return seed_vault(tmp_path / "vault")


class _HeldBody:
    """A tool body that says it started, then holds until released."""

    def __init__(self) -> None:
        """Start unreleased, with no calls."""
        self._started = threading.Semaphore(0)
        self.release = threading.Event()
        self.calls = 0

    def wait_started(self) -> bool:
        """Wait for one more call to start; ``False`` when none did in time."""
        return self._started.acquire(timeout=_EVENT_WAIT_SECONDS)

    def __call__(self, **_kwargs: Any) -> dict[str, Any]:
        """Count the call, signal the start, hold, then answer."""
        self.calls += 1
        self._started.release()
        assert self.release.wait(timeout=_EVENT_WAIT_SECONDS)
        return {"status": "ok"}


def _structured(result: Any) -> dict[str, Any]:
    """Return a tool answer's structured dict."""
    answer = result[1] if isinstance(result, tuple) else result
    assert isinstance(answer, dict)
    return answer


async def _refused_during(
    server: FastMCP, body: _HeldBody, first: str, second: str
) -> dict[str, Any]:
    """Return *second*'s answer, given while *first* is still running."""
    running = asyncio.create_task(server.call_tool(first, {}))
    assert await asyncio.to_thread(body.wait_started)
    try:
        return _structured(await server.call_tool(second, {}))
    finally:
        body.release.set()
        await running


def _hold_both(monkeypatch: pytest.MonkeyPatch) -> _HeldBody:
    """Replace both gated tools' bodies with one held body."""
    body = _HeldBody()
    for name in _BODIES.values():
        monkeypatch.setattr(server_module, name, body)
    return body


def test_the_gated_tools_are_the_two_whole_vault_passes() -> None:
    """Classify and link, and nothing else, take the one slot."""
    assert frozenset(_BODIES) == WHOLE_VAULT_PASS_TOOLS


@pytest.mark.parametrize("second", sorted(_BODIES))
@pytest.mark.parametrize("first", sorted(_BODIES))
def test_a_remote_pass_is_refused_while_one_is_running(
    vault: Path, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    """The second call never reaches a tool body, and the refusal is audited."""
    body = _hold_both(monkeypatch)
    server = build_server(transport=Transport.NETWORK, vault_path=vault)

    answer = asyncio.run(_refused_during(server, body, first, second))

    assert answer == {
        "status": "refused",
        "tool": second,
        "tier_ceiling": "open",
        "reason": VAULT_PASS_RUNNING_REASON,
    }
    assert body.calls == 1
    entries = (vault / MCP_AUDIT_RELPATH).read_text("utf-8").splitlines()
    assert [json.loads(line)["outcome"] for line in entries] == [AUDIT_OUTCOME_REFUSED]


def test_other_tools_run_while_a_remote_pass_is_running(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slot belongs to the two passes; a read is never refused for it."""
    body = _hold_both(monkeypatch)
    server = build_server(transport=Transport.NETWORK, vault_path=vault)

    async def _scenario() -> dict[str, Any]:
        running = asyncio.create_task(server.call_tool("creek.link", {}))
        assert await asyncio.to_thread(body.wait_started)
        try:
            return _structured(await server.call_tool("creek.wheel", {}))
        finally:
            body.release.set()
            await running

    assert asyncio.run(_scenario())["status"] == "ok"


def test_stdio_is_not_limited(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner's own local server admits a second pass, as before."""
    body = _hold_both(monkeypatch)
    server = build_server(transport=Transport.STDIO, vault_path=vault)

    async def _scenario() -> list[Any]:
        calls = [asyncio.create_task(server.call_tool(name, {})) for name in _BODIES]
        started = [await asyncio.to_thread(body.wait_started) for _call in calls]
        body.release.set()
        await asyncio.gather(*calls)
        return started

    assert asyncio.run(_scenario()) == [True, True]


@pytest.mark.parametrize(
    "arguments", [{}, {"force": "not a flag"}], ids=["body-raises", "bad-argument"]
)
def test_a_failed_pass_frees_the_slot(
    vault: Path, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    """A pass that ends in an error never leaves the vault reading busy."""

    def _raise(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("the pass broke")

    monkeypatch.setattr(server_module, "classify_tool", _raise)
    monkeypatch.setattr(server_module, "link_tool", lambda **_kwargs: {"status": "ok"})
    server = build_server(transport=Transport.NETWORK, vault_path=vault)

    async def _scenario() -> dict[str, Any]:
        with pytest.raises(Exception, match=r"creek\.classify"):
            await server.call_tool("creek.classify", arguments)
        return _structured(await server.call_tool("creek.link", {}))

    assert asyncio.run(_scenario()) == {"status": "ok"}


def test_a_cancelled_call_holds_the_slot_until_its_body_ends(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool body is never abandoned, so neither is the slot it runs under."""
    body = _hold_both(monkeypatch)
    runtime = JobRuntime()
    server = build_server(
        transport=Transport.NETWORK, vault_path=vault, job_runtime=runtime
    )

    async def _scenario() -> tuple[bool, bool]:
        async with anyio.create_task_group() as group:
            group.start_soon(server.call_tool, "creek.classify", {})
            assert await asyncio.to_thread(body.wait_started)
            group.cancel_scope.cancel()
            held = runtime.agent_pass_running
            body.release.set()
        return held, runtime.agent_pass_running

    assert asyncio.run(_scenario()) == (True, False)


@pytest.mark.parametrize(
    ("vault_pass", "status"), [(True, "refused"), (False, "ok")], ids=["pass", "draft"]
)
def test_a_running_v1_pass_counts_and_a_composition_does_not(
    vault: Path, monkeypatch: pytest.MonkeyPatch, vault_pass: bool, status: str
) -> None:
    """The slot is read off the job runtime both surfaces of one process share."""
    monkeypatch.setattr(server_module, "link_tool", lambda **_kwargs: {"status": "ok"})
    runtime = JobRuntime()
    server = build_server(
        transport=Transport.NETWORK, vault_path=vault, job_runtime=runtime
    )

    async def _scenario() -> dict[str, Any]:
        gate = asyncio.Event()
        job = asyncio.create_task(gate.wait())
        runtime.track("adepthood", "job-1", job, vault_pass=vault_pass)
        answer = _structured(await server.call_tool("creek.link", {}))
        gate.set()
        await job
        return answer

    assert asyncio.run(_scenario())["status"] == status


def test_the_refusal_is_one_fixed_sentence() -> None:
    """It names the rule and what to do, and interpolates nothing."""
    assert VAULT_PASS_RUNNING_REASON == (
        "a whole-vault pass is already running; try again when it has finished"
    )


def _seed_intimate(vault: Path) -> None:
    """Give *vault* one intimate fragment and one open one."""
    write_raw_fragment_file(
        vault,
        "01-Fragments/Notes",
        _ID,
        _TITLE,
        body=_BODY,
        privacy_tier="intimate",
    )
    write_raw_fragment_file(
        vault, "01-Fragments/Notes", "frag-openbbbb1606", "Bread", body="flour water"
    )


@pytest.fixture(name="models")
def _models(monkeypatch: pytest.MonkeyPatch) -> CannedProvider:
    """Stand in for every model a pass uses; return the classification one."""

    class _Encoder:
        """Embeds with the deterministic word-count vector."""

        def encode(self, texts: list[str], **_kwargs: object) -> list[list[float]]:
            """Return one vector per text."""
            return [word_vector(text) for text in texts]

    monkeypatch.setattr(
        embeddings_module, "_load_sentence_transformer", lambda *_args: _Encoder()
    )
    install_canned_namer(monkeypatch)
    # An explicit praxis with no type is an entry in the pass's errors.
    explicit = "praxis:\n  potential: explicit\n"
    return install_canned_provider(
        monkeypatch, CannedProvider(default_section=explicit)
    )


def _assert_content_free(answer: dict[str, Any]) -> None:
    """Assert *answer* names no fragment, by id, title, path or body."""
    serialised = json.dumps(answer)
    assert [text for text in _PRIVATE if text in serialised] == []


@pytest.mark.parametrize(
    ("tool", "method"),
    [
        ("creek.classify", "llm"),
        ("creek.classify", "kazoo"),
        *(("creek.link", method) for method in (*LINK_METHODS, "kazoo")),
    ],
)
@pytest.mark.parametrize("ceiling", ["open", "personal"])
def test_no_answer_names_a_fragment(
    vault: Path, models: CannedProvider, tool: str, method: str, ceiling: str
) -> None:
    """Both tools read the intimate fragment and say nothing about it."""
    _seed_intimate(vault)
    server = build_server(transport=Transport.NETWORK, vault_path=vault)

    answer = _structured(
        asyncio.run(
            server.call_tool(tool, {"method": method, "privacy_tier_ceiling": ceiling})
        )
    )

    assert answer["status"] == ("refused" if method == "kazoo" else "ok"), answer
    _assert_content_free(answer)
    if method == "llm":
        # Not vacuous: the fragment was read, and the pass had errors to tell.
        assert any(_TITLE in prompt for prompt in models.prompts)
        assert len(answer["errors"]) == 2


@pytest.mark.usefixtures("models")
def test_an_unreadable_fragment_is_counted_not_named(vault: Path) -> None:
    """The engine's error quotes the path and the file; the answer does not."""
    note = vault / "01-Fragments" / "Notes" / f"{_ID}.md"
    note.write_text(f"---\ntitle: [{_TITLE}\n---\n{_BODY}\n", encoding="utf-8")
    server = build_server(transport=Transport.NETWORK, vault_path=vault)

    answer = _structured(asyncio.run(server.call_tool("creek.classify", {})))

    assert len(answer["errors"]) == 1
    _assert_content_free(answer)


def test_the_running_pass_refusal_names_no_fragment(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Being refused says a pass is running, and nothing about the vault."""
    _seed_intimate(vault)
    body = _hold_both(monkeypatch)
    server = build_server(transport=Transport.NETWORK, vault_path=vault)

    answer = asyncio.run(_refused_during(server, body, "creek.link", "creek.classify"))

    assert answer["status"] == "refused"
    _assert_content_free(answer)
