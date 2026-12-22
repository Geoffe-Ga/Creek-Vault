"""The Writing Desk reports voice and never judges a draft by it (#2162).

Since #506 the conductor loaded the owner's fingerprint and the reflection
node mapped the AI-style scan to ``voice_fidelity`` findings, so a divergent
body turned ``PASS`` into ``REVISE``, was re-rendered, and escalated once the
rounds ran out. The owner's #2162 decision makes the tells report-only
measurements: they never pass, fail or block a draft. These tests pin that
the desk's verdict and rounds no longer depend on the tells, and that the
measurement is still reported: ``creek author`` prints the rating and logs it.
"""

from __future__ import annotations

import inspect
import json
from typing import TYPE_CHECKING

from rich.console import Console

from creek.author import checks
from creek.author.agents import default_specialists
from creek.author.conductor import Conductor
from creek.author.models import AuthoredDraft
from creek.author.reflection import ReflectionNode
from creek.cli import report_author_voice
from creek.config import AIStyleConfig
from creek.generate.ai_style import (
    FeatureStat,
    VoiceFingerprint,
    save_fingerprint,
)
from creek.generate.ai_style.rating import VOICE_RATINGS_RELPATH, load_voice_scorer

if TYPE_CHECKING:
    from pathlib import Path

    from creek.author.client import AuthorLLMClient
    from creek.author.models import EvidenceBundle, Medium
    from creek.models import MediumContract


def _seed_fragment(vault: Path, frag_id: str, title: str) -> None:
    """Write a minimal self-authored fragment so the specialists have a corpus.

    The tier is stated explicitly because since #876 an untiered fragment
    ranks as PERSONAL and is excluded from the Writing Desk's evidence at
    the default OPEN ceiling — leaving the key off would silently empty
    this corpus. This test exercises voice-fidelity wiring, not tier
    policy, so the corpus is ``open``.
    """
    folder = vault / "01-Fragments" / "Notes"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{frag_id}.md").write_text(
        f'---\ntype: fragment\nid: {frag_id}\ntitle: "{title}"\n'
        f"privacy_tier: open\n"
        f"source:\n  platform: journal\n  author: self\n---\nbody\n",
        encoding="utf-8",
    )


def _persist_fingerprint(vault: Path, fragment_count: int = 5) -> VoiceFingerprint:
    """Persist a non-empty voice fingerprint under *vault* and return it.

    The fingerprint carries an em-dash feature stat so it is a genuine,
    non-empty fingerprint, thick enough (five fragments by default) for
    :func:`~creek.generate.ai_style.rating.load_voice_scorer` to rate against.

    Args:
        vault: The vault root to persist under.
        fragment_count: How many fragments the fingerprint claims to rest on.

    Returns:
        The persisted fingerprint.
    """
    fingerprint = VoiceFingerprint(
        features={"em_dash_rate": FeatureStat(rate=4.0, support=fragment_count)},
        fragment_count=fragment_count,
    )
    save_fingerprint(fingerprint, vault, AIStyleConfig())
    return fingerprint


class _FixedVoice:
    """A voice renderer that always returns a chosen body (test double)."""

    last_usage: dict[str, int] | None = None
    last_truncated: bool = False

    def __init__(self, body: str) -> None:
        """Store the body every :meth:`render` will return.

        Args:
            body: The draft body to emit on each render.
        """
        self._body = body

    def render(
        self,
        query: str,
        evidence: EvidenceBundle,
        vault: Path | None = None,
        *,
        medium: Medium | None = None,
        contract: MediumContract | None = None,
        client: AuthorLLMClient | None = None,
    ) -> str:
        """Return the fixed body, ignoring the query and evidence."""
        del query, evidence, vault, medium, contract, client
        return self._body


_DIVERGENT = "A claim about q, citing source 2025-xx-xx for the figure."
"""A body the real scanner flags: ``placeholder_date`` has a fixed-0 margin and
fires on any occurrence regardless of the fingerprint."""


class _CountingVoice(_FixedVoice):
    """A fixed voice double that counts its renders."""

    def __init__(self, body: str) -> None:
        """Store the body and start the render count at zero."""
        super().__init__(body)
        self.renders = 0

    def render(
        self,
        query: str,
        evidence: EvidenceBundle,
        vault: Path | None = None,
        *,
        medium: Medium | None = None,
        contract: MediumContract | None = None,
        client: AuthorLLMClient | None = None,
    ) -> str:
        """Count the render, then return the fixed body."""
        self.renders += 1
        return super().render(
            query, evidence, vault, medium=medium, contract=contract, client=client
        )


def test_a_divergent_body_is_neither_revised_nor_escalated_for_voice(
    tmp_path: Path,
) -> None:
    """The tells fire on the body, and the verdict does not move.

    With a fingerprint persisted and three rounds available, a body the scan
    measures as off-voice is rendered once and passes: no ``voice_fidelity``
    finding exists to send it back.
    """
    _seed_fragment(tmp_path, "frag-a", "Alpha note about q")
    _persist_fingerprint(tmp_path)
    scorer = load_voice_scorer(tmp_path)
    assert scorer is not None
    assert scorer.report(_DIVERGENT).findings  # the tells do fire on this body
    voice = _CountingVoice(_DIVERGENT)
    conductor = Conductor(
        specialists=default_specialists(),
        voice=voice,
        reflection=ReflectionNode(),
        max_rounds=3,
    )

    draft = conductor.run(medium="research", query="q", vault=tmp_path)

    assert all(f.dimension != "voice_fidelity" for f in draft.findings)
    assert draft.verdict == "PASS"
    assert draft.rounds == 1
    assert voice.renders == 1


def test_the_reflection_node_takes_no_voice_inputs() -> None:
    """Nothing can hand the reflection node a fingerprint to judge by."""
    params = set(inspect.signature(ReflectionNode.review).parameters)
    assert "fingerprint" not in params
    assert "ai_style_config" not in params
    assert not hasattr(checks, "check_voice_fidelity")


def test_creek_author_reports_the_voice_rating(tmp_path: Path) -> None:
    """``creek author`` prints the end-state rating and logs it, never gates.

    The CLI line carries numbers and closed feature keys only, like the MCP
    ``voice_rating`` the desk tool already answers with.
    """
    _seed_fragment(tmp_path, "frag-a", "Alpha note about q")
    _persist_fingerprint(tmp_path)
    draft = AuthoredDraft(
        medium="research", query="q", body=_DIVERGENT, verdict="PASS", rounds=1
    )
    console = Console(record=True, width=200)

    report_author_voice(tmp_path, draft, console=console)

    line = console.export_text()
    assert "voice: off your usual voice" in line
    assert "placeholder_date" in line
    assert _DIVERGENT not in line
    [entry] = [
        json.loads(row)
        for row in (tmp_path / VOICE_RATINGS_RELPATH).read_text().splitlines()
    ]
    assert entry["tool"] == "creek author"
    assert entry["in_voice"] is False


def test_creek_author_says_when_voice_is_not_measured(tmp_path: Path) -> None:
    """No fingerprint: the line says "not measured", never "in voice"."""
    draft = AuthoredDraft(
        medium="research", query="q", body=_DIVERGENT, verdict="PASS", rounds=1
    )
    console = Console(record=True, width=200)

    report_author_voice(tmp_path, draft, console=console)

    line = console.export_text()
    assert "voice: not measured" in line
    assert "in voice" not in line
