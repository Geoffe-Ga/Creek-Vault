"""The voice pass runs under the managed CPU pacer on ``/v1`` (#2226).

Classification (#2177) and the embeddings link stage (#2179) consult the
managed vault's :class:`~creek._pacing.CpuPacer`; until #2226 the ``/v1``
voice-profiles job did not, so its two full walks of ``01-Fragments`` and its
sample copies ran flat out on a shared core. Now :func:`run_voice_pass` takes
the pacer and consults it before every fragment it reads, on both walks, and
after every sample it writes. The ``/v1`` job passes the managed pacer; the
CLI, like ``creek report``, passes none.

The pacer here is a counting stand-in that never sleeps, so every assertion is
on an exact, deterministic call count with no real clock involved.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import pytest
from typer.testing import CliRunner

import creek.generate.voice as voice_module
from creek._pacing import MANAGED_VAULT_CPU_DUTY_CYCLE, CpuPacer
from creek.classify.privacy_filter import PrivacyTierOverride
from creek.cli import app
from creek.config import VoiceAudienceWeightingConfig
from creek.generate.voice import VoicePassSummary, run_voice_pass
from creek_mcp.httpapi import pipeline as pipeline_module
from creek_mcp.httpapi.jobs import StoredJob
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools import voice_profiles as voice_profiles_module
from tests.generate.voice_model import FakeVoiceModel, voice_judge

if TYPE_CHECKING:
    from pathlib import Path

_WEIGHTING: Final[VoiceAudienceWeightingConfig] = VoiceAudienceWeightingConfig()
"""The default weighting, stated as every production caller must (#1313)."""

_WALKS: Final[int] = 2
"""The pass reads the corpus twice: once per half (sharing the walk is #1220)."""


class _CountingPacer(CpuPacer):
    """A pacer that counts each consultation and never sleeps."""

    def __init__(self) -> None:
        """Start at zero consultations with the widest duty cycle."""
        super().__init__(1.0)
        self.calls = 0

    def pace(self) -> float:
        """Count the call; owe nothing."""
        self.calls += 1
        return 0.0


def _fragment(vault: Path, frag_id: str, *, register: str = "confessional") -> None:
    """Write one exemplar-eligible fragment."""
    folder = vault / "01-Fragments" / "Journal"
    folder.mkdir(parents=True, exist_ok=True)
    body = f"{frag_id} the creek flows on. It carries the sediment downstream. " * 10
    (folder / f"{frag_id}.md").write_text(
        f'---\ntype: fragment\nid: "{frag_id}"\ntitle: "Title {frag_id}"\n'
        "source:\n  platform: journal\n  author: self\n"
        f"voice:\n  voice_register: {register}\n  confidence: conviction\n"
        f"privacy_tier: personal\n---\n{body}\n",
        encoding="utf-8",
    )


def _vault(tmp_path: Path, name: str = "vault") -> Path:
    """Return a vault with three confessional and two analytical exemplars."""
    vault = tmp_path / name
    (vault / "00-Creek-Meta").mkdir(parents=True)
    for index in range(3):
        _fragment(vault, f"conf-{index}")
    for index in range(2):
        _fragment(vault, f"ana-{index}", register="analytical")
    return vault


def _run(vault: Path, pacer: CpuPacer | None) -> VoicePassSummary:
    """Run the pass with a fresh fake model and *pacer*."""
    return run_voice_pass(
        vault,
        override=PrivacyTierOverride.ALL,
        audience_weighting=_WEIGHTING,
        judge=voice_judge(FakeVoiceModel()),
        pacer=pacer,
    )


def test_the_pass_paces_per_fragment_read_and_per_sample_written(
    tmp_path: Path,
) -> None:
    """Five fragments read on each of two walks, then five samples written."""
    vault = _vault(tmp_path)
    pacer = _CountingPacer()

    summary = _run(vault, pacer)

    fragments = 5
    assert len(summary.samples_written) == fragments
    assert pacer.calls == _WALKS * fragments + len(summary.samples_written)


def test_an_unreadable_or_skipped_file_is_still_paced(tmp_path: Path) -> None:
    """The pacer is consulted per file read, whether or not it qualifies."""
    vault = _vault(tmp_path)
    (vault / "01-Fragments" / "Journal" / "not-a-fragment.md").write_text(
        "no frontmatter here\n", encoding="utf-8"
    )
    pacer = _CountingPacer()

    summary = _run(vault, pacer)

    files = 6
    assert pacer.calls == _WALKS * files + len(summary.samples_written)


def _written(vault: Path) -> dict[str, str]:
    """Return every sample copy and summary under the samples folder, by path."""
    root = vault / "07-Voice" / "Register-Samples"
    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*.md"))
        if path.name != "_Summary.md"
    }


def test_pacing_changes_nothing_the_pass_writes(tmp_path: Path) -> None:
    """The same corpus, paced or not, yields the same profiles and samples."""
    paced_vault = _vault(tmp_path, "paced")
    plain_vault = _vault(tmp_path, "plain")

    paced = _run(paced_vault, _CountingPacer())
    plain = _run(plain_vault, None)

    assert [p.name for p in paced.profile_paths] == [
        p.name for p in plain.profile_paths
    ]
    assert sorted(paced.sample_summaries) == sorted(plain.sample_summaries)
    assert [p.name for p in paced.samples_written] == [
        p.name for p in plain.samples_written
    ]
    assert _written(paced_vault) == _written(plain_vault)


def test_the_v1_tool_forwards_its_pacer_to_the_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``voice_profiles_tool`` hands the job's pacer to ``run_voice_pass``."""
    vault = _vault(tmp_path)
    seen: list[object] = []
    real = voice_profiles_module.run_voice_pass

    def _capture(*args: Any, **kwargs: Any) -> VoicePassSummary:
        seen.append(kwargs.get("pacer"))
        return real(*args, **kwargs)

    monkeypatch.setattr(voice_profiles_module, "run_voice_pass", _capture)
    pacer = _CountingPacer()

    voice_profiles_module.voice_profiles_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.ALL,
        consumer="test",
        pacer=pacer,
    )

    assert seen == [pacer]
    assert pacer.calls > 0


@pytest.mark.parametrize("managed", [True, False], ids=["managed", "self-hosted"])
def test_the_voice_job_carries_a_pacer_only_on_a_managed_vault(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, managed: bool
) -> None:
    """The voice job takes the same managed-vault pacer as the other passes."""
    if managed:
        monkeypatch.setenv("CREEK_MANAGED_VAULT", "1")
    else:
        monkeypatch.delenv("CREEK_MANAGED_VAULT", raising=False)
    seen: list[object] = []

    def _capture(**kwargs: object) -> dict[str, object]:
        seen.append(kwargs.get("pacer"))
        return {"status": "refused", "reason": "captured"}

    monkeypatch.setattr(pipeline_module, "voice_profiles_tool", _capture)
    record = StoredJob.model_construct(ceiling="personal", consumer="c")

    pipeline_module._voice_outcome(tmp_path, record)

    assert len(seen) == 1
    if managed:
        assert isinstance(seen[0], CpuPacer)
        assert seen[0].duty_cycle == MANAGED_VAULT_CPU_DUTY_CYCLE
    else:
        assert seen[0] is None


def test_the_cli_voice_report_runs_unpaced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``creek report --type voice`` passes no pacer, like every CLI report."""
    vault = _vault(tmp_path)
    seen: list[dict[str, Any]] = []
    real = voice_module.run_voice_pass

    def _capture(*args: Any, **kwargs: Any) -> VoicePassSummary:
        seen.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(voice_module, "run_voice_pass", _capture)

    CliRunner().invoke(app, ["report", "--type", "voice", "--vault", str(vault)])

    assert len(seen) == 1
    assert seen[0].get("pacer") is None
