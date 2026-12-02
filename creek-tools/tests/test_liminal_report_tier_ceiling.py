"""The four once tier-blind report generators honour a tier ceiling (#2241).

``paradox``, ``synchronicity``, ``unnamed`` and ``fingerprint`` took no
:class:`~creek.classify.privacy_filter.PrivacyTierOverride`, so MCP
``creek.report`` served them only at ``ceiling=all`` — which no remote caller
may declare — and a managed vault never filled ``10-Liminal/Paradoxes``,
``10-Liminal/Synchronicities`` or ``10-Liminal/Unnamed/Digests``. Each now
admits a note only when :func:`~creek.classify.privacy_filter.within_ceiling`
clears its *raw* front matter (a missing tier fails closed to ``intimate``),
and ``creek.report`` serves them at the caller's own ceiling.

The evidence is what a model was shown and what the artifact holds: an
above-ceiling canary must reach neither. The ``all`` ceiling is the positive
control, so a test cannot pass because the generator saw nothing at all.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Final

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.classify.privacy_filter import PrivacyTierOverride
from creek.cli import app as cli_app
from creek.config import AIStyleConfig, EmbeddingsConfig
from creek.generate.ai_style.fingerprint import build_fingerprint
from creek.generate.paradox import generate_paradoxes
from creek.generate.synchronicity import generate_synchronicities
from creek.generate.unnamed import UnnamedDigestGenerator
from creek.link.embeddings import EmbeddingLinker
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.report import report_tool
from tests.generate.voice_model import FakeVoiceModel, liminal_judge
from tests.helpers import write_fragment_file
from tests.synchronicity_support import scaffold_vault, seed_vector_cache

if TYPE_CHECKING:
    from pathlib import Path

_CANARY: Final[str] = "CANARYPERSONAL2241"
"""Planted only in the personal-tier fragment's title and body."""

_OPEN_MARK: Final[str] = "OPENMARK2241"
"""Planted in every open-tier fragment: the positive control."""

_LATER: Final[datetime] = datetime(2025, 4, 20, tzinfo=UTC)
_EARLIER: Final[datetime] = datetime(2025, 1, 5, tzinfo=UTC)


def _write(
    vault: Path,
    fid: str,
    *,
    tier: PrivacyTier,
    platform: SourcePlatform = SourcePlatform.JOURNAL,
    created: datetime = _LATER,
) -> None:
    """Write one fragment whose title and body carry its tier's marker.

    Args:
        vault: Vault root.
        fid: Fragment id.
        tier: Its privacy tier, written explicitly.
        platform: Its source platform.
        created: Its authored and created time.
    """
    mark = _CANARY if tier is PrivacyTier.PERSONAL else _OPEN_MARK
    write_fragment_file(
        vault=vault,
        fragment=Fragment(
            id=fid,
            title=f"career ambitions {mark}",
            source=FragmentSource(platform=platform),
            privacy_tier=tier,
            created=created,
            authored_at=created,
        ),
        body=f"I keep saying {mark} and meaning it in this long enough sentence.",
    )


def _seed_paradox_vault(tmp_path: Path) -> Path:
    """Two open fragments and one personal one, all on one cached vector."""
    vault = scaffold_vault(tmp_path)
    ids = {
        "frag-open-aaaa": PrivacyTier.OPEN,
        "frag-open-bbbb": PrivacyTier.OPEN,
        "frag-pers-cccc": PrivacyTier.PERSONAL,
    }
    for fid, tier in ids.items():
        _write(vault, fid, tier=tier)
    seed_vector_cache(vault, {fid: [1.0, 0.0] for fid in ids})
    return vault


def _seed_synchronicity_vault(tmp_path: Path) -> Path:
    """An open cross-source pair, and the same pair with a personal member."""
    vault = scaffold_vault(tmp_path)
    _write(
        vault,
        "frag-open-aaaa",
        tier=PrivacyTier.OPEN,
        platform=SourcePlatform.DISCORD,
        created=_EARLIER,
    )
    _write(vault, "frag-open-bbbb", tier=PrivacyTier.OPEN)
    _write(vault, "frag-pers-cccc", tier=PrivacyTier.PERSONAL)
    seed_vector_cache(
        vault,
        {
            fid: [1.0, 0.0, 0.0, 0.0]
            for fid in ("frag-open-aaaa", "frag-open-bbbb", "frag-pers-cccc")
        },
    )
    return vault


def _written_text(paths: list[Path]) -> str:
    """Return every written file's text, joined."""
    return "\n".join(path.read_text(encoding="utf-8") for path in paths)


# --------------------------------------------------------------------------- #
# paradox
# --------------------------------------------------------------------------- #


def test_paradox_never_shows_the_model_an_above_ceiling_fragment(
    tmp_path: Path,
) -> None:
    vault = _seed_paradox_vault(tmp_path)
    model = FakeVoiceModel()

    written = generate_paradoxes(
        vault,
        EmbeddingsConfig(),
        judge=liminal_judge(model),
        override=PrivacyTierOverride.OPEN,
    )

    assert written, "the open pair was not judged at all"
    assert all(_CANARY not in prompt for prompt in model.prompts)
    assert _CANARY not in _written_text(written)
    assert "frag-pers-cccc" not in _written_text(written)


def test_paradox_admits_every_tier_at_the_all_ceiling(tmp_path: Path) -> None:
    vault = _seed_paradox_vault(tmp_path)
    model = FakeVoiceModel()

    written = generate_paradoxes(
        vault,
        EmbeddingsConfig(),
        judge=liminal_judge(model),
        override=PrivacyTierOverride.ALL,
    )

    assert any(_CANARY in prompt for prompt in model.prompts)
    assert "frag-pers-cccc" in _written_text(written)


# --------------------------------------------------------------------------- #
# synchronicity
# --------------------------------------------------------------------------- #


def test_synchronicity_never_shows_the_model_an_above_ceiling_fragment(
    tmp_path: Path,
) -> None:
    vault = _seed_synchronicity_vault(tmp_path)
    model = FakeVoiceModel()

    written = generate_synchronicities(
        vault,
        EmbeddingsConfig(),
        judge=liminal_judge(model),
        override=PrivacyTierOverride.OPEN,
    )

    assert written, "the open pair was not judged at all"
    assert all(_CANARY not in prompt for prompt in model.prompts)
    assert "frag-pers-cccc" not in _written_text(written)


def test_synchronicity_admits_every_tier_at_the_all_ceiling(tmp_path: Path) -> None:
    vault = _seed_synchronicity_vault(tmp_path)
    model = FakeVoiceModel()

    written = generate_synchronicities(
        vault,
        EmbeddingsConfig(),
        judge=liminal_judge(model),
        override=PrivacyTierOverride.ALL,
    )

    assert any(_CANARY in prompt for prompt in model.prompts)
    assert "frag-pers-cccc" in _written_text(written)


# --------------------------------------------------------------------------- #
# unnamed
# --------------------------------------------------------------------------- #

_WEEK_START: Final[date] = date(2026, 2, 9)


def _write_unnamed(vault: Path, name: str, tier: str | None) -> None:
    """Write one Unnamed note in the digest's week, its tier stated or not.

    Args:
        vault: Vault root.
        name: Filename stem and title.
        tier: The raw ``privacy_tier`` value, or ``None`` to omit the key.
    """
    created = datetime(2026, 2, 10, tzinfo=UTC)
    data = Fragment(
        id=f"frag-{name}",
        title=name,
        source=FragmentSource(platform=SourcePlatform.JOURNAL),
        created=created,
        ingested=created,
    ).model_dump(mode="json")
    data.pop("privacy_tier", None)
    if tier is not None:
        data["privacy_tier"] = tier
    folder = vault / "10-Liminal" / "Unnamed"
    folder.mkdir(parents=True, exist_ok=True)
    post = frontmatter.Post(content=f"Body of {name}.", **data)
    (folder / f"{name}.md").write_text(frontmatter.dumps(post), encoding="utf-8")


def _unnamed_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    _write_unnamed(vault, f"open {_OPEN_MARK}", "open")
    _write_unnamed(vault, f"personal {_CANARY}", "personal")
    _write_unnamed(vault, "untiered UNTIEREDMARK2241", None)
    return vault


def test_unnamed_digest_omits_above_ceiling_notes(tmp_path: Path) -> None:
    vault = _unnamed_vault(tmp_path)
    generator = UnnamedDigestGenerator(
        embedding_linker=EmbeddingLinker(config=EmbeddingsConfig()),
        override=PrivacyTierOverride.OPEN,
    )

    digest = generator.generate_weekly_digest(vault, _WEEK_START).read_text(
        encoding="utf-8"
    )

    assert _OPEN_MARK in digest
    assert _CANARY not in digest
    assert "UNTIEREDMARK2241" not in digest


def test_unnamed_digest_at_the_all_ceiling_keeps_every_note(tmp_path: Path) -> None:
    vault = _unnamed_vault(tmp_path)
    generator = UnnamedDigestGenerator(
        embedding_linker=EmbeddingLinker(config=EmbeddingsConfig()),
    )

    digest = generator.generate_weekly_digest(vault, _WEEK_START).read_text(
        encoding="utf-8"
    )

    assert _CANARY in digest
    assert "UNTIEREDMARK2241" in digest


# --------------------------------------------------------------------------- #
# fingerprint
# --------------------------------------------------------------------------- #


def _fingerprint_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    _write(vault, "frag-open-aaaa", tier=PrivacyTier.OPEN)
    _write(vault, "frag-pers-cccc", tier=PrivacyTier.PERSONAL)
    return vault


@pytest.mark.parametrize(
    ("override", "expected"),
    [(PrivacyTierOverride.OPEN, 1), (PrivacyTierOverride.PERSONAL, 2)],
    ids=["open", "personal"],
)
def test_fingerprint_counts_only_admitted_fragments(
    tmp_path: Path, override: PrivacyTierOverride, expected: int
) -> None:
    vault = _fingerprint_vault(tmp_path)

    fingerprint = build_fingerprint(vault, AIStyleConfig(), override=override)

    assert fingerprint.fragment_count == expected


# --------------------------------------------------------------------------- #
# creek.report: served at a remote-declarable ceiling
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "report_type", ["unnamed", "fingerprint", "paradox", "synchronicity"]
)
@pytest.mark.parametrize("ceiling", [TierCeiling.OPEN, TierCeiling.PERSONAL])
def test_report_serves_the_once_tier_blind_types_below_all(
    tmp_path: Path, report_type: str, ceiling: TierCeiling
) -> None:
    """No ``no tier-filtered generator`` refusal remains at any ceiling."""
    vault = scaffold_vault(tmp_path)
    (vault / "10-Liminal" / "Unnamed").mkdir(parents=True, exist_ok=True)

    result = report_tool(
        vault_path=vault, report_type=report_type, privacy_tier_ceiling=ceiling
    )

    assert result["status"] == "ok", result


def test_report_fingerprint_threads_the_callers_ceiling(tmp_path: Path) -> None:
    """The persisted fingerprint is built from open fragments only at ``open``."""
    vault = _fingerprint_vault(tmp_path)

    result = report_tool(
        vault_path=vault,
        report_type="fingerprint",
        privacy_tier_ceiling=TierCeiling.OPEN,
    )

    (written,) = result["report_paths"]
    saved = json.loads((vault / written).read_text(encoding="utf-8"))
    assert saved["fragment_count"] == 1


def test_cli_include_tier_threads_into_the_fingerprint(tmp_path: Path) -> None:
    """``creek report --include-tier open`` is no longer parsed and ignored."""
    vault = _fingerprint_vault(tmp_path)

    result = CliRunner().invoke(
        cli_app,
        [
            *("report", "--type", "fingerprint"),
            *("--vault", str(vault), "--include-tier", "open"),
        ],
    )

    assert result.exit_code == 0, result.output
    saved = vault / AIStyleConfig().fingerprint_path
    assert json.loads(saved.read_text(encoding="utf-8"))["fragment_count"] == 1
