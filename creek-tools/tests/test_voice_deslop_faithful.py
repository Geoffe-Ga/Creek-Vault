"""The voice-fidelity guard measures and reports, loudly, and never rewrites.

Pins the contract after the owner's #2162 decision (the AI-style tells are
report-only measurements): every outcome stamps a machine-readable
``voice_guard_status`` (no silent no-ops), the real ``save_draft`` path keeps an
off-voice body and reports its distance instead of rewriting it, no LLM call is
spent on a voice rewrite, and the diagnostic surfaces the recorded status.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import frontmatter

from creek.config import AIStyleConfig
from creek.generate.ai_style.guard import (
    VOICE_GUARD_MEASURED,
    VOICE_GUARD_STATUS_KEY,
)
from creek.generate.ai_style.model import FeatureStat, VoiceFingerprint
from creek.generate.drafts import Draft, DraftGenerator
from creek.generate.voice_authenticity import build_voice_authenticity_report

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest

_TROPEY = (
    "Additionally, this delves into the rich tapestry of the subject. "
    "Moreover, it is important to note the vibrant and multifaceted nuances. "
    "Furthermore, the landscape stands as a testament to its significance."
)
_PLAIN = "The cat sat by the window. Rain fell on the roof. I made tea and read."


def _fingerprint(*, fragments: int = 20) -> VoiceFingerprint:
    """A non-thin fingerprint whose measured rates are all ~zero."""
    return VoiceFingerprint(
        features={"em_dash_density": FeatureStat(rate=0.0, support=fragments)},
        fragment_count=fragments,
    )


def _const_llm(text: str) -> Callable[[str], str]:
    """An LLM stub that returns *text* for any prompt."""
    return lambda _prompt: text


# --- config: the retired rewrite-loop keys ----------------------------------


def test_retired_rewrite_loop_keys_still_load_and_are_ignored() -> None:
    """An old config naming the rewrite loop's keys loads unchanged (#2162).

    ``voice_distance_target`` and ``max_revision_passes`` drove a rewrite the
    tells triggered and judged. The tells are report-only now, so the keys
    have nothing to configure; a file that still sets them is not refused.
    """
    config = AIStyleConfig.model_validate(
        {"voice_distance_target": 0.1, "max_revision_passes": 3}
    )
    assert not hasattr(config, "voice_distance_target")
    assert not hasattr(config, "max_revision_passes")
    assert config.voice_distance_upper == AIStyleConfig().voice_distance_upper


# --- draft-path skip reasons (loud, never silent) ---------------------------


def _generator(
    tmp_path: Path,
    *,
    fingerprint: VoiceFingerprint | None,
    config: AIStyleConfig | None,
) -> DraftGenerator:
    """Build a DraftGenerator with the given voice-guard wiring."""
    return DraftGenerator(
        llm=_const_llm(_PLAIN),
        skills_root=tmp_path / "skills",
        fingerprint=fingerprint,
        ai_style_config=config,
    )


def test_apply_voice_fidelity_skipped_disabled(tmp_path: Path) -> None:
    """A disabled subsystem yields a loud ``skipped:disabled`` status."""
    gen = _generator(
        tmp_path,
        fingerprint=_fingerprint(),
        config=AIStyleConfig(enabled=False),
    )
    _body, fields = gen._apply_voice_fidelity(_TROPEY)
    assert fields[VOICE_GUARD_STATUS_KEY] == "skipped:disabled"


def test_apply_voice_fidelity_skipped_no_fingerprint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing fingerprint yields a loud ``skipped:no_fingerprint`` status.

    The frontmatter keeps the machine code; the owner's stderr line says in
    words what happened and what to do next.
    """
    gen = _generator(tmp_path, fingerprint=None, config=AIStyleConfig())
    _body, fields = gen._apply_voice_fidelity(_TROPEY)
    assert fields[VOICE_GUARD_STATUS_KEY] == "skipped:no_fingerprint"
    err = capsys.readouterr().err
    assert "skipped:no_fingerprint" not in err
    assert "voice check: skipped — no voice fingerprint yet" in err
    assert "creek report --type fingerprint" in err


def test_apply_voice_fidelity_skipped_thin(tmp_path: Path) -> None:
    """A thin fingerprint is reported, never silently swallowed."""
    gen = _generator(
        tmp_path,
        fingerprint=_fingerprint(fragments=1),
        config=AIStyleConfig(),
    )
    _body, fields = gen._apply_voice_fidelity(_TROPEY)
    assert fields[VOICE_GUARD_STATUS_KEY] == "skipped:thin_fingerprint"


def test_an_off_voice_draft_spends_no_llm_call_on_voice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The guard reports an off-voice body and never asks the model to redo it.

    The draft LLM is wired, the distance is far over the ceiling, and the
    guard still makes no call: the tells measure, they do not drive a rewrite.
    """
    calls: list[str] = []

    def _record(prompt: str) -> str:
        calls.append(prompt)
        return _PLAIN

    gen = DraftGenerator(
        llm=_record,
        skills_root=tmp_path / "skills",
        fingerprint=_fingerprint(),
        ai_style_config=AIStyleConfig(voice_distance_upper=0.001),
    )

    body, fields = gen._apply_voice_fidelity(_TROPEY)

    assert calls == []
    assert "tapestry" in body
    assert fields[VOICE_GUARD_STATUS_KEY] == VOICE_GUARD_MEASURED
    assert isinstance(fields["voice_distance"], float)
    assert fields["voice_distance"] > 0.001
    assert fields["voice_findings"]
    err = capsys.readouterr().err
    assert "never used to change the draft" in err


# --- integration: real save_draft path --------------------------------------


def _draft(body: str) -> Draft:
    """Build a minimal Draft carrying *body*."""
    return Draft(
        title="Tells on parade",
        body=body,
        idea_strategy="thread_terminus",
        source_fragments=(),
        threads=(),
        eddies=(),
        skill_stack=(),
        prompt="prompt",
        generated_date=datetime(2026, 6, 6, 12, 0, tzinfo=UTC),
    )


def test_real_save_draft_keeps_and_reports_planted_tells(tmp_path: Path) -> None:
    """An essay seeded with tells is saved as written, with its distance reported.

    Before #2162 the tells triggered a rewrite of this body; now the saved
    prose is the composed prose and the frontmatter carries the measurement.
    """
    vault = tmp_path / "vault"
    vault.mkdir()
    gen = DraftGenerator(
        llm=_const_llm(_PLAIN),
        skills_root=tmp_path / "skills",
        fingerprint=_fingerprint(),
        ai_style_config=AIStyleConfig(voice_distance_upper=0.001),
    )

    path = gen.save_draft(_draft(_TROPEY), vault)
    post = frontmatter.loads(path.read_text(encoding="utf-8"))

    assert "rich tapestry" in post.content
    assert "delves" in post.content
    assert post[VOICE_GUARD_STATUS_KEY] == VOICE_GUARD_MEASURED
    assert post["voice_distance"] > 0.001
    assert post["voice_findings"]


# --- diagnostic surfacing ---------------------------------------------------


def test_diagnostic_surfaces_guard_status(tmp_path: Path) -> None:
    """The voice-authenticity ``deslop.status`` reflects the recorded status."""
    vault = tmp_path / "vault"
    (vault / "01-Fragments").mkdir(parents=True)
    draft = tmp_path / "draft.md"
    post = frontmatter.Post(
        "Body.",
        **{VOICE_GUARD_STATUS_KEY: VOICE_GUARD_MEASURED, "voice_distance": 0.12},
    )
    draft.write_text(frontmatter.dumps(post), encoding="utf-8")

    report = build_voice_authenticity_report(vault, draft_path=draft)

    assert report.deslop is not None
    assert report.deslop.attested is True
    assert report.deslop.status == VOICE_GUARD_MEASURED


def test_diagnostic_surfaces_skip_status(tmp_path: Path) -> None:
    """A skipped guard is still attested in the diagnostic, never swallowed."""
    vault = tmp_path / "vault"
    (vault / "01-Fragments").mkdir(parents=True)
    draft = tmp_path / "draft.md"
    post = frontmatter.Post(
        "Body.", **{VOICE_GUARD_STATUS_KEY: "skipped:thin_fingerprint"}
    )
    draft.write_text(frontmatter.dumps(post), encoding="utf-8")

    deslop = build_voice_authenticity_report(vault, draft_path=draft).deslop

    assert deslop is not None
    assert deslop.attested is True
    assert deslop.status == "skipped:thin_fingerprint"
