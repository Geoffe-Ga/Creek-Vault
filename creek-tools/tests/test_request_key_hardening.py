"""Hardening of request-scoped BYOK below the HTTP layer (#1877, ADR-0015).

Two engine-level properties a writer's key relies on:

- **A rejected key is fatal for the run.** A ``401``/``403`` from the writer's
  provider is a typed :class:`~creek.classify.llm.providers.RequestKeyRejectedError`
  that the retry loop does not retry, and that stops the dispatch of every
  fragment not yet started, rather than three delayed vendor calls per
  fragment ending in a pass that calls itself done.
- **Re-atomization re-reads the tier.** A fragment the classification raised to
  INTIMATE is split and re-classified by the INTIMATE route, never by the cloud
  classifier that served it while it was still PERSONAL.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Final
from unittest.mock import PropertyMock, patch

import pytest

from creek.classify import classify_engine
from creek.classify.classify_engine import RequestScopedClassifier, run_classify
from creek.classify.llm import LLMClassificationResult, LLMClassifier
from creek.classify.llm.providers import Completion, RequestKeyRejectedError
from creek.config import CreekConfig, LLMConfig
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _canned_model(monkeypatch: pytest.MonkeyPatch) -> object:
    """A reachable canned classification model (#2157: classify is model-only)."""
    from tests.canned_model import CannedProvider, install_canned_provider

    return install_canned_provider(monkeypatch, CannedProvider())


_REJECTED: Final[str] = "Anthropic API call failed: AuthenticationError (HTTP 401)"
"""The redacted message a rejected request key arrives as."""

_FILE_COUNT: Final[int] = 10
_WORKERS: Final[int] = 2
_DEADLOCK_GUARD_SECONDS: Final[float] = 10.0
"""Upper bound on a blocked test worker — a hang guard, never the synchronisation."""


class _RejectingProvider:
    """A provider whose every call is the writer's key being rejected."""

    def __init__(self) -> None:
        self.calls = 0

    @property
    def model(self) -> str:
        return "rejecting-test-model"

    @property
    def available(self) -> bool:
        return True

    def complete(
        self,
        prompt: str,
        *,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> Completion:
        del prompt, max_tokens, system
        self.calls += 1
        raise RequestKeyRejectedError(_REJECTED)


def _fragment(fragment_id: str, tier: PrivacyTier = PrivacyTier.PERSONAL) -> Fragment:
    return Fragment(
        id=fragment_id,
        title=fragment_id,
        source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        privacy_tier=tier,
    )


# --------------------------------------------------------------------------- #
# A rejected key: typed, never retried, fatal for the run
# --------------------------------------------------------------------------- #


def test_a_rejected_request_key_is_a_runtime_error() -> None:
    """Every existing ``except RuntimeError`` path keeps catching it."""
    assert issubclass(RequestKeyRejectedError, RuntimeError)


def test_the_retry_loop_never_retries_a_rejected_request_key() -> None:
    """One vendor call, no backoff sleep, and the typed error propagates."""
    provider = _RejectingProvider()
    classifier = LLMClassifier(LLMConfig(provider="anthropic"), provider=provider)

    with (
        patch("creek.classify.llm.orchestrator.time.sleep") as slept,
        pytest.raises(RequestKeyRejectedError),
    ):
        classifier.classify_with_reasoning(_fragment("frag-rejected-0001"))

    assert provider.calls == 1
    slept.assert_not_called()


def test_an_ordinary_provider_failure_is_still_retried() -> None:
    """The loop's historical behaviour for every other failure is unchanged."""

    class _Flaky(_RejectingProvider):
        def complete(
            self,
            prompt: str,
            *,
            max_tokens: int | None = None,
            system: str | None = None,
        ) -> Completion:
            del prompt, max_tokens, system
            self.calls += 1
            msg = "Anthropic API call failed: InternalServerError (HTTP 500)"
            raise RuntimeError(msg)

    provider = _Flaky()
    classifier = LLMClassifier(LLMConfig(provider="anthropic"), provider=provider)

    with patch("creek.classify.llm.orchestrator.time.sleep"):
        result = classifier.classify_with_reasoning(_fragment("frag-flaky-00001"))

    assert result.succeeded is False
    assert provider.calls == LLMClassifier.MAX_RETRIES


def test_a_failing_file_stops_the_dispatch_of_every_file_not_yet_started(
    tmp_path: Path,
) -> None:
    """A fast failure behind a slow file starts nothing more (#2010).

    File 0 blocks; file 1 fails at once. Draining results in submission order
    left the main thread parked on file 0 while the free worker took every
    queued file. The dispatcher must instead act on the first *completed*
    failure: no file beyond the two already running is ever started.

    The order is forced, never slept into being: file 0 is released only by a
    spy on the dispatcher's ``wait`` once it has handed back the failed future,
    i.e. after the decision to stop has been made. (Under the old drain, the
    last file starting releases it instead, so the RED run cannot hang.)
    """
    files = [tmp_path / f"{index:02d}.md" for index in range(_FILE_COUNT)]
    started: list[Path] = []
    release = threading.Event()
    real_wait = classify_engine.wait

    def _process(md_file: Path) -> None:
        started.append(md_file)
        if md_file == files[0]:
            release.wait(_DEADLOCK_GUARD_SECONDS)
        elif md_file == files[1]:
            raise RequestKeyRejectedError(_REJECTED)
        elif md_file == files[-1]:
            release.set()

    def _spy_wait(fs: Any, **kwargs: Any) -> Any:
        outcome = real_wait(fs, **kwargs)
        if any(future.exception() is not None for future in outcome.done):
            release.set()
        return outcome

    with (
        patch.object(classify_engine, "wait", side_effect=_spy_wait),
        pytest.raises(RequestKeyRejectedError),
    ):
        classify_engine._dispatch_files(files, _process, workers=_WORKERS)

    assert sorted(started) == files[:_WORKERS]


def test_the_concurrent_dispatcher_still_processes_every_file(tmp_path: Path) -> None:
    """With no failure, every file runs once and never more than *workers* at a time."""
    files = [tmp_path / f"{index:02d}.md" for index in range(_FILE_COUNT)]
    started: list[Path] = []
    lock = threading.Lock()
    running = 0
    peak = 0

    def _process(md_file: Path) -> None:
        nonlocal running, peak
        with lock:
            started.append(md_file)
            running += 1
            peak = max(peak, running)
        with lock:
            running -= 1

    classify_engine._dispatch_files(files, _process, workers=_WORKERS)

    assert sorted(started) == files
    assert peak <= _WORKERS


def test_simultaneous_failures_raise_the_earliest_submitted(tmp_path: Path) -> None:
    """Two failures completing together surface the first file's error."""
    files = [tmp_path / f"{index:02d}.md" for index in range(_WORKERS)]
    both_running = threading.Barrier(_WORKERS)

    def _process(md_file: Path) -> None:
        both_running.wait(_DEADLOCK_GUARD_SECONDS)
        raise RuntimeError(md_file.name)

    real_wait = classify_engine.wait

    def _wait_for_both(fs: Any, **kwargs: Any) -> Any:
        del kwargs
        return real_wait(fs)

    with (
        patch.object(classify_engine, "wait", side_effect=_wait_for_both),
        pytest.raises(RuntimeError, match=files[0].name),
    ):
        classify_engine._dispatch_files(files, _process, workers=_WORKERS)


@pytest.mark.parametrize("weighted", [False, True], ids=["plain", "weighted"])
def test_a_request_scoped_run_ends_at_the_first_rejection(
    tmp_path: Path, *, weighted: bool
) -> None:
    """A rejected key stops the pass: one refused call per in-flight file at most.

    Before #1877 every fragment in the vault made three delayed calls and the
    pass reported itself complete. Here no fragment is retried and the files
    not yet started are never dispatched. The weighted path calls the writer's
    own provider too, so it stops the same way (#2362).
    """
    vault = tmp_path / "vault"
    for index in range(_FILE_COUNT):
        write_fragment_file(
            vault=vault,
            fragment=_fragment(f"frag-rejected-{index:04d}", PrivacyTier.OPEN),
            body="An ordinary note about the weather and the garden.",
        )
    provider = _RejectingProvider()
    config = CreekConfig()
    config.llm.default.max_concurrent = 1
    config.classification.weighted_classification = weighted
    stage = LLMConfig(provider="anthropic", max_concurrent=1)

    with (
        patch("creek.classify.llm.orchestrator.time.sleep") as slept,
        pytest.raises(RequestKeyRejectedError),
    ):
        run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
            request_scoped=RequestScopedClassifier(
                provider=provider, config=stage, intimate_route_serves=False
            ),
        )

    assert 1 <= provider.calls < _FILE_COUNT
    slept.assert_not_called()


# --------------------------------------------------------------------------- #
# Re-atomization follows the tier the classification arrived at
# --------------------------------------------------------------------------- #

_MULTI_PARAGRAPH_BODY: Final[str] = (
    "First paragraph carries some loose musing about ordinary subject matter.\n"
    "\n"
    "Second paragraph shifts register entirely and pulls in another thread.\n"
    "\n"
    "Third paragraph closes with yet another distinct slice of content."
)
"""Three paragraphs, so the FEAT-021 splitter yields several children."""


def _raised_to_intimate(fragment: Fragment, *_: Any, **__: Any) -> Fragment:
    """Stand-in for any step after the verdict that leaves the fragment INTIMATE."""
    return fragment.model_copy(update={"privacy_tier": PrivacyTier.INTIMATE})


def test_a_fragment_raised_to_intimate_is_reatomized_off_the_cloud(
    tmp_path: Path,
) -> None:
    """Children of a newly-INTIMATE fragment never reach the writer's provider.

    The root is classified by the request-scoped (cloud) classifier while it is
    PERSONAL, and is INTIMATE by the time it is split. Every classification the
    re-atomization makes after that must resolve through the INTIMATE route.
    """
    vault = tmp_path / "vault"
    write_fragment_file(
        vault=vault, fragment=_fragment("frag-raised-00001"), body=_MULTI_PARAGRAPH_BODY
    )
    config = CreekConfig()
    config.classification.reatomize = True
    served: list[str] = []

    def _classify(
        self: LLMClassifier, fragment: Fragment, content: str = ""
    ) -> LLMClassificationResult:
        del content
        served.append(self.config.provider)
        return LLMClassificationResult(fragment=fragment, reasoning="")

    with (
        patch.object(
            LLMClassifier, "available", new_callable=PropertyMock, return_value=True
        ),
        patch.object(LLMClassifier, "classify_with_reasoning", _classify),
        patch.object(classify_engine, "apply_tags", _raised_to_intimate),
    ):
        run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
            request_scoped=RequestScopedClassifier(
                provider=_RejectingProvider(),
                config=LLMConfig(provider="anthropic"),
                intimate_route_serves=True,
            ),
        )

    assert served[0] == "anthropic"
    assert len(served) > 1, "re-atomization classified nothing to assert on"
    assert "anthropic" not in served[1:]


def test_a_raised_fragment_with_no_intimate_route_reatomizes_by_rules(
    tmp_path: Path,
) -> None:
    """No local route to re-resolve to: the children take the rules pass.

    Raising the deferred routing error mid-run would abort the writer's whole
    pass over one fragment; handing the children to the cloud classifier would
    be the egress this re-resolution exists to prevent.
    """
    vault = tmp_path / "vault"
    write_fragment_file(
        vault=vault, fragment=_fragment("frag-raised-00002"), body=_MULTI_PARAGRAPH_BODY
    )
    config = CreekConfig()
    config.classification.reatomize = True
    config.llm.default = LLMConfig(provider="anthropic")
    served: list[str] = []

    def _classify(
        self: LLMClassifier, fragment: Fragment, content: str = ""
    ) -> LLMClassificationResult:
        del content
        served.append(self.config.provider)
        return LLMClassificationResult(fragment=fragment, reasoning="")

    with (
        patch.object(
            LLMClassifier, "available", new_callable=PropertyMock, return_value=True
        ),
        patch.object(LLMClassifier, "classify_with_reasoning", _classify),
        patch.object(classify_engine, "apply_tags", _raised_to_intimate),
    ):
        summary = run_classify(
            vault_path=vault,
            config=config,
            method="llm",
            force=False,
            request_scoped=RequestScopedClassifier(
                provider=_RejectingProvider(),
                config=LLMConfig(provider="anthropic"),
                intimate_route_serves=True,
            ),
        )

    assert served == ["anthropic"]
    assert summary.errors == ()
