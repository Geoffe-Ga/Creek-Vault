"""``POST /v1/links`` on the writer's relayed key (#2154, contract 0.46).

A managed vault ships no local embedding model and no shared pool is live, so
until this change every embedding-backed link stage answered
``inference_unavailable``. The owner's decision: link by meaning on the
writer's own key in the meantime. These tests pin the four things that must
stay true together, the same four ``tests/test_request_scoped_byok.py`` pins
for classification:

1. **It works.** An OpenAI key embeds OPEN and PERSONAL titles and the stage
   succeeds; vectors are tagged with the route and the model id.
2. **INTIMATE never leaves.** Its title never reaches the vendor; it is
   skipped and counted in the result, not failed.
3. **Nothing stands in.** No pool, no usable key: the stage refuses
   ``inference_unavailable``; a refused key is ``request_key_rejected``.
4. **The key goes nowhere.** A canary key is swept from the responses, the
   logs, the vault, its audit trail and the job record.

The real ``openai`` SDK runs end to end; only its socket is replaced.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Final

import httpx
import openai
import pytest
import yaml

from creek.classify.llm.consent import CLOUD_CONSENT_ENV, MANAGED_VAULT_ENV
from creek.classify.llm.local_boundary import LOOPBACK_ONLY_ENV
from creek.classify.llm.request_key import RequestKey
from creek.classify.llm.request_key_embeddings import (
    MAX_BATCH_CHARS,
    MAX_BATCH_ITEMS,
    OPENAI_EMBEDDING_DIMENSIONS,
    OPENAI_EMBEDDING_MODEL,
    RequestKeyEmbedder,
    parse_answer,
    plan_batches,
    request_key_embedder,
)
from creek.config import CreekConfig
from creek.link.embeddings import embeddings_cache_path
from creek_mcp import grounding_route
from creek_mcp.api.routes import PROVIDER_HEADER, PROVIDER_KEY_HEADER
from creek_mcp.httpapi import pipeline as pipeline_module
from tests.v1_api_support import (
    CAPABILITIES_PATH,
    LINKS_PATH,
    build_app,
    headers,
    seed_vault,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from starlette.testclient import TestClient

CANARY_KEY: Final[str] = "sk-proj-CANARYlinkKEY2154zzQQ-never-stored"
"""The writer's OpenAI key. Distinctive, so any substring sweep is unambiguous."""

OPERATOR_KEY: Final[str] = "sk-proj-OPERATORkeyMUSTneverLINK2154"
"""The operator's own key, present in the environment and never used."""

_MINOR: Final[str] = "0.46"
_BELOW: Final[str] = "0.45"

_OPEN_TITLE: Final[str] = "zz-open-2154 a walk by the river"
_PERSONAL_TITLE: Final[str] = "zz-personal-2154 what my brother said"
_INTIMATE_TITLE: Final[str] = "zz-intimate-2154 the thing I never told"

_HTTP_OK: Final[int] = 200
_HTTP_ACCEPTED: Final[int] = 202
_HTTP_UNPROCESSABLE: Final[int] = 422
_HTTP_FAILED_DEPENDENCY: Final[int] = 424
_HTTP_UNAVAILABLE: Final[int] = 503


def _vector(text: str) -> list[float]:
    """Return a deterministic unit-ish vector for *text*."""
    seed = hashlib.sha256(text.encode()).digest()
    return [
        ((seed[i % len(seed)] / 255.0) - 0.5)
        for i in range(OPENAI_EMBEDDING_DIMENSIONS)
    ]


class _Vendor:
    """A fake OpenAI embeddings API behind the real SDK, recording requests."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, status: int = _HTTP_OK
    ) -> None:
        self.requests: list[httpx.Request] = []
        self._status = status
        real = openai.OpenAI
        transport = httpx.MockTransport(self._answer)

        def _openai(**kwargs: Any) -> openai.OpenAI:
            return real(
                http_client=httpx.Client(transport=transport), max_retries=0, **kwargs
            )

        monkeypatch.setattr(openai, "OpenAI", _openai)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._status != _HTTP_OK:
            quoted = f"Incorrect API key provided: {CANARY_KEY[:6]}***{CANARY_KEY[-6:]}"
            return httpx.Response(self._status, json={"error": {"message": quoted}})
        texts = json.loads(request.content)["input"]
        return httpx.Response(
            _HTTP_OK,
            json={
                "object": "list",
                "model": OPENAI_EMBEDDING_MODEL,
                "data": [
                    {"object": "embedding", "index": i, "embedding": _vector(t)}
                    for i, t in enumerate(texts)
                ],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )

    def texts_sent(self) -> list[str]:
        """Return every input text the vendor received."""
        return [t for r in self.requests for t in json.loads(r.content)["input"]]

    def keys_sent(self) -> set[str]:
        """Return the credentials the vendor was shown."""
        return {
            r.headers.get("authorization", "").removeprefix("Bearer ")
            for r in self.requests
        }


def _key_headers(
    provider: str = "openai", *, minor: str = _MINOR, **kwargs: Any
) -> dict[str, str]:
    """Return ``/v1`` headers carrying a request-scoped key."""
    return {
        **headers(minor=minor, **kwargs),
        PROVIDER_HEADER: provider,
        PROVIDER_KEY_HEADER: CANARY_KEY,
    }


def _fragment(vault: Path, name: str, title: str, tier: str) -> None:
    """Write one tiered fragment whose embedding text is *title*."""
    import frontmatter

    notes = vault / "01-Fragments" / "Notes"
    notes.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(
        content=f"Body of {name}.",
        type="fragment",
        id=name,
        title=title,
        source={"platform": "journal", "author": "self"},
        privacy_tier=tier,
    )
    (notes / f"{name}.md").write_text(frontmatter.dumps(post), encoding="utf-8")


def _no_local_model(*_args: object, **_kwargs: object) -> object:
    """Fail the way the managed image's absent ``embeddings`` extra does.

    Raises:
        OSError: Always.
    """
    msg = "no local model on this image"
    raise OSError(msg)


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A managed vault with no local embedding model and no pool."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CREEK_CONFIG", raising=False)
    monkeypatch.delenv("CREEK_POOL_URL", raising=False)
    monkeypatch.setenv(MANAGED_VAULT_ENV, "1")
    monkeypatch.setenv(LOOPBACK_ONLY_ENV, "1")
    monkeypatch.setenv("OPENAI_API_KEY", OPERATOR_KEY)
    monkeypatch.setenv(CLOUD_CONSENT_ENV, "1")
    monkeypatch.setattr(
        "creek.link.embeddings._load_sentence_transformer", _no_local_model
    )
    # The managed CPU pacer holds a job to a 6.25% duty cycle; these tests
    # assert what is sent and recorded, not how fast.
    monkeypatch.setattr(pipeline_module, "_job_pacer", lambda: None)
    vault = seed_vault(tmp_path / "vault")
    data: dict[str, Any] = CreekConfig().model_dump(mode="json")
    data["vault_path"] = str(vault)
    (vault / "00-Creek-Meta" / "creek_config.yaml").write_text(
        yaml.dump(data, sort_keys=False), encoding="utf-8"
    )
    _fragment(vault, "open-note", _OPEN_TITLE, "open")
    _fragment(vault, "personal-note", _PERSONAL_TITLE, "personal")
    _fragment(vault, "intimate-note", _INTIMATE_TITLE, "intimate")
    return vault


@pytest.fixture
def every_log(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Capture every logger at DEBUG, the SDK's and httpx's included."""
    caplog.set_level(logging.DEBUG)
    for name in ("openai", "httpx", "httpcore", "creek", "creek_mcp"):
        caplog.set_level(logging.DEBUG, logger=name)
    yield caplog


@pytest.fixture
def http(managed: Path) -> Iterator[TestClient]:
    """Yield a client over the managed vault."""
    from starlette.testclient import TestClient

    with TestClient(build_app(vault_path=managed)) as opened:
        yield opened


def _await_job(http: TestClient, job_id: str) -> dict[str, Any]:
    """Poll one job, bounded, to a terminal state."""
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        body: dict[str, Any] = http.get(
            f"/v1/jobs/{job_id}", headers=headers(minor=_MINOR)
        ).json()
        if body["state"] in {"succeeded", "failed"}:
            return body
        time.sleep(0.01)
    pytest.fail("link job did not finish")


def _assert_canary_absent(
    root: Path, caplog: pytest.LogCaptureFixture, *bodies: str
) -> None:
    """The key is in no response, no log record and no file under *root*."""
    for body in bodies:
        assert CANARY_KEY not in body
    assert CANARY_KEY not in caplog.text
    for record in caplog.records:
        assert CANARY_KEY not in record.getMessage()
    for path in root.rglob("*"):
        if path.is_file():
            assert CANARY_KEY.encode() not in path.read_bytes(), path


def _embeddings_job(http: TestClient, **kwargs: Any) -> tuple[str, dict[str, Any]]:
    """Queue one keyed embeddings job and await it; return both bodies."""
    accepted = http.post(
        LINKS_PATH, json={"method": "embeddings"}, headers=_key_headers(**kwargs)
    )
    assert accepted.status_code == _HTTP_ACCEPTED, accepted.text
    return accepted.text, _await_job(http, accepted.json()["job_id"])


# --------------------------------------------------------------------------- #
# It works, and INTIMATE never leaves
# --------------------------------------------------------------------------- #


def test_an_embeddings_job_links_on_the_writers_key_and_never_sends_intimate(
    tmp_path: Path,
    http: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    every_log: pytest.LogCaptureFixture,
) -> None:
    """OPEN and PERSONAL titles go to the vendor; INTIMATE is skipped and counted."""
    vendor = _Vendor(monkeypatch)

    accepted, terminal = _embeddings_job(http, ceiling="personal")

    assert terminal["state"] == "succeeded", terminal
    assert terminal["result"]["fragment_count"] == 3
    assert terminal["result"]["intimate_skipped"] == 1
    assert sorted(vendor.texts_sent()) == sorted([_OPEN_TITLE, _PERSONAL_TITLE])
    assert _INTIMATE_TITLE not in json.dumps(
        [r.content.decode() for r in vendor.requests]
    )
    assert vendor.keys_sent() == {CANARY_KEY}
    _assert_canary_absent(tmp_path, every_log, accepted, json.dumps(terminal))


def test_cache_rows_are_tagged_with_the_route_and_model(
    managed: Path, http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later move to the pool or a local model re-embeds instead of mixing spaces."""
    import pyarrow.parquet as pq

    _Vendor(monkeypatch)
    _embeddings_job(http)

    rows = pq.read_table(embeddings_cache_path(managed)).to_pylist()
    assert {row["fragment_id"] for row in rows} == {"open-note", "personal-note"}
    assert {row["route"] for row in rows} == {"request_key:openai"}
    assert {row["model_name"] for row in rows} == {OPENAI_EMBEDDING_MODEL}


def test_a_synchronous_cluster_stage_uses_the_key_too(
    tmp_path: Path,
    http: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    every_log: pytest.LogCaptureFixture,
) -> None:
    """``eddies`` answers ``200`` with the skip count, on the writer's key."""
    vendor = _Vendor(monkeypatch)

    response = http.post(LINKS_PATH, json={"method": "eddies"}, headers=_key_headers())

    assert response.status_code == _HTTP_OK, response.text
    assert response.json()["intimate_skipped"] == 1
    assert _INTIMATE_TITLE not in vendor.texts_sent()
    assert vendor.keys_sent() == {CANARY_KEY}
    _assert_canary_absent(tmp_path, every_log, response.text)


# --------------------------------------------------------------------------- #
# Nothing stands in
# --------------------------------------------------------------------------- #


def test_an_anthropic_key_embeds_nothing_and_the_job_is_inference_unavailable(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anthropic has no embeddings API; with no pool there is no route."""
    vendor = _Vendor(monkeypatch)

    _accepted, terminal = _embeddings_job(http, provider="anthropic")

    assert terminal["state"] == "failed"
    assert terminal["failure_code"] == "inference_unavailable"
    assert vendor.requests == []


def test_a_keyless_job_is_still_inference_unavailable(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's key in the environment is never spent on a link pass."""
    vendor = _Vendor(monkeypatch)
    accepted = http.post(
        LINKS_PATH, json={"method": "embeddings"}, headers=headers(minor=_MINOR)
    )

    terminal = _await_job(http, accepted.json()["job_id"])

    assert terminal["failure_code"] == "inference_unavailable"
    assert vendor.requests == []


def test_a_caller_below_the_minor_has_its_key_ignored(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``0.45`` caller's vendored contract has no key on this route."""
    vendor = _Vendor(monkeypatch)

    accepted = http.post(
        LINKS_PATH, json={"method": "embeddings"}, headers=_key_headers(minor=_BELOW)
    )
    terminal = _await_job(http, accepted.json()["job_id"])

    assert terminal["failure_code"] == "inference_unavailable"
    assert vendor.requests == []


def test_a_self_connected_vault_ignores_a_key(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the managed marker the writer's key is never spent."""
    monkeypatch.delenv(MANAGED_VAULT_ENV)
    vendor = _Vendor(monkeypatch)

    _accepted, terminal = _embeddings_job(http)

    assert terminal["failure_code"] == "inference_unavailable"
    assert vendor.requests == []


def test_a_malformed_key_is_invalid_request_before_any_work(
    http: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    every_log: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """A vendor the vault does not take is refused ``422``, echoing nothing."""
    vendor = _Vendor(monkeypatch)

    response = http.post(
        LINKS_PATH, json={"method": "eddies"}, headers=_key_headers("gemini")
    )

    assert response.status_code == _HTTP_UNPROCESSABLE
    assert response.json()["code"] == "invalid_request"
    assert vendor.requests == []
    _assert_canary_absent(tmp_path, every_log, response.text)


# --------------------------------------------------------------------------- #
# A refused key
# --------------------------------------------------------------------------- #


def test_a_rejected_key_fails_the_job_request_key_rejected(
    tmp_path: Path,
    http: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    every_log: pytest.LogCaptureFixture,
) -> None:
    """A ``401`` stops the pass at once; the vendor's message never travels."""
    vendor = _Vendor(monkeypatch, status=401)

    accepted, terminal = _embeddings_job(http)

    assert terminal["state"] == "failed"
    assert terminal["failure_code"] == "request_key_rejected"
    assert len(vendor.requests) == 1
    _assert_canary_absent(tmp_path, every_log, accepted, json.dumps(terminal))


def test_a_rejected_key_on_a_synchronous_stage_is_424(
    tmp_path: Path,
    http: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    every_log: pytest.LogCaptureFixture,
) -> None:
    """``eddies`` answers the published ``424 request_key_rejected``."""
    _Vendor(monkeypatch, status=403)

    response = http.post(LINKS_PATH, json={"method": "eddies"}, headers=_key_headers())

    assert response.status_code == _HTTP_FAILED_DEPENDENCY, response.text
    assert response.json()["code"] == "request_key_rejected"
    _assert_canary_absent(tmp_path, every_log, response.text)


# --------------------------------------------------------------------------- #
# The route order, the handshake and the wire window
# --------------------------------------------------------------------------- #


def test_a_configured_pool_wins_over_the_key(
    managed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``link_embedder`` resolves the pool first, then the key."""
    pool = object()
    monkeypatch.setattr(grounding_route, "grounding_embedder", lambda *_a, **_k: pool)
    router = CreekConfig().model_router
    key = RequestKey("openai", CANARY_KEY)

    assert grounding_route.link_embedder(router, key) is pool


def test_with_no_pool_an_admitted_openai_key_is_the_route(managed: Path) -> None:
    """No pool pinned: the writer's OpenAI key embeds; an Anthropic key does not."""
    router = CreekConfig().model_router

    keyed = grounding_route.link_embedder(router, RequestKey("openai", CANARY_KEY))
    anthropic_keyed = grounding_route.link_embedder(
        router, RequestKey("anthropic", CANARY_KEY)
    )

    assert isinstance(keyed, RequestKeyEmbedder)
    assert anthropic_keyed is None
    assert grounding_route.link_embedder(router) is None


def test_the_handshake_names_the_embedding_key_vendors(http: TestClient) -> None:
    """``embedding_request_key_providers`` from 0.46, absent before it."""
    current = http.get(CAPABILITIES_PATH, headers=headers(minor=_MINOR)).json()
    older = http.get(CAPABILITIES_PATH, headers=headers(minor=_BELOW)).json()

    assert current["embedding_request_key_providers"] == ["openai"]
    assert "embedding_request_key_providers" not in older


def test_a_self_connected_handshake_names_no_embedding_key_vendor(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A vault that ignores request keys advertises none."""
    monkeypatch.delenv(MANAGED_VAULT_ENV)

    body = http.get(CAPABILITIES_PATH, headers=headers(minor=_MINOR)).json()

    assert body["embedding_request_key_providers"] == []


def test_the_skip_count_is_withheld_from_an_older_caller(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``0.45`` caller's closed ``LinkResponse`` has no ``intimate_skipped``.

    The tool's answer is fixed so the projection by minor is all that varies:
    ``temporal``, the stage this used to drive, was deleted in #2159 and every
    remaining synchronous stage embeds. ``names_pending`` (0.47) is withheld
    from both minors here.
    """
    _Vendor(monkeypatch)
    monkeypatch.setattr(
        pipeline_module,
        "link_tool",
        lambda **_kwargs: {
            "status": "ok",
            "tool": "creek.link",
            "tier_ceiling": "open",
            "method": "eddies",
            "fragment_count": 0,
            "link_count": 0,
            "largest_cluster_fragments": 0,
            "clusters_split": 0,
            "oversized_discarded": 0,
            "intimate_skipped": 0,
            "names_pending": 0,
        },
    )

    older = http.post(
        LINKS_PATH, json={"method": "eddies"}, headers=headers(minor=_BELOW)
    )
    current = http.post(
        LINKS_PATH, json={"method": "eddies"}, headers=headers(minor=_MINOR)
    )

    assert older.status_code == current.status_code == _HTTP_OK
    assert "intimate_skipped" not in older.json()
    assert current.json()["intimate_skipped"] == 0
    assert "names_pending" not in older.json()
    assert "names_pending" not in current.json()


def test_the_skip_count_is_withheld_from_an_older_job_reader(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored result keeps the count; a ``0.45`` reader is not shown it."""
    _Vendor(monkeypatch)
    _accepted, terminal = _embeddings_job(http)

    older = http.get(
        f"/v1/jobs/{terminal['job_id']}", headers=headers(minor=_BELOW)
    ).json()

    assert "intimate_skipped" not in older["result"]
    assert terminal["result"]["intimate_skipped"] == 1


# --------------------------------------------------------------------------- #
# The client's own edges
# --------------------------------------------------------------------------- #


def test_a_vendor_with_no_embeddings_api_builds_no_embedder() -> None:
    """Only OpenAI has one."""
    assert request_key_embedder(RequestKey("anthropic", CANARY_KEY)) is None
    assert isinstance(
        request_key_embedder(RequestKey("openai", CANARY_KEY)), RequestKeyEmbedder
    )


def test_every_item_refused_builds_no_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """An all-INTIMATE batch dials nothing."""
    vendor = _Vendor(monkeypatch)
    embedder = RequestKeyEmbedder(RequestKey("openai", CANARY_KEY))

    assert embedder.embed([("secret", "intimate"), ("untiered", None)]) == [None, None]
    assert vendor.requests == []


def test_an_unusable_answer_stops_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """A vector of the wrong length discards its batch and sends no more."""
    real = openai.OpenAI
    sent: list[httpx.Request] = []

    def _short(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        texts = json.loads(request.content)["input"]
        data = [
            {"object": "embedding", "index": i, "embedding": [0.0]}
            for i, _ in enumerate(texts)
        ]
        return httpx.Response(
            _HTTP_OK,
            json={
                "object": "list",
                "model": "m",
                "data": data,
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )

    monkeypatch.setattr(
        openai,
        "OpenAI",
        lambda **kw: real(
            http_client=httpx.Client(transport=httpx.MockTransport(_short)),
            max_retries=0,
            **kw,
        ),
    )
    embedder = RequestKeyEmbedder(RequestKey("openai", CANARY_KEY))
    items = [(f"t{i}", "open") for i in range(MAX_BATCH_ITEMS + 1)]

    assert embedder.embed(items) == [None] * len(items)
    assert len(sent) == 1


def test_a_transport_failure_stops_the_pass_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vendor ``500`` is no vector, not a rejected key."""
    vendor = _Vendor(monkeypatch, status=500)
    embedder = RequestKeyEmbedder(RequestKey("openai", CANARY_KEY))

    assert embedder.embed([("a", "open")]) == [None]
    assert len(vendor.requests) == 1


@pytest.mark.parametrize(
    "answer",
    [
        {"data": "nope"},
        {"data": []},
        {"data": [{"index": True, "embedding": []}]},
        {"data": [{"index": 5, "embedding": []}]},
        {"data": [{"index": 0, "embedding": "x"}]},
        {"data": [{"index": 0, "embedding": ["x"] * OPENAI_EMBEDDING_DIMENSIONS}]},
        {
            "data": [
                {"index": 0, "embedding": [float("nan")] * OPENAI_EMBEDDING_DIMENSIONS}
            ]
        },
        {"data": [{"index": 0, "embedding": [True] * OPENAI_EMBEDDING_DIMENSIONS}]},
    ],
    ids=[
        "not-a-list",
        "short",
        "bool-index",
        "out-of-range",
        "not-a-vector",
        "not-numbers",
        "nan",
        "bools",
    ],
)
def test_parse_answer_discards_anything_unusable(answer: dict[str, Any]) -> None:
    """Nothing partial is returned."""
    from types import SimpleNamespace

    rows = answer["data"]
    shaped = SimpleNamespace(
        data=[SimpleNamespace(**row) for row in rows]
        if isinstance(rows, list)
        else rows
    )
    assert parse_answer(shaped, 1) is None


def test_parse_answer_refuses_a_repeated_index() -> None:
    """Two rows for one text discard the answer."""
    from types import SimpleNamespace

    row = SimpleNamespace(index=0, embedding=[0.0] * OPENAI_EMBEDDING_DIMENSIONS)
    assert parse_answer(SimpleNamespace(data=[row, row]), 2) is None


def test_batches_respect_both_caps() -> None:
    """Items and characters both close a batch; an oversized text goes alone."""
    texts = ["a"] * (MAX_BATCH_ITEMS + 1) + ["b" * (MAX_BATCH_CHARS + 1), "c"]

    batches = plan_batches(texts, list(range(len(texts))))

    assert [len(batch) for batch in batches] == [MAX_BATCH_ITEMS, 1, 1, 1]
    assert plan_batches([], []) == []
