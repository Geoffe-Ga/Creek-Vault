"""Every MCP tool that can reach a model has an executed prompt check (#1749).

``tests/test_mcp_read_gate.py`` layer (g) watches what ``GATED`` tools put in a
prompt. Which tools those are used to be inferred from posture and signature,
so ``creek.classify`` and three others sent corpus text to a model with nothing
here noticing. The list is now derived from the call graph
(:mod:`tests.provider_reachability`) over *every* registered tool, and each one
on it is checked one of two ways:

- a ``GATED`` tool bounds its prompt by the caller's ceiling, and layer (g)
  asserts that;
- the rest do not. ``creek.classify`` and ``creek.link`` read the whole corpus
  and ``creek.revoice`` reads none, so what protects INTIMATE text is the
  *route*: it may reach a local provider and never a cloud one.
  The tests here run each of those tools through the real server and assert it.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from creek.classify.llm import providers
from creek.classify.llm.completion import Completion
from creek.link import cluster_names, link_engine
from creek.link.cluster_names import _configured_route
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek.time import now_la
from creek_mcp.policy import Transport
from creek_mcp.read_gate import TOOL_POSTURES, ReadPosture
from creek_mcp.server import build_server
from tests.helpers import write_fragment_file
from tests.provider_reachability import (
    PROMPT_PROVIDERS,
    ReachabilityGraph,
    creek_graph,
    prompt_channel_routes,
)
from tests.test_mcp_read_gate import _PROMPT_PROBE_EXEMPT, _PROMPT_PROBES

if TYPE_CHECKING:
    from pathlib import Path

LOCAL = "ollama"
CLOUD = "anthropic"

OPEN_TEXT = "CANARY-ROUTE-OPEN-51d0"
INTIMATE_TEXT = "CANARY-ROUTE-INTIMATE-8ac3"

ROUTED_CALLS: dict[str, tuple[dict[str, Any], ...]] = {
    "creek.classify": ({"method": "llm"},),
    "creek.link": ({"method": "threads"},),
    "creek.revoice": (
        {"text": f"{OPEN_TEXT} is what I wrote.", "privacy_tier_ceiling": "open"},
        {
            "text": f"{INTIMATE_TEXT} is what I wrote.",
            "privacy_tier_ceiling": "intimate",
        },
    ),
}
"""Tool that no ceiling bounds, with calls that send both canaries to a model."""


def test_every_tool_that_reaches_a_model_is_checked() -> None:
    """The derived list is exactly the tools some test runs and watches.

    A tool missing here can now build a provider and nothing reads its prompt.
    Give it a probe: in layer (g) when it is ``GATED``, here otherwise.
    """
    routes = prompt_channel_routes()
    checked = {*_PROMPT_PROBES, *_PROMPT_PROBE_EXEMPT, *ROUTED_CALLS}

    unchecked = {tool: routes[tool] for tool in routes.keys() - checked}
    assert unchecked == {}, "tools that reach a model with no prompt check"
    assert checked - routes.keys() == set(), "checks for tools that reach no model"


def test_a_routed_check_never_stands_in_for_a_ceiling_check() -> None:
    """A ``GATED`` tool claims its ceiling holds, so it answers to layer (g)."""
    gated = {
        tool
        for tool in ROUTED_CALLS
        if TOOL_POSTURES[tool].posture is ReadPosture.GATED
    }
    assert gated == set()


def test_the_walk_follows_every_tool_into_its_own_module() -> None:
    """A handler the walk loses would read as a tool that reaches no model."""
    graph = creek_graph()
    assert graph.tools.keys() == TOOL_POSTURES.keys()
    lost = {
        tool
        for tool, handler in graph.tools.items()
        if not any(name.startswith("creek_mcp.tools.") for name in graph.reach(handler))
    }
    assert lost == set()


def test_no_other_code_builds_a_provider() -> None:
    """Whoever constructs a provider class directly is known.

    ``build_provider`` looks its class up in the registry. The writer's-key
    embedder is the one constructor that is not a prompt provider: it asks for
    vectors, and ``tests/test_request_key_embeddings.py`` holds what it sends.
    """
    classes = {
        f"{backend.__module__}.{backend.__name__}"
        for backend in providers._PROVIDER_REGISTRY.values()
    }
    builders = creek_graph().callers_of(classes)
    embedder = "creek.classify.llm.request_key_embeddings.RequestKeyEmbedder.embed"

    unknown = {
        name for name in builders - PROMPT_PROVIDERS if not name.startswith(embedder)
    }
    assert unknown == set()


# ---------------------------------------------------------------------------
# The routed tools, run
# ---------------------------------------------------------------------------


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record every ``(provider, prompt)`` that would have left the process.

    Each registered provider keeps its class and so its privacy flags; only
    its constructor, its readiness and the call itself are replaced.
    """
    recorded: list[tuple[str, str]] = []

    def _recorder(real: type) -> type:
        class _Recorder(real):
            def __init__(self, config: Any) -> None:
                self.config = config

            available = True

            def complete(
                self,
                prompt: str,
                *,
                max_tokens: int | None = None,
                system: str | None = None,
            ) -> Completion:
                del max_tokens
                recorded.append((self.config.provider, f"{system or ''}\n{prompt}"))
                return Completion(text="A canned answer.")

            def complete_json(
                self, prompt: str, *, schema: Any, max_tokens: int | None = None
            ) -> Completion:
                del schema
                return self.complete(prompt, max_tokens=max_tokens)

        return _Recorder

    for name, real in list(providers._PROVIDER_REGISTRY.items()):
        monkeypatch.setitem(providers._PROVIDER_REGISTRY, name, _recorder(real))
    # The suite refuses this route so no test dials a model by accident. Every
    # provider it can build here is a recorder, so the real one is put back.
    monkeypatch.setattr(cluster_names, "_configured_route", _configured_route)
    return recorded


def _vectors_by_tier(
    *, fragments: list[Fragment], **_kwargs: object
) -> link_engine.EmbeddingPass:
    """Put each tier's fragments in a cluster of their own."""
    axis = {PrivacyTier.OPEN: [1.0, 0.0], PrivacyTier.INTIMATE: [0.0, 1.0]}
    return link_engine.EmbeddingPass(
        vectors={
            fragment.id: axis[PrivacyTier(fragment.privacy_tier)]
            for fragment in fragments
        },
        computed=0,
        reused=0,
        persisted=0,
    )


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a vault routed cloud-first, with open and intimate writing in it."""
    monkeypatch.setattr(link_engine, "_load_or_compute_embeddings", _vectors_by_tier)
    meta = tmp_path / "00-Creek-Meta"
    meta.mkdir()
    cloud = f"{{provider: {CLOUD}, model: cloud-model}}"
    (meta / "creek_config.yaml").write_text(
        "llm:\n"
        f"  default: {{provider: {LOCAL}, model: local-model}}\n"
        f"  classification: {cloud}\n"
        f"  generation: {cloud}\n"
        f"  voice: {cloud}\n",
        encoding="utf-8",
    )
    voice_core = tmp_path / "creek-skills" / "meta" / "voice-core.SKILL.md"
    voice_core.parent.mkdir(parents=True)
    voice_core.write_text("Short sentences.", encoding="utf-8")
    canaries = {PrivacyTier.OPEN: OPEN_TEXT, PrivacyTier.INTIMATE: INTIMATE_TEXT}
    for tier, canary in canaries.items():
        for index in range(4):
            write_fragment_file(
                vault=tmp_path,
                fragment=Fragment(
                    id=f"frag-{tier.value}{index:04d}",
                    title=f"{canary} title {index}",
                    source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                    authored_at=now_la() - timedelta(days=index + 1),
                    privacy_tier=tier,
                ),
                body=f"{canary} body {index}, about firing the kiln.",
            )
    return tmp_path


@pytest.mark.parametrize("tool", sorted(ROUTED_CALLS))
def test_intimate_text_only_ever_reaches_a_local_model(
    tool: str, vault: Path, sent: list[tuple[str, str]]
) -> None:
    """Open text goes to the configured cloud model; intimate text stays local.

    The first two assertions are the controls. Without them a tool that called
    no model, or dropped the intimate text, would pass the third.
    """
    server = build_server(
        transport=Transport.STDIO, vault_path=vault, allow_intimate=True
    )

    for arguments in ROUTED_CALLS[tool]:
        asyncio.run(server.call_tool(tool, arguments))

    to_cloud = "\n".join(prompt for provider, prompt in sent if provider == CLOUD)
    to_local = "\n".join(prompt for provider, prompt in sent if provider == LOCAL)
    assert OPEN_TEXT in to_cloud
    assert INTIMATE_TEXT in to_local
    assert INTIMATE_TEXT not in to_cloud
    assert {provider for provider, _prompt in sent} == {CLOUD, LOCAL}


# ---------------------------------------------------------------------------
# The walk itself, over small planted packages
# ---------------------------------------------------------------------------

MODELS = """
class Model:
    def __init__(self): ...
def build(): return Model()
"""


@pytest.mark.parametrize(
    "app",
    [
        pytest.param(
            "from models import build\ndef start():\n    '''Calls build().'''\n",
            id="docstring",
        ),
        pytest.param(
            "from models import build\ndef start():\n    return 'build'\n",
            id="string",
        ),
        pytest.param(
            "from models import build\n"
            "def start(make: build) -> build:\n    x: build\n",
            id="annotation",
        ),
        pytest.param(
            "from models import build\ndef start(): ...\ndef other(): build()\n",
            id="a-neighbour",
        ),
        pytest.param(
            "from models import build\n"
            "class Held:\n"
            "    def make(self): build()\n"
            "def start(): return Held()\n",
            id="a-method-nobody-asks-for",
        ),
    ],
)
def test_naming_a_provider_is_not_reaching_it(app: str) -> None:
    """Only code that would run counts."""
    graph = ReachabilityGraph({"models": MODELS, "app": app}, wired=("app",))
    assert "models.build" not in graph.reach("app.start")


@pytest.mark.parametrize(
    "modules",
    [
        pytest.param(
            {"app": "import models\ndef start(): models.build()\n"}, id="attribute"
        ),
        pytest.param(
            {"app": "def start():\n    from models import build as b\n    b()\n"},
            id="local-import-renamed",
        ),
        pytest.param(
            {
                "app": "from helpers import help_me\ndef start(): help_me()\n",
                "helpers": "from models import build\ndef help_me(): build()\n",
            },
            id="through-a-helper",
        ),
        pytest.param(
            {
                "app": "from package import build\ndef start(): build()\n",
                "package": "from models import build\n",
            },
            id="re-exported",
        ),
        pytest.param(
            {
                "app": "from models import build\n"
                "class Held:\n"
                "    def make(self): build()\n"
                "def start(): Held().make()\n"
            },
            id="method",
        ),
        pytest.param(
            {
                "app": "from models import build\n"
                "TABLE = {'one': build}\n"
                "def start(): TABLE['one']()\n"
            },
            id="table",
        ),
        pytest.param(
            {
                "app": "from models import build\n"
                "def start(): ...\n"
                "def register(factory):\n"
                "    def start(): factory()\n"
                "def main():\n"
                "    made = build\n"
                "    register(factory=made)\n"
            },
            id="passed-in",
        ),
    ],
)
def test_the_walk_finds_a_provider(modules: dict[str, str]) -> None:
    """Every way the shipped code hands a provider around is followed."""
    graph = ReachabilityGraph({"models": MODELS, **modules}, wired=("app",))
    start = "app.register.start" if "register" in modules["app"] else "app.start"
    assert "models.build" in graph.reach(start)
