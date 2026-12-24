"""Which route answered, decided in one place (#1894, ADR-0016 D1.11).

:mod:`creek_mcp.provenance` is the only module that turns a resolved stage
into a published ``inference_source``, and this module pins every branch of
that decision — including the two that publish **nothing**, which are the ones
a later edit is most likely to "fix" into a guess:

- an operator's own cloud key on a self-hosted vault is none of ADR-0016's
  four values, so the answer goes out unlabelled rather than mislabelled;
- a pass that called no model has no route to name at all.

The classification pass's own labelling is pinned here too, beside the
decision rather than behind the HTTP job surface, because what the route test
can show is only that a label *survives* the job record.
"""

from __future__ import annotations

import json
import logging
from contextlib import closing
from time import monotonic
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest
import yaml
from starlette.requests import Request
from starlette.testclient import TestClient

from creek.classify.classify_engine import (
    RequestScopedClassifier,
    _PreparedFragment,
    run_classify,
)
from creek.classify.llm import LLMClassifier
from creek.classify.llm import providers as providers_module
from creek.classify.llm.local_boundary import (
    LOOPBACK_ONLY_ENV,
    NonLoopbackOllamaError,
    ollama_endpoint,
)
from creek.classify.llm.pool_boundary import (
    POOL_SIDECAR_VENDOR,
    POOL_URL_ENV,
    POOL_VENDOR_ENV,
    pool_wire_tier,
)
from creek.classify.llm.providers import build_provider
from creek.classify.llm.request_key import RequestKey
from creek.classify.llm.router import NON_INTIMATE_ROUTE
from creek.config import CreekConfig, LLMConfig, load_vault_config
from creek.models import PrivacyTier
from creek_mcp.api.models import (
    INFERENCE_SOURCE_LOCAL,
    INFERENCE_SOURCE_POOL_CREEK,
    PROVENANCE_SINCE_MINOR,
    attested_pool_source,
    request_key_source,
)
from creek_mcp.api.routes import CONTRACT_VERSION_HEADER
from creek_mcp.httpapi.context import RequestContext
from creek_mcp.httpapi.generation import declared_minor_at_least
from creek_mcp.provenance import (
    InferenceProvenance,
    request_key_inference_source,
    stage_inference_source,
)
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools import classify as classify_module
from tests.pool_support import PINNED_MODEL, FakePool, generation, identity_listing
from tests.v1_api_support import REFLECTIONS_PATH, build_app, headers, seed_vault

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_CONFIG_SUBPATH: Final[tuple[str, ...]] = ("00-Creek-Meta", "creek_config.yaml")
_KEY: Final[str] = "sk-ant-api03-PROVENANCEtestKEY-never-logged"
_ENCLAVE_URL: Final[str] = "https://enclave.internal:8443"
_ENTRY: Final[str] = "I keep saying yes to things I do not want, and I feel it later."
_QUOTE: Final[str] = "saying yes to things I do not want"
_TURN: Final[str] = json.dumps(
    {"notes": [{"quote": _QUOTE, "kind": "pattern", "note": "It costs you."}]}
)
"""One well-formed reflection turn, as the enclave would return it."""

_HTTP_OK: Final[int] = 200

_LOOPBACK_URLS: Final[tuple[str, ...]] = (
    "http://127.0.0.1:11434",
    "http://localhost:11434",
    "http://[::1]:11434",
)
"""Ollama endpoints that are this device."""

_OFF_DEVICE_URLS: Final[tuple[str, ...]] = (
    "http://192.168.1.50:11434",
    "http://10.0.0.5:11434",
    "http://[fd00::5]:11434",
    "https://ollama.example.test",
    "http://ollama-box:11434",
    "http://[::bad",
    "not a url",
    "",
)
"""LAN, public, unresolved-name and malformed endpoints: none may say ``local``."""

_PERSONAL_TEXT: Final[str] = "The ferry timetable changes in spring."
_INTIMATE_TEXT: Final[str] = "The kitchen light was still on at four."
_VERDICT: Final[str] = "```yaml\nfrequency:\n  primary: F3\n```"
"""One usable classification answer, as either destination returns it."""
_WEIGHTED_VERDICT: Final[str] = (
    "```yaml\nfrequencies:\n  - value: F3\n    weight: 0.8\n```"
)
"""The same answer in the shape a weighted pass asks for."""


def _attested(*_args: object, **_kwargs: object) -> None:
    """Stand in for a verified attestation; the real gate has its own suite."""


def _answer(*_args: object, **_kwargs: object) -> str:
    """Return one reflection turn in place of the enclave's own answer."""
    return _TURN


def _destinations(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pool_answer: str = _VERDICT,
    local_answer: str = _VERDICT,
) -> tuple[FakePool, FakePool]:
    """Open the pinned pool and the local runtime a pool-routed vault dials.

    Args:
        monkeypatch: Pins the pool for this test.
        pool_answer: What the pool answers every prompt with.
        local_answer: What the local runtime answers every prompt with.

    Returns:
        The pool and the local runtime, both real loopback listeners.
    """
    monkeypatch.delenv(POOL_VENDOR_ENV, raising=False)
    pool = FakePool.routing(
        {
            "/v1/models": identity_listing(),
            "/v1/generate": generation(text=pool_answer),
        }
    )
    local = FakePool.routing(
        {
            "/api/tags": {"models": [{"name": PINNED_MODEL}]},
            "/api/generate": {"response": local_answer, "done_reason": "stop"},
        }
    )
    pool.pin(monkeypatch)
    return pool, local


def _stage(provider: str, **settings: str) -> LLMConfig:
    """Return one resolved stage, every unnamed setting at its default."""
    return LLMConfig.model_validate({"provider": provider, **settings})


class TestStageLabelling:
    """One resolved stage in, one published value — or none — out."""

    def test_a_creek_run_pool_is_named_without_a_vendor(self) -> None:
        """``CREEK_POOL_VENDOR`` unset is ADR-0016 O3: the Creek-run pool."""
        assert stage_inference_source(_stage("pool"), {}) == INFERENCE_SOURCE_POOL_CREEK

    def test_an_attested_pool_carries_the_vendor_the_machine_names(self) -> None:
        """O5's label is parameterised, which is why the wire takes a pattern.

        Only in sidecar mode, the one route gated on attestation (#2040): any
        other name publishes nothing, which ``tests/test_pool_attested_label.py``
        pins.
        """
        source = stage_inference_source(
            _stage("pool"), {POOL_VENDOR_ENV: POOL_SIDECAR_VENDOR}
        )
        assert source == attested_pool_source(POOL_SIDECAR_VENDOR)
        assert source == f"pool:attested:{POOL_SIDECAR_VENDOR}"

    @pytest.mark.parametrize(
        "offered",
        [
            pytest.param("not a slug", id="spaces"),
            pytest.param("vendor:extra", id="colon"),
            pytest.param("-leading", id="leading-dash"),
        ],
    )
    def test_an_unusable_vendor_name_publishes_nothing(self, offered: str) -> None:
        """Half this value comes from the environment, so it is not echoed raw.

        A colon above all: the published value is colon-separated and a
        consumer splits it, so a vendor name carrying one would silently
        change the shape the consumer parses.
        """
        source = stage_inference_source(_stage("pool"), {POOL_VENDOR_ENV: offered})
        assert source is None

    @pytest.mark.parametrize("compose", [attested_pool_source, request_key_source])
    def test_a_vendor_ending_in_a_newline_publishes_nothing(
        self, compose: Callable[[str], str | None]
    ) -> None:
        """The runtime check refuses exactly what the published pattern refuses.

        Python's ``$`` also matches before a trailing newline; the ECMA-262
        ``pattern`` a consumer validates against does not (#1923).
        """
        assert compose("acme") is not None
        assert compose("acme\n") is None

    @pytest.mark.parametrize("provider", [pytest.param("ollama", id="ollama")])
    def test_a_provider_whose_dial_never_leaves_the_device_is_local(
        self, provider: str
    ) -> None:
        """``local`` means what the constant says: no socket leaves the device.

        The predicate is :func:`stage_egresses`, not ``is_cloud``.
        ``is_cloud`` asks whether an *operator cloud key* and its consent gate
        are involved, which is a question about billing and consent rather
        than about destination — and two registered providers answer ``False``
        to it while dialling a remote host.
        """
        assert stage_inference_source(_stage(provider), {}) == INFERENCE_SOURCE_LOCAL

    @pytest.mark.parametrize(
        "provider",
        [
            pytest.param("anthropic", id="anthropic"),
            pytest.param("openai", id="openai"),
            pytest.param("gemini", id="gemini"),
            pytest.param("enclave", id="enclave"),
        ],
    )
    def test_a_route_that_egresses_without_a_name_is_left_unlabelled(
        self, provider: str
    ) -> None:
        """None of the four values names it, so the field is omitted.

        Two shapes, one absence. An operator's own cloud key on a self-hosted
        vault is the first. The **enclave** is the second, and it is the one a
        reader is most likely to think is misfiled: it declares
        ``is_cloud=False``, because attest-then-mount means no operator cloud
        key and no readable vendor — and it still sends the prompt to a remote
        confidential-compute endpoint over ``https``. ``local`` would be
        actively false there, and it is the one answer a socket spy could
        contradict, so the field is omitted instead.

        **Do not "fix" this into a label.** The consumer's whole use for
        ``inference_source`` is to notice a route it did not expect, so a
        value the server cannot stand behind is worse than an absence. If a
        route needs a name, it needs a contract minor that publishes one — not
        a fifth value smuggled in behind an existing one.
        """
        assert stage_inference_source(_stage(provider), {}) is None


class TestLocalIsAClaimAboutTheDestination:
    """#1934: an Ollama stage earns ``local`` from its URL, not its name."""

    @pytest.mark.parametrize("url", _LOOPBACK_URLS)
    def test_a_loopback_ollama_is_local(self, url: str) -> None:
        """The three spellings of "this device"."""
        stage = _stage("ollama", ollama_url=url)
        assert stage_inference_source(stage, {}) == INFERENCE_SOURCE_LOCAL

    @pytest.mark.parametrize("url", _OFF_DEVICE_URLS)
    def test_an_ollama_that_is_not_loopback_is_never_local(self, url: str) -> None:
        """A LAN or public host crossed the network; a malformed one proves nothing."""
        assert stage_inference_source(_stage("ollama", ollama_url=url), {}) is None

    @pytest.mark.parametrize("url", _LOOPBACK_URLS)
    def test_a_managed_vault_pinned_to_loopback_is_unaffected(
        self, monkeypatch: pytest.MonkeyPatch, url: str
    ) -> None:
        """``CREEK_OLLAMA_LOOPBACK_ONLY`` admits only the URLs that are local."""
        monkeypatch.setenv(LOOPBACK_ONLY_ENV, "1")
        stage = _stage("ollama", ollama_url=url)

        assert ollama_endpoint(stage, "/api/tags") == f"{url}/api/tags"
        assert stage_inference_source(stage) == INFERENCE_SOURCE_LOCAL

    @pytest.mark.parametrize("url", _OFF_DEVICE_URLS)
    def test_a_managed_vault_never_dials_the_url_that_loses_the_label(
        self, monkeypatch: pytest.MonkeyPatch, url: str
    ) -> None:
        """The other half: what is not ``local`` is refused there before a dial."""
        monkeypatch.setenv(LOOPBACK_ONLY_ENV, "1")

        with pytest.raises(NonLoopbackOllamaError):
            ollama_endpoint(_stage("ollama", ollama_url=url), "/api/tags")

    @pytest.mark.parametrize("url", ["http://192.168.1.50:11434", "http://[::bad"])
    def test_the_address_that_decided_it_is_not_logged(
        self, caplog: pytest.LogCaptureFixture, url: str
    ) -> None:
        """Losing the label must not trade it for a leaked hostname."""
        with caplog.at_level(logging.DEBUG):
            source = stage_inference_source(_stage("ollama", ollama_url=url), {})

        assert source is None
        assert caplog.records == []


class TestRequestKeyLabelling:
    """A writer's own key names its vendor, and only a usable one."""

    def test_an_admitted_key_names_its_vendor(self) -> None:
        """``request_key:<vendor>``, built from the key's own provider."""
        key = RequestKey("anthropic", _KEY)
        assert request_key_inference_source(key) == request_key_source("anthropic")
        assert request_key_inference_source(key) == "request_key:anthropic"

    def test_a_provider_the_vocabulary_cannot_carry_publishes_nothing(self) -> None:
        """Fail closed here too; the provider string reaches this from a header."""
        key = RequestKey("Not A Vendor", _KEY)
        assert request_key_inference_source(key) is None


class TestEnclaveRouteOmitsTheField:
    """The blocking half of the enclave decision, from the route (#1894).

    The stage test above pins the decision; this pins the **wire**. A vault
    that sets ``llm.generation.provider: enclave`` — a registered provider
    the generation resolver admits on ``provider.available`` outside
    model-package mode — answers a PERSONAL reflection with no
    ``inference_source`` key at all, rather than with ``local``.

    That the enclave dial really does leave the device is proved separately,
    with a socket spy, by
    ``tests/test_enclave_provider.py::test_the_enclave_prompt_dial_leaves_the_device``:
    the attestation and the generate call are stubbed here precisely so this
    test is about the published field rather than about the transport.
    """

    @staticmethod
    def _vault(tmp_path: Path) -> Path:
        """Scaffold a vault whose ``generation`` stage is the enclave."""
        vault = seed_vault(tmp_path / "vault")
        data: dict[str, Any] = CreekConfig().model_dump(mode="json")
        data["vault_path"] = str(vault)
        data["llm"]["generation"] = {
            **data["llm"]["default"],
            "provider": "enclave",
            "enclave_url": _ENCLAVE_URL,
        }
        path = vault.joinpath(*_CONFIG_SUBPATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.dump(data, sort_keys=False), encoding="utf-8")
        return vault

    def test_an_enclave_reflection_publishes_no_inference_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """200, a real reflection, and the field absent rather than ``local``.

        The failure this closes: the writer's PERSONAL entry egresses to the
        enclave operator, and a consumer rendering ``inference_source`` would
        have told them it was answered on their own device — so the
        stale-route condition ADR-0016 asks consumers to raise could never
        fire.
        """
        monkeypatch.setattr(providers_module, "verify_enclave_attestation", _attested)
        monkeypatch.setattr(providers_module, "call_enclave", _answer)

        with TestClient(build_app(vault_path=self._vault(tmp_path))) as http:
            response = http.post(
                REFLECTIONS_PATH,
                json={"content": _ENTRY},
                headers=headers(ceiling="personal"),
            )

        assert response.status_code == _HTTP_OK, response.text
        body = response.json()
        assert body["notes"], body
        assert "inference_source" not in body, body


class TestRecorder:
    """The recorder is deliberately overwritable, and starts empty."""

    def test_a_fresh_recorder_names_no_route(self) -> None:
        """An answer nobody recorded a route for is unlabelled, not mislabelled."""
        assert InferenceProvenance().source is None

    def test_a_second_resolution_replaces_the_first(self) -> None:
        """Two model calls in one request must not leave the first's label.

        ``None`` over a value is the case that matters: a request whose second
        resolution is an unlabelled route must not keep reporting the first's.
        """
        recorder = InferenceProvenance()
        recorder.record(INFERENCE_SOURCE_POOL_CREEK)
        recorder.record(None)
        assert recorder.source is None


class TestClassificationPassLabelling:
    """One pass, one configured stage, one label."""

    @staticmethod
    def _vault(tmp_path: Path, provider: str) -> Path:
        """Scaffold a vault whose ``classification`` stage is *provider*."""
        vault = tmp_path / "vault"
        (vault / "01-Fragments").mkdir(parents=True)
        (vault / "00-Creek-Meta").mkdir(parents=True)
        data: dict[str, Any] = CreekConfig().model_dump(mode="json")
        data["vault_path"] = str(vault)
        data["llm"]["classification"] = {
            **data["llm"]["default"],
            "provider": provider,
        }
        vault.joinpath(*_CONFIG_SUBPATH).write_text(
            yaml.dump(data, sort_keys=False), encoding="utf-8"
        )
        return vault

    @pytest.mark.parametrize(
        ("provider", "expected"),
        [
            pytest.param("pool", INFERENCE_SOURCE_POOL_CREEK, id="pool"),
            pytest.param("ollama", INFERENCE_SOURCE_LOCAL, id="ollama"),
            pytest.param("anthropic", None, id="operator-cloud"),
            pytest.param("enclave", None, id="enclave"),
        ],
    )
    def test_an_llm_pass_is_labelled_by_its_configured_stage(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        provider: str,
        expected: str | None,
    ) -> None:
        """The route the pass was admitted on, read off the vault's own config."""
        monkeypatch.delenv(POOL_VENDOR_ENV, raising=False)
        monkeypatch.setenv(POOL_URL_ENV, "https://pool.vendor.test")
        config = load_vault_config(self._vault(tmp_path, provider))

        source = classify_module._pass_inference_source(config, None, None)

        assert source == expected


class TestAMixedTierPassDialsTwoDestinations:
    """#1921: what the pass-wide label does, and does not, say.

    A pool-routed classification stage is the normal managed shape, and the
    router never shows the pool an INTIMATE fragment. So one pass over both
    tiers dials the pool *and* the local ``default``, and publishes one label.
    ``split_route`` (contract 0.61) is what says the label is not the whole of it.
    Both destinations here are real loopback listeners, so every claim below
    is about bytes that left the process. Each pass declares ``personal``: at
    ``open`` the pool is not shown the personal fragment at all (#1748).
    """

    @staticmethod
    def _vault(
        tmp_path: Path,
        ollama_url: str,
        *,
        tiers: tuple[str, ...] = ("personal", "intimate"),
        provider: str = "pool",
        classification: dict[str, bool] | None = None,
    ) -> Path:
        """Scaffold a vault holding one fragment of each of *tiers*.

        Args:
            tmp_path: The test's directory.
            ollama_url: The local runtime's address.
            tiers: The tiers to seed, one fragment each.
            provider: The ``classification`` stage's provider.
            classification: Overrides for the ``classification`` section.

        Returns:
            The vault root.
        """
        vault = tmp_path / "vault"
        notes = vault / "01-Fragments" / "Notes"
        notes.mkdir(parents=True)
        (vault / "00-Creek-Meta").mkdir(parents=True)
        data: dict[str, Any] = CreekConfig().model_dump(mode="json")
        data["vault_path"] = str(vault)
        data["llm"]["default"].update(model=PINNED_MODEL, ollama_url=ollama_url)
        data["llm"]["classification"] = {**data["llm"]["default"], "provider": provider}
        data["classification"].update(classification or {})
        vault.joinpath(*_CONFIG_SUBPATH).write_text(
            yaml.dump(data, sort_keys=False), encoding="utf-8"
        )
        bodies = {"personal": _PERSONAL_TEXT, "intimate": _INTIMATE_TEXT}
        for tier in tiers:
            post = frontmatter.Post(
                content=f"{bodies[tier]}\n",
                type="fragment",
                id=f"frag-{tier}",
                title=tier,
                source={"platform": "markdown", "author": "self"},
                privacy_tier=tier,
            )
            (notes / f"{tier}.md").write_text(frontmatter.dumps(post), encoding="utf-8")
        return vault

    def test_the_label_names_the_route_that_left_and_never_claims_local(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two destinations, one label, and ``split_route`` says there were two."""
        pool, local = _destinations(monkeypatch)
        with closing(pool), closing(local):
            result = classify_module.classify_tool(
                privacy_tier_ceiling=TierCeiling.PERSONAL,
                vault_path=self._vault(tmp_path, local.url),
            )

        assert result["status"] == "ok", result
        assert result["classified"] == 2, result
        assert ("POST", "/v1/generate") in pool.requests
        assert ("POST", "/api/generate") in local.requests
        to_pool, to_local = json.dumps(pool.bodies), json.dumps(local.bodies)
        assert _PERSONAL_TEXT in to_pool
        assert _INTIMATE_TEXT not in to_pool
        assert _INTIMATE_TEXT in to_local
        assert _PERSONAL_TEXT not in to_local
        assert result["inference_source"] == INFERENCE_SOURCE_POOL_CREEK
        assert result["split_route"] is True

    @pytest.mark.parametrize(
        ("tiers", "provider", "asked_pool", "asked_local", "split"),
        [
            pytest.param(("personal",), "pool", True, False, False, id="pool-alone"),
            pytest.param(("intimate",), "pool", False, True, True, id="intimate-alone"),
            pytest.param((), "pool", False, False, False, id="nothing-to-ask"),
            pytest.param(
                ("personal", "intimate"), "ollama", False, True, False, id="all-local"
            ),
        ],
    )
    def test_a_split_is_what_was_dialled_not_what_was_configured(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        tiers: tuple[str, ...],
        provider: str,
        *,
        asked_pool: bool,
        asked_local: bool,
        split: bool,
    ) -> None:
        """Each pool-routed vault *could* split; only a pass that did says so."""
        pool, local = _destinations(monkeypatch)
        with closing(pool), closing(local):
            result = classify_module.classify_tool(
                privacy_tier_ceiling=TierCeiling.PERSONAL,
                vault_path=self._vault(
                    tmp_path, local.url, tiers=tiers, provider=provider
                ),
            )

        assert result["status"] == "ok", result
        assert (("POST", "/v1/generate") in pool.requests) is asked_pool
        assert (("POST", "/api/generate") in local.requests) is asked_local
        assert result["split_route"] is split

    def test_a_weighted_pass_reports_its_split_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The weighted path asks through its own entry point, and is still seen."""
        pool, local = _destinations(monkeypatch)
        with closing(pool), closing(local):
            result = classify_module.classify_tool(
                privacy_tier_ceiling=TierCeiling.PERSONAL,
                vault_path=self._vault(
                    tmp_path,
                    local.url,
                    classification={"weighted_classification": True},
                ),
            )

        assert ("POST", "/v1/generate") in pool.requests
        assert ("POST", "/api/generate") in local.requests
        assert result["split_route"] is True

    def test_a_local_model_that_was_asked_and_failed_is_still_a_split(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The text left for the second route whether or not an answer came."""
        monkeypatch.setattr(LLMClassifier, "RETRY_DELAY", 0.0)
        pool, local = _destinations(monkeypatch, local_answer="not a verdict")
        with closing(pool), closing(local):
            result = classify_module.classify_tool(
                privacy_tier_ceiling=TierCeiling.PERSONAL,
                vault_path=self._vault(tmp_path, local.url),
            )

        assert result["llm_call_failed"] == 1, result
        assert _INTIMATE_TEXT in json.dumps(local.bodies)
        assert result["split_route"] is True

    @pytest.mark.parametrize("weighted", [False, True], ids=["plain", "weighted"])
    def test_a_writers_key_pass_whose_local_route_may_not_serve_is_not_split(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, weighted: bool
    ) -> None:
        """A ruled-out local model is never sent the INTIMATE text (#2362)."""
        answer = _WEIGHTED_VERDICT if weighted else _VERDICT
        pool, local = _destinations(
            monkeypatch, pool_answer=answer, local_answer=answer
        )
        with closing(pool), closing(local):
            vault = self._vault(
                tmp_path,
                local.url,
                classification={"weighted_classification": weighted},
            )
            config = load_vault_config(vault)
            stage = config.model_router.resolve("classification", NON_INTIMATE_ROUTE)
            summaries, saw_intimate = {}, {}
            for serves in (False, True):
                summaries[serves] = run_classify(
                    vault_path=vault,
                    config=config,
                    method="llm",
                    force=True,
                    request_scoped=RequestScopedClassifier(
                        provider=build_provider(stage),
                        config=stage,
                        intimate_route_serves=serves,
                    ),
                )
                saw_intimate[serves] = _INTIMATE_TEXT in json.dumps(local.bodies)

        assert summaries[False].llm_call_failed == 1
        assert summaries[False].classified == 1
        assert saw_intimate == {False: False, True: True}
        assert summaries[False].split_route is False
        assert summaries[True].split_route is True


class TestMinorGateEdges:
    """The two fail-closed edges of the field-level minor gate.

    Both are reachable only in principle from ``/v1`` — the version gate
    refuses a caller declaring nothing or declaring a minor this server does
    not serve, before any route runs — and both are pinned here anyway,
    because the gate's job is to be correct *without* relying on that
    ordering. A reordering of the middleware stack must not turn a withheld
    field into a served one.
    """

    @staticmethod
    def _request(headers: dict[str, str]) -> Request:
        """Return a bare ASGI request carrying *headers* and nothing else."""
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/reflections",
                "headers": [
                    (name.lower().encode(), value.encode())
                    for name, value in headers.items()
                ],
            }
        )

    def test_a_caller_declaring_no_minor_is_told_nothing(self) -> None:
        """No header is not "the newest client"; it is the oldest."""
        assert not declared_minor_at_least(self._request({}), PROVENANCE_SINCE_MINOR)

    def test_an_unparseable_minor_is_below_every_requirement(self) -> None:
        """``minor_at_least`` fails closed on junk, and this inherits that."""
        request = self._request({CONTRACT_VERSION_HEADER: "zero point nine"})
        assert not declared_minor_at_least(request, PROVENANCE_SINCE_MINOR)

    def test_the_current_minor_is_told(self) -> None:
        """The positive control, so the two refusals above are not vacuous."""
        request = self._request({CONTRACT_VERSION_HEADER: PROVENANCE_SINCE_MINOR})
        assert declared_minor_at_least(request, PROVENANCE_SINCE_MINOR)


class TestRequestBudget:
    """The deadline a handler bounds an out-of-process call by."""

    def test_a_context_with_no_deadline_layer_bounds_nothing(self) -> None:
        """``None`` rather than zero: no deadline is not an expired one."""
        assert RequestContext(request_id="r").remaining() is None

    def test_a_recorded_deadline_is_reported_as_the_time_left(self) -> None:
        """An instant in, a duration out, measured from now."""
        context = RequestContext(request_id="r", deadline=monotonic() + 5.0)
        remaining = context.remaining()
        assert remaining is not None
        assert 0 < remaining <= 5.0

    def test_a_spent_deadline_reports_a_non_positive_budget(self) -> None:
        """Which is what the pool boundary turns into a refusal to dial."""
        context = RequestContext(request_id="r", deadline=monotonic() - 1.0)
        remaining = context.remaining()
        assert remaining is not None
        assert remaining <= 0


class TestFragmentTierDeclaration:
    """A classification pass declares each fragment's own tier, or none.

    The pool contract's request shape carries the declared tier, so a
    pool-routed classification stage would otherwise refuse at the dial.
    :class:`creek.classify.classify_engine._PreparedFragment` carries
    ``pool_wire_tier(tier_of(fragment))`` and the classify call runs inside
    that declaration — per fragment, so the tier declared is the fragment's
    true one rather than the stricter of the two a shared classifier serves.
    """

    @pytest.mark.parametrize(
        "tier",
        list(PrivacyTier),
        ids=[tier.value for tier in PrivacyTier],
    )
    def test_every_privacy_tier_either_has_one_wire_spelling_or_none(
        self, tier: PrivacyTier
    ) -> None:
        """``intimate`` and ``unclassified`` have none, and that is the point.

        A fragment the pool contract cannot name leaves the declaration empty,
        so a dial from its classifier refuses rather than carrying a guess.
        The chokepoint has already routed such a fragment locally; this is the
        defence-in-depth layer.
        """
        spelled = pool_wire_tier(tier)
        if tier in {PrivacyTier.OPEN, PrivacyTier.PERSONAL}:
            assert spelled == tier.value
        else:
            assert spelled is None

    def test_a_prepared_fragment_declares_nothing_by_default(self) -> None:
        """The default is the fail-closed one, not ``open``.

        A future caller that forgets the keyword inherits "declare nothing" rather than
        "declare the most permissive tier".
        """
        assert _PreparedFragment.__dataclass_fields__["pool_tier"].default is None
