"""A classify pass's work per fragment is bounded (incident 2026-11-29).

The managed vault that went offline on 2026-11-29 is a ``shared-cpu-1x``
Machine guaranteed 6.25% of one core. A whole-vault classify job spent its
burst balance within minutes and throttled every ``/v1`` request behind it.
Profiling the real job path found three pieces of repeated work, each one a
cost that grew with the corpus or was paid again for every fragment:

* the rules pre-pass ran one full-body regex scan **per keyword-table entry**
  — about 950 scans of every fragment's body, over half the pass's CPU;
* every model dial built a fresh TLS context, re-parsing a whole CA bundle
  (~70 ms of CPU each on the vault image's OpenSSL 3.0);
* the praxis post-pass re-read and re-parsed every fragment's header after
  the loop had just written each of them — a second corpus walk, ~44% of the
  pass's CPU.

And nothing held the pass to the shared core's budget. Each test below counts
the repeated work directly, so it fails on the code that paid it.
"""

from __future__ import annotations

import cProfile
import pstats
import re
import ssl
from typing import TYPE_CHECKING, Any

import frontmatter
import pytest

from creek._pacing import MANAGED_VAULT_CPU_DUTY_CYCLE, CpuPacer
from creek.classify import classify_engine, praxis_writer, rules
from creek.classify.llm import local_boundary, pool_boundary
from creek.classify.rules import RuleClassifier
from creek.config import CreekConfig
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek_mcp.httpapi import memory_headroom
from creek_mcp.httpapi import pipeline as pipeline_module
from tests.v1_api_support import (
    CLASSIFICATIONS_PATH,
    UPLOAD_PATH,
    client,
    headers,
    seed_vault,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_PLAIN_BODY = "The kettle sat on the stove while the afternoon went grey. " * 40
"""Prose that names no signal word of any rules table."""


def _pattern_scans(call: Callable[[], object]) -> int:
    """Return how many regex scans (``findall``/``search``) *call* performed.

    Counted with :mod:`cProfile`, which records C-level method calls, so the
    count is the same whether the code calls ``re.findall`` or a compiled
    pattern's own method.
    """
    profile = cProfile.Profile()
    profile.enable()
    try:
        call()
    finally:
        profile.disable()
    stats = pstats.Stats(profile)
    return sum(
        row[1]
        for (_file, _line, name), row in stats.stats.items()  # type: ignore[attr-defined]  # no issue: pstats.Stats.stats is untyped
        if "re.Pattern" in name and ("findall" in name or "search" in name)
    )


def _reference_count(text: str, keywords: list[str]) -> int:
    """The keyword counter exactly as it stood before the fix."""
    count = 0
    for keyword in keywords:
        escaped = re.escape(keyword)
        count += len(re.findall(rf"\b{escaped}\b", text, re.IGNORECASE))
    return count


def _every_keyword_table() -> list[list[str]]:
    """Return every keyword list the rules module scores against."""
    tables: list[list[str]] = []
    for value in vars(rules).values():
        if isinstance(value, dict):
            tables.extend(
                keywords
                for keywords in value.values()
                if isinstance(keywords, list)
                and all(isinstance(k, str) for k in keywords)
            )
    return tables


class TestKeywordMatcher:
    """The rules pre-pass no longer rescans the body once per keyword."""

    def test_a_body_with_no_signal_words_costs_a_bounded_number_of_scans(
        self,
    ) -> None:
        """Before the fix this was ~950 full-body scans for one fragment.

        The bound is deliberately not zero: the voice and praxis matchers run
        a handful of fixed patterns of their own. It is far below one scan
        per table entry, which is what grew with the tables and cost the pass
        over half its CPU.
        """
        fragment = Fragment(
            id="frag-000000000001",
            title="tea",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        )
        table_entries = sum(len(t) for t in _every_keyword_table())

        scans = _pattern_scans(
            lambda: RuleClassifier().classify(fragment, content=_PLAIN_BODY)
        )

        assert table_entries > 300
        assert scans <= 20

    @pytest.mark.parametrize(
        "text",
        [
            "",
            _PLAIN_BODY,
            "I know I KNOW i know. This is clearly the truth is, absolutely.",
            "power empower Power-With powerful power",
            "i am certain i am certain i am",
            # Non-ASCII text keeps the full scan: under re.IGNORECASE the
            # Kelvin sign matches ``k`` and the long s matches ``s``, which a
            # lower-cased substring test would miss.
            f"I {chr(0x212A)}now this is {chr(0x17F)}ettled, clearly.",
            f"Caf{chr(0xE9)} {chr(0xFC)}ber {chr(0x130)}stanbul i know",
        ],
        ids=["empty", "plain", "repeats", "boundaries", "overlap", "kelvin", "latin"],
    )
    def test_counts_are_unchanged_for_every_table(self, text: str) -> None:
        """Every table scores every text exactly as the per-keyword scan did."""
        for keywords in _every_keyword_table():
            assert rules._count_keyword_matches(text, keywords) == _reference_count(
                text, keywords
            ), keywords


class TestTlsTrustIsBuiltOnce:
    """A dial reuses its CA context instead of re-parsing the bundle."""

    def _count_builds(self, monkeypatch: pytest.MonkeyPatch) -> list[object]:
        built: list[object] = []
        real = ssl.create_default_context

        def _counting(*args: Any, **kwargs: Any) -> ssl.SSLContext:
            built.append(kwargs)
            return real(*args, **kwargs)

        monkeypatch.setattr(local_boundary.ssl, "create_default_context", _counting)
        return built

    def test_every_pool_dial_shares_one_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fifty dials, one bundle parse — the per-dial ~70 ms is gone."""
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)
        built = self._count_builds(monkeypatch)

        # Held, not just ``id()``-ed: a freed context's id can be reused.
        contexts = [pool_boundary._pool_verify() for _ in range(50)]

        assert all(context is contexts[0] for context in contexts)
        assert len(built) == 1

    def test_a_changed_ca_environment_builds_a_new_context(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The cache is keyed by the variables, so an operator's CA still lands."""
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)
        default = pool_boundary._pool_verify()
        monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))

        private = pool_boundary._pool_verify()

        assert private is not default
        assert private is pool_boundary._pool_verify()

    def test_every_ollama_and_enclave_client_shares_one_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``True`` made httpx rebuild its certifi context per per-call client."""
        for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
            monkeypatch.delenv(name, raising=False)
        built: list[object] = []
        real = local_boundary.httpx.create_ssl_context

        def _counting(**kwargs: Any) -> ssl.SSLContext:
            built.append(kwargs)
            return real(**kwargs)

        monkeypatch.setattr(local_boundary.httpx, "create_ssl_context", _counting)

        trusts = [local_boundary.environment_ca_trust() for _ in range(50)]

        assert all(isinstance(trust, ssl.SSLContext) for trust in trusts)
        assert all(trust is trusts[0] for trust in trusts)
        assert len(built) == 1


def _seed_fragments(vault: Path, count: int, *, explicit: int = 0) -> None:
    """Write *count* untiered-free fragments, the first *explicit* of them praxis."""
    notes = vault / "01-Fragments" / "Notes"
    notes.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        metadata: dict[str, Any] = {
            "type": "fragment",
            "id": f"frag-{index:04d}",
            "title": f"note {index}",
            "privacy_tier": "personal",
            "source": {"platform": "markdown", "author": "self"},
        }
        if index < explicit:
            metadata["praxis_potential"] = "explicit"
            metadata["praxis_type"] = "habit"
        post = frontmatter.Post(content=f"{_PLAIN_BODY} entry {index}", **metadata)
        (notes / f"n{index:04d}.md").write_text(frontmatter.dumps(post), "utf-8")


class TestPraxisPostPass:
    """The post-pass reads the candidates the loop found, not the corpus."""

    def _header_reads(self, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
        reads: list[Path] = []
        real = praxis_writer.read_header_meta

        def _counting(path: Path) -> dict[str, object]:
            reads.append(path)
            return real(path)

        monkeypatch.setattr(praxis_writer, "read_header_meta", _counting)
        return reads

    @pytest.mark.parametrize("corpus", [10, 40])
    def test_header_reads_do_not_grow_with_the_corpus(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, corpus: int
    ) -> None:
        """Before the fix the post-pass re-parsed all *corpus* headers."""
        vault = seed_vault(tmp_path / "vault")
        _seed_fragments(vault, corpus, explicit=2)
        reads = self._header_reads(monkeypatch)

        summary = classify_engine.run_classify(
            vault_path=vault, config=CreekConfig(), method="rules", force=False
        )

        assert summary.total == corpus or summary.classified == corpus
        assert reads == []
        assert summary.praxis_written == 2

    def test_a_preserved_explicit_fragment_still_gets_its_page(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A fragment the resume short-circuit skips is still a candidate."""
        vault = seed_vault(tmp_path / "vault")
        _seed_fragments(vault, 3, explicit=1)
        target = vault / "01-Fragments" / "Notes" / "n0000.md"
        post = frontmatter.load(str(target))
        post.metadata["classification_method"] = "manual"
        target.write_text(frontmatter.dumps(post), "utf-8")
        reads = self._header_reads(monkeypatch)

        summary = classify_engine.run_classify(
            vault_path=vault, config=CreekConfig(), method="rules", force=False
        )

        assert summary.preserved_manual == 1
        assert summary.praxis_written == 1
        assert reads == []


class _FakeClock:
    """A CPU clock and a wall clock the test advances by hand."""

    def __init__(self) -> None:
        self.cpu = 0.0
        self.wall = 0.0
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.wall += seconds

    def pacer(self, duty: float, **kwargs: float) -> CpuPacer:
        return CpuPacer(
            duty,
            cpu_clock=lambda: self.cpu,
            wall_clock=lambda: self.wall,
            sleep=self.sleep,
            **kwargs,
        )


class TestCpuPacer:
    """The pass is held to a share of one core, whatever its per-item cost."""

    def test_a_cpu_bound_loop_is_held_to_its_duty_cycle(self) -> None:
        """Ten ms of CPU per item at 5% duty means ~200 ms of wall per item."""
        clock = _FakeClock()
        pacer = clock.pacer(0.05)
        for _ in range(100):
            clock.cpu += 0.010
            clock.wall += 0.010
            pacer.pace()

        assert clock.cpu / clock.wall == pytest.approx(0.05, rel=0.01)

    def test_a_network_bound_loop_is_never_slowed(self) -> None:
        """Waiting on the model costs no CPU, so nothing is owed."""
        clock = _FakeClock()
        pacer = clock.pacer(0.05)
        for _ in range(100):
            clock.cpu += 0.001
            clock.wall += 0.5
            pacer.pace()

        assert clock.slept == []

    def test_idle_credit_cannot_be_spent_as_a_burst(self) -> None:
        """A long quiet window resets, so the next burst is paced at once."""
        clock = _FakeClock()
        pacer = clock.pacer(0.05, window_seconds=10.0)
        clock.wall += 60.0
        pacer.pace()
        clock.cpu += 1.0
        clock.wall += 1.0

        assert pacer.pace() > 0.0

    def test_one_sleep_is_capped_so_the_pass_always_progresses(self) -> None:
        """Other threads' CPU can never stall the pass indefinitely."""
        clock = _FakeClock()
        pacer = clock.pacer(0.05, max_sleep_seconds=5.0)
        clock.cpu += 100.0

        assert pacer.pace() == 5.0

    @pytest.mark.parametrize("duty", [0.0, -0.1, 1.5])
    def test_a_duty_cycle_outside_the_unit_interval_is_refused(
        self, duty: float
    ) -> None:
        """A zero or negative budget would never let the pass finish."""
        with pytest.raises(ValueError, match="duty_cycle"):
            CpuPacer(duty)

    def test_the_engine_paces_after_every_fragment(self, tmp_path: Path) -> None:
        """``run_classify`` consults the pacer once per file it processes."""
        vault = seed_vault(tmp_path / "vault")
        _seed_fragments(vault, 7)
        calls: list[int] = []

        class _Counting(CpuPacer):
            def pace(self) -> float:
                calls.append(1)
                return 0.0

        classify_engine.run_classify(
            vault_path=vault,
            config=CreekConfig(),
            method="rules",
            force=False,
            pacer=_Counting(1.0),
        )

        assert len(calls) == 7


class TestManagedVaultJob:
    """The ``/v1`` job worker paces a managed vault's pass, and only there."""

    @pytest.mark.parametrize("managed", [True, False], ids=["managed", "self-hosted"])
    def test_the_job_carries_a_pacer_only_on_a_managed_vault(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, managed: bool
    ) -> None:
        """A self-hosted operator sized their own machine; leave it unpaced."""
        if managed:
            monkeypatch.setenv("CREEK_MANAGED_VAULT", "1")
        else:
            monkeypatch.delenv("CREEK_MANAGED_VAULT", raising=False)
        seen: list[object] = []

        def _capture(**kwargs: object) -> dict[str, object]:
            seen.append(kwargs.get("pacer"))
            return {"status": "refused", "reason": "captured"}

        monkeypatch.setattr(pipeline_module, "classify_tool", _capture)
        vault = seed_vault(tmp_path / "vault")
        with client(vault_path=vault) as api:
            accepted = api.post(
                CLASSIFICATIONS_PATH, json={"method": "llm"}, headers=headers()
            )
            job_id = accepted.json()["job_id"]
            for _ in range(200):
                state = api.get(f"/v1/jobs/{job_id}", headers=headers()).json()
                if state["state"] in {"succeeded", "failed"}:
                    break

        assert len(seen) == 1
        if managed:
            assert isinstance(seen[0], CpuPacer)
            assert seen[0].duty_cycle == MANAGED_VAULT_CPU_DUTY_CYCLE
        else:
            assert seen[0] is None

    def test_the_managed_duty_cycle_fits_under_the_shared_core_baseline(
        self,
    ) -> None:
        """``shared-cpu-1x`` guarantees 6.25%; the pass must leave headroom."""
        assert 0.0 < MANAGED_VAULT_CPU_DUTY_CYCLE < 0.0625


def _meminfo(tmp_path: Path, available_kib: int) -> Path:
    path = tmp_path / "meminfo"
    path.write_text(
        f"MemTotal:        1004000 kB\nMemFree:           20000 kB\n"
        f"MemAvailable:    {available_kib:>8} kB\n",
        encoding="ascii",
    )
    return path


class TestUploadShedding:
    """An upload is refused, retryably, rather than admitted into an OOM."""

    def test_headroom_reads_mem_available(self, tmp_path: Path) -> None:
        """The figure the incident's Fly metrics charted, in MiB."""
        assert (
            memory_headroom.available_memory_mb(_meminfo(tmp_path, 223 * 1024)) == 223
        )

    def test_an_absent_meminfo_never_sheds(self, tmp_path: Path) -> None:
        """A developer's macOS has no ``/proc/meminfo``; nothing is refused."""
        assert memory_headroom.memory_headroom_low(tmp_path / "missing") is False

    @pytest.mark.parametrize(
        ("available_mb", "floor", "low"),
        [(64, "", True), (512, "", False), (64, "0", False), (200, "256", True)],
        ids=["below-default", "above-default", "disabled", "override"],
    )
    def test_the_floor_is_the_default_or_the_override(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        available_mb: int,
        floor: str,
        low: bool,
    ) -> None:
        """``0`` turns shedding off; any other integer replaces the default."""
        monkeypatch.setenv(memory_headroom.MIN_AVAILABLE_MEMORY_ENV, floor)
        meminfo = _meminfo(tmp_path, available_mb * 1024)

        assert memory_headroom.memory_headroom_low(meminfo) is low

    def test_a_starved_vault_answers_503_with_retry_after(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The published busy refusal, so the caller already knows to retry."""
        monkeypatch.setattr(
            "creek_mcp.httpapi.upload.memory_headroom_low", lambda: True
        )
        vault = seed_vault(tmp_path / "vault")
        with client(vault_path=vault) as api:
            response = api.post(
                UPLOAD_PATH,
                json={
                    "filename": "note.md",
                    "content_base64": "aGVsbG8=",
                    "external_id": "ext-1",
                    "tier": "personal",
                },
                headers=headers(),
            )

        assert response.status_code == 503
        assert response.json()["code"] == "temporarily_unavailable"
        assert response.headers["Retry-After"]
        assert not list((vault / "01-Fragments").rglob("*.md"))
