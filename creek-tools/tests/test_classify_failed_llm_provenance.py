"""A failed LLM classification must not be stamped ``llm`` (#744), or at all (#2156).

When the provider is unavailable or all retries are exhausted, the orchestrator
returns the fragment unchanged with ``succeeded=False``. The engine must then
write no verdict — never ``classification_method: llm`` with a fresh
``classified_at``, and since #2156 never the ``rules`` verdict either — so the
fragment stays eligible for a later re-classify instead of being skipped as
"already llm".
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import frontmatter

from creek.classify.classify_engine import run_classify
from creek.classify.constants import CLASSIFICATION_PROVIDER_KEY
from creek.classify.llm.orchestrator import LLMClassificationResult
from creek.config import CreekConfig, LLMConfig, LLMRoutingConfig
from creek.models import Fragment, FragmentSource, SourcePlatform
from tests.helpers import write_fragment_file

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

    from creek.config import LLMConfig as _LLMConfig


class _FailingClassifier:
    """Stands in for a provider whose calls all fail (returns ``succeeded=False``)."""

    def __init__(self, config: _LLMConfig) -> None:
        self.config = config

    @property
    def available(self) -> bool:
        return True  # availability passes; the *call* fails

    def classify_with_reasoning(
        self, fragment: Fragment, content: str
    ) -> LLMClassificationResult:
        del content
        return LLMClassificationResult(fragment=fragment, reasoning="", succeeded=False)


class _SucceedingClassifier:
    """Stands in for a provider whose calls succeed (default ``succeeded=True``)."""

    def __init__(self, config: _LLMConfig) -> None:
        self.config = config

    @property
    def available(self) -> bool:
        return True

    def classify_with_reasoning(
        self, fragment: Fragment, content: str
    ) -> LLMClassificationResult:
        del content
        return LLMClassificationResult(fragment=fragment, reasoning="ok")


def _local_config() -> CreekConfig:
    """A config whose classification stage is local (no env needed)."""
    return CreekConfig(
        llm=LLMRoutingConfig(
            default=LLMConfig(provider="ollama", model="qwen3:8b"),
            classification=LLMConfig(provider="ollama", model="qwen3:8b"),
        )
    )


def _seed(vault: Path) -> Path:
    """Write one fragment with no classifiable keywords, return its path."""
    write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id="frag-000000fail01",
            title="zzz",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        ),
        body="zzz zzz zzz",
    )
    return next((vault / "01-Fragments").rglob("*.md"))


def test_failed_llm_is_not_stamped_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed LLM call stamps nothing: not ``llm``, and not ``rules`` (#2156)."""
    monkeypatch.setattr(
        "creek.classify.classify_engine.LLMClassifier", _FailingClassifier
    )
    vault = tmp_path / "vault"
    md = _seed(vault)

    run_classify(vault_path=vault, config=_local_config(), method="llm", force=True)

    meta = frontmatter.load(md).metadata
    assert "classification_method" not in meta  # was llm (#744), then rules
    assert CLASSIFICATION_PROVIDER_KEY not in meta  # no provider stamp off the llm path


def test_successful_llm_is_still_stamped_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The success path is unchanged — a real classification still stamps ``llm``."""
    monkeypatch.setattr(
        "creek.classify.classify_engine.LLMClassifier", _SucceedingClassifier
    )
    vault = tmp_path / "vault"
    md = _seed(vault)

    run_classify(vault_path=vault, config=_local_config(), method="llm", force=True)

    meta = frontmatter.load(md).metadata
    assert meta.get("classification_method") == "llm"
    assert meta.get(CLASSIFICATION_PROVIDER_KEY) == "ollama"


# ---- #1356 / #2156: a failed call is counted as failed, never as classified ----
#
# Every assertion below is on the run summary the CLI and the MCP tool both
# read. Until #2156 a failed call was also counted on ``classified``, because
# the rules verdict was written in its place; that stand-in is gone.

_CONFIDENT_BODY: Final[str] = (
    "Power dominance control conquest force aggression bold rage warrior"
)
"""A body the rule classifier scores confidently, used for the rules control."""


def _seed_confident(vault: Path) -> Path:
    """Write one fragment the rule classifier can classify confidently.

    Args:
        vault: Vault root (created on demand).

    Returns:
        Path to the freshly-written fragment file.
    """
    write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id="frag-000000conf01",
            title="confident",
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
        ),
        body=_CONFIDENT_BODY,
    )
    return next((vault / "01-Fragments").rglob("*.md"))


def test_failed_llm_call_is_not_counted_as_a_rule_short_circuit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider failure lands on ``llm_call_failed`` and nowhere else."""
    monkeypatch.setattr(
        "creek.classify.classify_engine.LLMClassifier", _FailingClassifier
    )
    vault = tmp_path / "vault"
    _seed(vault)

    summary = run_classify(
        vault_path=vault, config=_local_config(), method="llm", force=True
    )

    assert summary.total == 1, "positive control: the run must visit the fixture"
    assert summary.classified == 0
    assert summary.llm_call_failed == 1


def test_successful_llm_call_is_counted_on_neither_skip_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The success control: a real LLM verdict is classified, not failed."""
    monkeypatch.setattr(
        "creek.classify.classify_engine.LLMClassifier", _SucceedingClassifier
    )
    vault = tmp_path / "vault"
    _seed(vault)

    summary = run_classify(
        vault_path=vault, config=_local_config(), method="llm", force=True
    )

    assert summary.classified == 1
    assert summary.llm_call_failed == 0


def test_rules_method_run_reports_neither_skip_reason(tmp_path: Path) -> None:
    """``--method rules`` invokes no LLM at all, so no call is counted failed."""
    vault = tmp_path / "vault"
    _seed_confident(vault)

    summary = run_classify(
        vault_path=vault, config=_local_config(), method="rules", force=True
    )

    assert summary.classified == 1
    assert summary.llm_call_failed == 0
