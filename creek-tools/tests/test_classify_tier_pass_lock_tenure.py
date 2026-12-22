"""The refused-classify tier pass lets the content lock go while it paces (#2337).

A classify pass that no model can run still runs the escalate-only privacy-tier
pass (#2156), file by file and consulting the managed pacer after each one. It
did so holding the content-mutation lock across every pacer sleep, so an upload
arriving meanwhile was refused ``busy`` for the whole paced pass — the shape
#2337 found in the voice pass. Each file's tier is one read-modify-write taken
under the lock, so letting it go between files leaves no read to go stale.

The pacer never sleeps: it probes the lock at each consultation, so the
assertions are exact and need no clock.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from creek._fslock import VaultLockTimeoutError, vault_lock
from creek._pacing import CpuPacer
from creek.classify import classify_engine
from creek.classify.classify_engine import (
    LLMProviderUnavailableError,
    run_classify,
    tier_without_classifying,
)
from creek.models import PrivacyTier
from creek.vault.mutations import content_mutation_lock_path
from tests.test_classify_model_only import (
    _RECOVERY_BODY,
    _config,
    _meta,
    _seed,
    _Unreachable,
)

if TYPE_CHECKING:
    from pathlib import Path

_FRAGMENTS = 3
"""Recovery fragments seeded in each vault: one consultation per file."""


class _ProbingPacer(CpuPacer):
    """A pacer that records whether the content lock was free; never sleeps."""

    def __init__(self, vault: Path) -> None:
        """Probe *vault*'s content lock at each consultation."""
        super().__init__(1.0)
        self._vault = vault
        self.free: list[bool] = []

    def pace(self) -> float:
        """Record whether a writer could take the lock now; owe nothing."""
        try:
            with vault_lock(content_mutation_lock_path(self._vault), timeout=0):
                self.free.append(True)
        except VaultLockTimeoutError:
            self.free.append(False)
        return 0.0


def _seeded(vault: Path) -> list[Path]:
    """Seed three recovery fragments the tier pass reads as intimate."""
    return [_seed(vault, f"frag-0000recov{i:03d}", _RECOVERY_BODY) for i in range(3)]


def _assert_tiered(files: list[Path]) -> None:
    """Every file was tiered intimate: pacing changed nothing written."""
    assert [_meta(md)["privacy_tier"] for md in files] == [
        PrivacyTier.INTIMATE.value
    ] * _FRAGMENTS


def test_tier_without_classifying_paces_with_the_lock_let_go(tmp_path: Path) -> None:
    """The ``/v1`` refusal's tier pass never sleeps holding the content lock."""
    files = _seeded(tmp_path)
    pacer = _ProbingPacer(tmp_path)

    tier_without_classifying(vault_path=tmp_path, force=False, pacer=pacer)

    assert pacer.free == [True] * _FRAGMENTS
    _assert_tiered(files)


def test_a_refused_pass_tiers_with_the_lock_let_go_while_it_paces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine's own refusal tiers each file, pacing with the lock let go."""
    monkeypatch.setattr(classify_engine, "LLMClassifier", _Unreachable)
    files = _seeded(tmp_path)
    pacer = _ProbingPacer(tmp_path)

    with pytest.raises(LLMProviderUnavailableError):
        run_classify(
            vault_path=tmp_path,
            config=_config(),
            method="llm",
            force=False,
            pacer=pacer,
        )

    assert pacer.free == [True] * _FRAGMENTS
    _assert_tiered(files)
