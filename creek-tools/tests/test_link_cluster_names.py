"""Model-named eddies and threads, within the privacy tier (#2159).

TF-IDF over member titles named every eddy and thread until #2159 (epic
#2155: "I'd rather fail than pass on keywords and rules"). These tests pin
what replaced it, through :mod:`creek.link.cluster_names` and the real
:func:`~creek.link.link_engine.run_link`, with a fake provider standing in for
the network call only:

* a page is named by the model, from member excerpts;
* an INTIMATE member is never shown to a route that is not intimate-eligible,
  and a cluster no route may see keeps a structural placeholder tagged
  ``needs-name``, its membership still written and counted in
  ``names_pending``;
* a failed or unusable answer refuses the name, a refused writer's key stops
  the pass;
* a named page keeps its title (the model is not asked again), and a
  placeholder page named later is replaced, its members' links moved.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import frontmatter
import pytest

from creek.classify.llm.completion import Completion
from creek.classify.llm.providers import RequestKeyRejectedError
from creek.config import CreekConfig, LLMConfig
from creek.link import cluster_names, link_engine
from creek.link.cluster_names import (
    NEEDS_NAME_TAG,
    ClusterNamer,
    NamingRoute,
    cluster_namer_from_config,
    parse_name,
)
from creek.link.link_engine import run_link
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    PrivacyTier,
    SourcePlatform,
)
from creek.time import now_la
from tests.helpers import write_fragment_file

_LOCAL = "ollama"
_CLOUD = "anthropic"


class _FakeProvider:
    """Answers every prompt with fixed text, or raises; records each prompt."""

    is_cloud = False

    def __init__(
        self,
        answer: str = "Kiln Firing Practice",
        *,
        error: Exception | None = None,
        reachable: bool = True,
    ) -> None:
        self._answer = answer
        self._error = error
        self._reachable = reachable
        self.prompts: list[str] = []

    @property
    def model(self) -> str:
        """A fixed model name."""
        return "fake"

    @property
    def available(self) -> bool:
        """Whether the fake reports itself reachable."""
        return self._reachable

    def complete(
        self, prompt: str, *, max_tokens: int | None = None, system: str | None = None
    ) -> Completion:
        """Record *prompt*, then answer or raise."""
        del max_tokens, system
        self.prompts.append(prompt)
        if self._error is not None:
            raise self._error
        return Completion(text=self._answer)


def _namer(provider: _FakeProvider, name: str = _LOCAL) -> ClusterNamer:
    """A namer over one fake route."""
    return ClusterNamer.of(NamingRoute(provider=provider, provider_name=name))


def _one_topic(
    *, fragments: list[Fragment], **_kwargs: object
) -> link_engine.EmbeddingPass:
    """Every fragment gets the same vector, so they form one thread."""
    return link_engine.EmbeddingPass(
        vectors={fragment.id: [1.0, 0.0, 0.0] for fragment in fragments},
        computed=0,
        reused=0,
        persisted=0,
    )


@pytest.fixture(autouse=True)
def _vectors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic vectors for every link pass in this module."""
    monkeypatch.setattr(link_engine, "_load_or_compute_embeddings", _one_topic)


def _corpus(vault: Path, tiers: tuple[PrivacyTier, ...]) -> None:
    """Write one fragment per tier, close in time, so they form one thread."""
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    base = now_la() - timedelta(days=1)
    for index, tier in enumerate(tiers):
        write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id=f"frag-name0000{index:03d}",
                title=f"{tier.value} title {index}",
                source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                authored_at=base - timedelta(days=index),
                frequency=FrequencyClassification(primary=Frequency.F5),
                privacy_tier=tier,
            ),
            body=f"{tier.value} body {index} about firing the kiln.",
        )


def _pages(vault: Path) -> list[dict[str, Any]]:
    """The thread pages' frontmatter."""
    return [
        dict(frontmatter.load(path).metadata)
        for path in sorted((vault / "02-Threads").rglob("*.md"))
    ]


def _member_links(vault: Path) -> list[list[str]]:
    """Each fragment's ``threads:`` list, in path order."""
    return [
        list(frontmatter.load(path).metadata.get("threads", []))
        for path in sorted((vault / "01-Fragments").rglob("*.md"))
    ]


def _link(vault: Path, namer: ClusterNamer | None) -> link_engine.LinkSummary:
    """Run the threads stage with *namer*."""
    return run_link(
        vault_path=vault,
        config=CreekConfig(),
        method="threads",
        rebuild=False,
        namer=namer,
    )


_OPEN_THREE = (PrivacyTier.OPEN, PrivacyTier.PERSONAL, PrivacyTier.OPEN)


def test_a_thread_page_is_named_by_the_model(tmp_path: Path) -> None:
    """The page title is the model's answer, from member excerpts."""
    vault = tmp_path / "vault"
    _corpus(vault, _OPEN_THREE)
    provider = _FakeProvider('"Kiln Firing Practice."')

    summary = _link(vault, _namer(provider))

    assert summary.threads_written == 1
    assert summary.names_pending == 0
    [page] = _pages(vault)
    assert page["title"] == "Kiln Firing Practice"
    assert NEEDS_NAME_TAG not in page["tags"]
    assert _member_links(vault) == [["[[Kiln Firing Practice]]"]] * 3
    [prompt] = provider.prompts
    assert "open body 0 about firing the kiln." in prompt
    assert "personal title 1" in prompt


def test_with_no_model_membership_is_written_under_a_tagged_placeholder(
    tmp_path: Path,
) -> None:
    """The name step refuses and says so; the clustering still lands."""
    vault = tmp_path / "vault"
    _corpus(vault, _OPEN_THREE)

    summary = _link(vault, None)

    assert summary.threads_written == 1
    assert summary.names_pending == 1
    [page] = _pages(vault)
    assert page["title"].startswith("Markdown, ")
    assert page["title"].endswith(f"({page['id']})")
    assert NEEDS_NAME_TAG in page["tags"]
    assert all(links == [f"[[{page['title']}]]"] for links in _member_links(vault))


def test_a_namer_with_no_route_refuses_every_name(tmp_path: Path) -> None:
    """A vault with no reachable model gets placeholders, not keywords."""
    vault = tmp_path / "vault"
    _corpus(vault, _OPEN_THREE)

    summary = _link(vault, ClusterNamer.of())

    assert summary.names_pending == 1


def test_an_intimate_member_is_never_shown_to_a_cloud_route(tmp_path: Path) -> None:
    """The cloud route sees the non-intimate members only."""
    vault = tmp_path / "vault"
    _corpus(vault, (PrivacyTier.OPEN, PrivacyTier.INTIMATE, PrivacyTier.PERSONAL))
    provider = _FakeProvider()

    summary = _link(vault, _namer(provider, _CLOUD))

    assert summary.names_pending == 0
    [prompt] = provider.prompts
    assert "intimate" not in prompt
    assert "open body 0" in prompt
    assert "personal body 2" in prompt


def test_a_local_route_is_preferred_when_it_may_see_more_members(
    tmp_path: Path,
) -> None:
    """INTIMATE members are named by the vault's local model when it has one."""
    vault = tmp_path / "vault"
    _corpus(vault, (PrivacyTier.OPEN, PrivacyTier.INTIMATE, PrivacyTier.PERSONAL))
    cloud, local = _FakeProvider("Cloud Name"), _FakeProvider("Local Name")
    namer = ClusterNamer.of(
        NamingRoute(provider=cloud, provider_name=_CLOUD),
        NamingRoute(provider=local, provider_name=_LOCAL),
    )

    _link(vault, namer)

    assert cloud.prompts == []
    assert "intimate body 1" in local.prompts[0]
    assert _pages(vault)[0]["title"] == "Local Name"


def test_an_all_intimate_cluster_is_never_sent_to_a_cloud_route(
    tmp_path: Path,
) -> None:
    """No route may see any member: placeholder, nothing dialled."""
    vault = tmp_path / "vault"
    _corpus(vault, (PrivacyTier.INTIMATE,) * 3)
    provider = _FakeProvider()

    summary = _link(vault, _namer(provider, _CLOUD))

    assert provider.prompts == []
    assert summary.names_pending == 1


def test_a_failed_call_refuses_the_name(tmp_path: Path) -> None:
    """A provider failure is a placeholder, not a crash and not a guess."""
    vault = tmp_path / "vault"
    _corpus(vault, _OPEN_THREE)

    summary = _link(vault, _namer(_FakeProvider(error=RuntimeError("down"))))

    assert summary.names_pending == 1
    assert NEEDS_NAME_TAG in _pages(vault)[0]["tags"]


def test_a_refused_writers_key_stops_the_pass(tmp_path: Path) -> None:
    """Every later call would be refused the same way, so none is made."""
    vault = tmp_path / "vault"
    _corpus(vault, _OPEN_THREE)
    provider = _FakeProvider(error=RequestKeyRejectedError("401"))

    with pytest.raises(RequestKeyRejectedError):
        _link(vault, _namer(provider))


def test_a_named_page_keeps_its_title_and_is_not_asked_again(
    tmp_path: Path,
) -> None:
    """Membership is the id, so a re-run keeps the name the members cite."""
    vault = tmp_path / "vault"
    _corpus(vault, _OPEN_THREE)
    _link(vault, _namer(_FakeProvider("First Name")))
    second = _FakeProvider("Second Name")

    summary = _link(vault, _namer(second))

    assert second.prompts == []
    assert summary.names_pending == 0
    assert [page["title"] for page in _pages(vault)] == ["First Name"]


def test_a_placeholder_page_named_later_is_replaced_and_its_links_move(
    tmp_path: Path,
) -> None:
    """The next pass with a model names the page and relinks its members."""
    vault = tmp_path / "vault"
    _corpus(vault, _OPEN_THREE)
    _link(vault, None)
    [placeholder] = _pages(vault)

    summary = _link(vault, _namer(_FakeProvider("Kiln Firing Practice")))

    assert summary.names_pending == 0
    [page] = _pages(vault)
    assert page["id"] == placeholder["id"]
    assert page["title"] == "Kiln Firing Practice"
    assert NEEDS_NAME_TAG not in page["tags"]
    assert _member_links(vault) == [["[[Kiln Firing Practice]]"]] * 3


def test_a_placeholder_page_stays_a_placeholder_without_a_model(
    tmp_path: Path,
) -> None:
    """A second pass with no model keeps the page and counts it again."""
    vault = tmp_path / "vault"
    _corpus(vault, _OPEN_THREE)
    _link(vault, None)

    summary = _link(vault, None)

    assert summary.names_pending == 1
    assert len(_pages(vault)) == 1


def _two_topics(
    *, fragments: list[Fragment], **_kwargs: object
) -> link_engine.EmbeddingPass:
    """Kiln members share one vector and glaze members another: two threads."""
    return link_engine.EmbeddingPass(
        vectors={
            fragment.id: [1.0, 0.0, 0.0]
            if "kiln" in fragment.title
            else [0.0, 1.0, 0.0]
            for fragment in fragments
        },
        computed=0,
        reused=0,
        persisted=0,
    )


class _TopicProvider(_FakeProvider):
    """Names a cluster after the topic its excerpts are about."""

    def complete(
        self, prompt: str, *, max_tokens: int | None = None, system: str | None = None
    ) -> Completion:
        """Answer ``Kiln Work`` or ``Glaze Work`` by the excerpts' topic."""
        del max_tokens, system
        self.prompts.append(prompt)
        return Completion(text="Kiln Work" if "kiln" in prompt else "Glaze Work")


def _two_topic_corpus(vault: Path) -> None:
    """Write three kiln and three glaze fragments, close in time."""
    (vault / "00-Creek-Meta").mkdir(parents=True, exist_ok=True)
    base = now_la() - timedelta(days=1)
    for index, topic in enumerate(("kiln", "glaze") * 3):
        write_fragment_file(
            vault=vault,
            fragment=Fragment(
                id=f"frag-topic000{index:03d}",
                title=f"{topic} note {index}",
                source=FragmentSource(platform=SourcePlatform.MARKDOWN),
                authored_at=base - timedelta(hours=index),
                frequency=FrequencyClassification(primary=Frequency.F5),
                privacy_tier=PrivacyTier.OPEN,
            ),
            body=f"A {topic} note, number {index}.",
        )


def test_a_placeholder_page_that_cannot_be_removed_keeps_its_name_and_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename lands whole or not at all (#2229).

    The writer keeps the page already on disk for an id, so a placeholder
    that cannot be removed keeps its title; its members must keep citing
    it, the cluster stays pending, and the other cluster is named as usual.
    """
    monkeypatch.setattr(link_engine, "_load_or_compute_embeddings", _two_topics)
    vault = tmp_path / "vault"
    _two_topic_corpus(vault)
    _link(vault, None)
    placeholders = {page["id"]: page for page in _pages(vault)}
    assert len(placeholders) == 2
    [kiln_link] = {
        link
        for path in (vault / "01-Fragments").rglob("*.md")
        if "kiln" in frontmatter.load(path).metadata["title"]
        for link in frontmatter.load(path).metadata["threads"]
    }
    [stuck_path] = [
        path
        for path in (vault / "02-Threads").rglob("*.md")
        if f"[[{frontmatter.load(path).metadata['title']}]]" == kiln_link
    ]
    stuck_text = stuck_path.read_text(encoding="utf-8")
    stuck_id = frontmatter.load(stuck_path).metadata["id"]
    real_unlink = Path.unlink

    def unlink(path: Path, missing_ok: bool = False) -> None:
        if path == stuck_path:
            raise PermissionError(stuck_path)
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)

    summary = _link(vault, _namer(_TopicProvider()))

    assert summary.names_pending == 1
    assert stuck_path.read_text(encoding="utf-8") == stuck_text
    pages = {page["id"]: page for page in _pages(vault)}
    assert pages[stuck_id]["title"] == placeholders[stuck_id]["title"]
    assert NEEDS_NAME_TAG in pages[stuck_id]["tags"]
    [other_id] = set(pages) - {stuck_id}
    assert pages[other_id]["title"] == "Glaze Work"
    assert NEEDS_NAME_TAG not in pages[other_id]["tags"]
    titles = {page["title"] for page in pages.values()}
    links = {link for member in _member_links(vault) for link in member}
    assert links == {f"[[{title}]]" for title in titles}


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("Kiln Practice", "Kiln Practice"),
        ('  "**Kiln Practice**"  \nbecause...', "Kiln Practice"),
        ("# Kiln [x]|y", "Kiln x y"),
        ("", None),
        ("\n  \n", None),
        ('""', None),
        ("word " * 30, ("word " * 12).strip()),
    ],
)
def test_parse_name(answer: str, expected: str | None) -> None:
    """The first line, undecorated, link-safe and capped at a word boundary."""
    assert parse_name(answer) == expected


def test_routes_are_resolved_once_and_only_when_asked() -> None:
    """Building a provider can probe a host; a pass naming nothing does not."""
    calls: list[int] = []

    def resolve() -> tuple[NamingRoute, ...]:
        calls.append(1)
        return ()

    namer = ClusterNamer(resolve_routes=resolve)
    assert calls == []
    assert not namer.available
    assert not namer.with_bodies(lambda _fragment_id: "").available
    assert calls == [1]


class _Built:
    """Records what the configured-route builder was asked to build."""

    def __init__(self, provider: _FakeProvider) -> None:
        self.provider = provider
        self.configs: list[LLMConfig] = []

    def __call__(self, cfg: LLMConfig) -> _FakeProvider:
        self.configs.append(cfg)
        return self.provider


@pytest.fixture
def real_route_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the conftest's "no ambient naming model" for these tests."""
    monkeypatch.setattr(
        cluster_names, "_configured_route", _REAL_CONFIGURED_ROUTE, raising=True
    )


_REAL_CONFIGURED_ROUTE = cluster_names._configured_route


@pytest.mark.usefixtures("real_route_builder")
def test_a_local_classification_route_names_with_one_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local default serves both tiers, so it is one route, not two."""
    built = _Built(_FakeProvider())
    monkeypatch.setattr(cluster_names, "build_provider", built)

    namer = cluster_namer_from_config(CreekConfig())

    assert [route.provider_name for route in namer.routes] == [_LOCAL]
    assert len(built.configs) == 1


@pytest.mark.usefixtures("real_route_builder")
def test_an_unavailable_or_unadmitted_provider_is_no_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unreachable, or refused by the pin: the namer refuses every name."""
    monkeypatch.setattr(
        cluster_names, "build_provider", _Built(_FakeProvider(reachable=False))
    )
    assert cluster_namer_from_config(CreekConfig()).routes == ()

    monkeypatch.setattr(cluster_names, "build_provider", _Built(_FakeProvider()))
    namer = cluster_namer_from_config(CreekConfig(), admit=lambda _p: False)
    assert namer.routes == ()


@pytest.mark.usefixtures("real_route_builder")
def test_a_provider_that_cannot_be_built_is_no_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cloud key or consent missing is a refused name, not a crash."""

    def refuse(_cfg: LLMConfig) -> _FakeProvider:
        msg = "no key"
        raise RuntimeError(msg)

    monkeypatch.setattr(cluster_names, "build_provider", refuse)

    assert cluster_namer_from_config(CreekConfig()).routes == ()


@pytest.mark.usefixtures("real_route_builder")
def test_a_cloud_stage_with_no_local_default_names_non_intimate_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No local route for INTIMATE: only the cloud route, which the gate holds."""
    built = _Built(_FakeProvider())
    monkeypatch.setattr(cluster_names, "build_provider", built)
    config = CreekConfig(
        llm={"default": {"provider": _CLOUD}, "classification": {"provider": _CLOUD}}
    )

    namer = cluster_namer_from_config(config)

    assert [route.provider_name for route in namer.routes] == [_CLOUD]


def test_leading_routes_come_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """The writer's relayed key leads the configured routes on ``/v1``."""
    leading = NamingRoute(provider=_FakeProvider(), provider_name="openai")
    monkeypatch.setattr(cluster_names, "_configured_route", lambda _c, _a: None)

    namer = cluster_namer_from_config(CreekConfig(), leading=(leading,))

    assert namer.routes == (leading,)


def test_the_v1_namer_leads_with_an_admitted_writers_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a managed vault the writer's relayed key names clusters first."""
    from creek.classify.llm.consent import MANAGED_VAULT_ENV
    from creek.classify.llm.request_key import RequestKey
    from creek_mcp.tools import link as link_mod

    monkeypatch.setenv(MANAGED_VAULT_ENV, "1")
    built = _FakeProvider()
    monkeypatch.setattr(link_mod, "build_request_scoped_provider", lambda _k: built)

    namer = link_mod.link_namer(CreekConfig(), RequestKey("anthropic", "sk-test"))

    [route] = namer.routes
    assert route.provider is built
    assert route.provider_name == "anthropic"


def test_the_v1_namer_ignores_a_key_a_self_connected_vault_does_not_admit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A self-connected vault keeps its own routing and ignores the key."""
    from creek.classify.llm.request_key import RequestKey
    from creek_mcp.tools import link as link_mod

    built = _FakeProvider()
    monkeypatch.setattr(link_mod, "build_request_scoped_provider", lambda _k: built)

    namer = link_mod.link_namer(CreekConfig(), RequestKey("anthropic", "sk-test"))

    assert namer.routes == ()


def test_the_model_pin_admits_only_the_pinned_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a pin mode a configured route must be the pinned model."""
    from creek_mcp.tools import link as link_mod

    monkeypatch.setattr(link_mod, "model_pin_enforced", lambda: False)
    assert link_mod.admitted_by_pin(_FakeProvider())
    monkeypatch.setattr(link_mod, "model_pin_enforced", lambda: True)
    monkeypatch.setattr(link_mod, "pinned_model_serves", lambda _p: False)
    assert not link_mod.admitted_by_pin(_FakeProvider())
