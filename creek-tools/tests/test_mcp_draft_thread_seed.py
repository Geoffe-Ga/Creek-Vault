"""``creek.draft`` drafts a seed mined from a thread (#2240).

``Thread`` sets ``use_enum_values=True``, so a thread note loaded from the
vault carries its ``frequency_affinity`` as bare strings. The thread-terminus
miner copied that list straight into the seed, whose declared type is a tuple
of :class:`~creek.models.Frequency`, and ``DraftGenerator._frequency_skills``
then called ``.value`` on a ``str``: MCP ``creek.draft`` raised
``AttributeError`` on any vault whose top seed was a thread.

These tests mine a real thread from a real vault (no miner or generator
stubs) and pin both the seed boundary and the end-to-end MCP draft.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import frontmatter

from creek.generate.mining import IdeaMiner, MiningStrategy
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    Phase,
    PrivacyTier,
    SourcePlatform,
    Thread,
    VoiceClassification,
)
from creek_mcp.tools.draft import draft_tool

if TYPE_CHECKING:
    from pathlib import Path

    from creek.models import PrivacyTier as _Tier

_THREAD_ID = "thread-river"
_THREAD_TITLE = "The river keeps returning"
_FRAGMENT_COUNT = 12
_DRAFT_BODY = "The river keeps returning, and so do I."


def _write_note(path: Path, metadata: dict[str, object], body: str) -> None:
    """Write a frontmatter note at *path*."""
    post = frontmatter.Post(content=body)
    post.metadata.update(metadata)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.dumps(post), encoding="utf-8")


def _seed_thread_vault(vault: Path) -> None:
    """Write one active thread past the terminus threshold, plus its fragments."""
    for n in range(_FRAGMENT_COUNT):
        fragment = Fragment(
            id=f"frag-{n:02d}",
            title=f"River note {n}",
            source=FragmentSource(platform=SourcePlatform.JOURNAL),
            created=datetime(2026, 3, 1, 9, n),
            ingested=datetime(2026, 3, 1, 9, n),
            frequency=FrequencyClassification(primary=Frequency.F5),
            voice=VoiceClassification(),
            privacy_tier=PrivacyTier.OPEN,
            threads=[_THREAD_ID],
        )
        _write_note(
            vault / "01-Fragments" / f"{fragment.id}.md",
            fragment.model_dump(mode="json"),
            "The river came back again today.",
        )
    thread = Thread(
        id=_THREAD_ID,
        title=_THREAD_TITLE,
        frequency_affinity=[Frequency.F5, Frequency.F2],
        fragment_count=_FRAGMENT_COUNT,
        description="A current that keeps coming back.",
    )
    _write_note(
        vault / "02-Threads" / f"{_THREAD_ID}.md",
        thread.model_dump(mode="json"),
        "A current that keeps coming back.",
    )


def test_thread_seed_affinity_is_frequency_members(tmp_path: Path) -> None:
    """A thread-terminus seed carries ``Frequency`` members, in thread order."""
    _seed_thread_vault(tmp_path)

    seeds = IdeaMiner().mine_thread_terminus(tmp_path)

    assert len(seeds) == 1
    affinity = seeds[0].frequency_affinity
    assert affinity == (Frequency.F5, Frequency.F2)
    assert all(type(freq) is Frequency for freq in affinity)


def test_mcp_draft_succeeds_on_thread_first_seed(tmp_path: Path) -> None:
    """MCP ``creek.draft`` drafts and saves when the top mined seed is a thread."""
    _seed_thread_vault(tmp_path)
    tiers: list[_Tier] = []

    def factory(tier: _Tier) -> object:
        tiers.append(tier)
        return lambda _prompt: _DRAFT_BODY

    top = IdeaMiner().mine_all(tmp_path, current_phase=Phase.UNCLASSIFIED)[0]
    assert top.strategy is MiningStrategy.THREAD_TERMINUS

    result = draft_tool(vault_path=tmp_path, llm_factory=factory)

    assert result["status"] == "ok", result
    assert result["idea_strategy"] == MiningStrategy.THREAD_TERMINUS.value
    assert result["title"] == _THREAD_TITLE
    saved = tmp_path / result["draft_path"]
    assert saved.parent == tmp_path / "07-Voice" / "Drafts"
    assert _DRAFT_BODY in saved.read_text(encoding="utf-8")
    assert len(tiers) == 1
