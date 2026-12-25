"""Material-change reclassify threshold + ingest summary (#675).

On an in-place update, a *trivial* edit (body similarity at/above the
configured threshold) preserves classifications; a *material* edit (below the
threshold) clears ``classification_method`` so the next classify pass re-does
only that fragment (OPS-001, no global ``--force``). ``creek ingest`` prints a
created/updated/tombed summary.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest

from creek import models
from creek.cli import _run_ingest
from creek.ingest import INGESTOR_REGISTRY
from creek.models import Fragment, FragmentSource, SourcePlatform
from creek.vault.writer import VaultWriter

if TYPE_CHECKING:
    from pathlib import Path


# difflib ratios vs _TRIVIAL: _TYPO ~0.99 (one dropped char, well above 0.9);
# _MATERIAL ~0.27 (a full rewrite, well below 0.9). The wide margins keep the
# tests robust to small threshold changes.
_TRIVIAL = "A reflection on quiet mornings and slow pours of coffee at dawn."
_TYPO = "A reflection on quiet morning and slow pours of coffee at dawn."
_MATERIAL = "Thunderous chaos erupted across the crowded city streets at noon."


def _make_vault(tmp_path: Path) -> Path:
    """Scaffold a minimal vault."""
    vault = tmp_path / "vault"
    for d in (
        "00-Creek-Meta/Processing-Log",
        "01-Fragments/Journal",
        "10-Liminal/Orphaned",
        "personal/journal",
    ):
        (vault / d).mkdir(parents=True, exist_ok=True)
    return vault


def _journal_files(vault: Path) -> list[Path]:
    """Live fragment files under ``01-Fragments``."""
    return sorted((vault / "01-Fragments").rglob("*.md"))


def _set_frontmatter(path: Path, **fields: object) -> None:
    """Overlay extra frontmatter keys onto an existing fragment file."""
    post = frontmatter.load(str(path))
    for key, value in fields.items():
        post[key] = value
    path.write_text(frontmatter.dumps(post), encoding="utf-8")


def _ingest(
    vault: Path,
    target: Path,
    *,
    threshold: float = 0.0,
    print_summary: bool = False,
) -> tuple[int, list[str], int]:
    """Run the markdown ingestor with an explicit reclassify threshold."""
    return _run_ingest(
        ingestor_cls=INGESTOR_REGISTRY["markdown"],
        source_type="markdown",
        input_path=target,
        vault_path=vault,
        reclassify_threshold=threshold,
        print_summary=print_summary,
    )


# ---- Writer materiality (unit) -----------------------------------------


class TestUpdateMateriality:
    """update_fragment clears classification only on a material change."""

    def _seed(self, vault: Path, body: str) -> Fragment:
        frag = Fragment(
            id="frag-mat01",
            title="Day",
            source=FragmentSource(platform=SourcePlatform.JOURNAL),
        )
        VaultWriter(vault_path=vault).write_fragment(frag, body=body)
        path = _journal_files(vault)[0]
        _set_frontmatter(
            path,
            classification_method="llm",
            classified_at="2026-01-01T00:00:00+00:00",
            classification_reasoning="prior reasoning",
        )
        return frag

    def test_material_change_clears_classification(self, tmp_path: Path) -> None:
        """A below-threshold rewrite drops the classification keys."""
        vault = _make_vault(tmp_path)
        frag = self._seed(vault, _TRIVIAL)
        VaultWriter(vault_path=vault).update_fragment(
            frag, _MATERIAL, reclassify_threshold=0.9
        )
        post = frontmatter.load(str(_journal_files(vault)[0]))
        assert "classification_method" not in post.metadata
        assert "classified_at" not in post.metadata
        assert "classification_reasoning" not in post.metadata

    def test_trivial_change_preserves_classification(self, tmp_path: Path) -> None:
        """An at/above-threshold edit keeps the classification keys."""
        vault = _make_vault(tmp_path)
        frag = self._seed(vault, _TRIVIAL)
        VaultWriter(vault_path=vault).update_fragment(
            frag, _TYPO, reclassify_threshold=0.9
        )
        post = frontmatter.load(str(_journal_files(vault)[0]))
        assert post["classification_method"] == "llm"

    def test_a_few_typos_in_a_long_page_preserve_it_too(self, tmp_path: Path) -> None:
        """Lined up by letter alone, these two score 0.4 (#2454)."""
        vault = _make_vault(tmp_path)
        page = " ".join(f"{word}{n}" for n in range(60) for word in _TRIVIAL.split())
        frag = self._seed(vault, page)
        edited = "".join("e" if i % 200 == 99 else c for i, c in enumerate(page))

        VaultWriter(vault_path=vault).update_fragment(
            frag, edited, reclassify_threshold=0.9
        )

        post = frontmatter.load(str(_journal_files(vault)[0]))
        assert post["classification_method"] == "llm"

    def test_zero_threshold_always_preserves(self, tmp_path: Path) -> None:
        """The default 0.0 threshold never clears, even on a big change."""
        vault = _make_vault(tmp_path)
        frag = self._seed(vault, _TRIVIAL)
        VaultWriter(vault_path=vault).update_fragment(frag, _MATERIAL)
        post = frontmatter.load(str(_journal_files(vault)[0]))
        assert post["classification_method"] == "llm"


# ---- End-to-end threshold gate -----------------------------------------


class TestReclassifyThresholdEndToEnd:
    """Through the ingest seam, trivial preserves and material reclassifies."""

    def test_trivial_preserves_material_reclassifies(self, tmp_path: Path) -> None:
        """A typo keeps tags; a rewrite clears classification_method."""
        vault = _make_vault(tmp_path)
        entry = vault / "personal" / "journal" / "2026-06-26.md"
        entry.write_text(f"---\ndate: 2026-06-26\n---\n{_TRIVIAL}\n", encoding="utf-8")
        _ingest(vault, entry, threshold=0.9)
        path = _journal_files(vault)[0]
        frag_id = frontmatter.load(str(path))["id"]
        _set_frontmatter(path, classification_method="llm")

        # Trivial edit -> preserved.
        entry.write_text(f"---\ndate: 2026-06-26\n---\n{_TYPO}\n", encoding="utf-8")
        _ingest(vault, entry, threshold=0.9)
        assert (
            frontmatter.load(str(_journal_files(vault)[0]))["classification_method"]
            == "llm"
        )

        # Material edit -> cleared (flagged for re-classification).
        entry.write_text(f"---\ndate: 2026-06-26\n---\n{_MATERIAL}\n", encoding="utf-8")
        _ingest(vault, entry, threshold=0.9)
        post = frontmatter.load(str(_journal_files(vault)[0]))
        assert post["id"] == frag_id  # still the same fragment
        assert "classification_method" not in post.metadata


# ---- Ingest summary -----------------------------------------------------


class TestIngestSummary:
    """The created/updated/tombed summary reports correct counts."""

    def test_summary_counts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """First ingest creates; a no-op is unchanged; an edit updates; a delete tombs.

        Updated deliberately for #1482, which inserted ``unchanged`` into the
        summary line. All four assertions here are contiguous substrings of
        that line, so all four had to move — and the honest way to move them
        was to strengthen the no-op case, not to dodge the break.

        The middle block is the one that matters. It used to assert
        ``0 created, 0 updated, 0 tombed`` and pass, which is exactly the
        defect #1482 reported: a run that writes a fragment printing nothing
        but zeros. Appending ``unchanged`` to the END of the printed line
        would have kept these substrings green while leaving that hole open —
        green by accident. It now asserts the ``1 unchanged`` that explains
        the run.
        """
        vault = _make_vault(tmp_path)
        journal = vault / "personal" / "journal"
        entry = journal / "2026-06-26.md"

        entry.write_text("---\ndate: 2026-06-26\n---\nFirst entry.\n", encoding="utf-8")
        _ingest(vault, journal, print_summary=True)
        assert "1 created, 0 updated, 0 unchanged, 0 tombed" in capsys.readouterr().out

        # Re-run with NO changes: the no-op must inflate no counter -- and must
        # be REPORTED, rather than vanishing into four zeros (#1482).
        _ingest(vault, journal, print_summary=True)
        assert "0 created, 0 updated, 1 unchanged, 0 tombed" in capsys.readouterr().out

        entry.write_text(
            "---\ndate: 2026-06-26\n---\nFirst entry, now meaningfully revised.\n",
            encoding="utf-8",
        )
        _ingest(vault, journal, print_summary=True)
        assert "0 created, 1 updated, 0 unchanged, 0 tombed" in capsys.readouterr().out

        entry.unlink()
        _ingest(vault, journal, print_summary=True)
        assert "0 created, 0 updated, 0 unchanged, 1 tombed" in capsys.readouterr().out


# ---- Material rewrite re-derives the privacy tier (#922) ----------------

# Tiers as they are serialised into frontmatter. Derived from the enum rather
# than hand-written literals so renaming a tier value breaks these tests
# loudly instead of silently comparing against a stale string.
_OPEN = models.PrivacyTier.OPEN.value
_INTIMATE = models.PrivacyTier.INTIMATE.value
_UNCLASSIFIED = models.PrivacyTier.UNCLASSIFIED.value

# Bodies for the ESSAY fixture. Their lengths are load-bearing twice over:
#
# * ``difflib``'s ratio is bounded above by
#   ``2 * min(len_a, len_b) / (len_a + len_b)``. The seed is 174 chars and
#   each rewrite is ~60, so that bound is ~0.5 — below the 0.9 threshold no
#   matter what the two texts happen to share. Materiality is guaranteed by
#   construction, not estimated from a sample diff.
# * Every body stays under 200 chars so ``SequenceMatcher``'s ``autojunk``
#   heuristic — which discards "popular" elements once the second sequence
#   reaches 200, and on character sequences that means nearly every letter —
#   never fires and depresses the trivial-edit ratio below the threshold.
_ESSAY_SEED = (
    "An essay on morning pages: three longhand sheets written before the "
    "day can argue back, no editing until the third page is full, because "
    "boredom is what quiets the performer."
)
_ESSAY_REWRITE_BENIGN = "A short field guide to bread: flour, water, salt, patience."
_ESSAY_REWRITE_INTIMATE = (
    "Tonight I wrote about my relapse and what sobriety costs me now."
)
_PERSONAL = models.PrivacyTier.PERSONAL.value


class TestARewriteLeavesTheTier:
    """An edit never moves the tier the owner's note already has (2026-12-23).

    Until then a material rewrite re-derived the tier from the new body, so
    recovery vocabulary, or simply being a journal, buried a hand-written
    ``open`` at ``intimate`` (#922, #1136).
    """

    def _seed(self, vault: Path, *, tier: str) -> tuple[Fragment, Path]:
        """Write a self-authored journal fragment and force its on-disk tier."""
        frag = Fragment(
            id="frag-tier01",
            title="Morning Pages",
            source=FragmentSource(
                platform=SourcePlatform.JOURNAL,
                author=models.Authorship.SELF,
            ),
        )
        VaultWriter(vault_path=vault).write_fragment(frag, body=_ESSAY_SEED)
        path = _journal_files(vault)[0]
        _set_frontmatter(path, privacy_tier=tier)
        return frag, path

    @pytest.mark.parametrize(
        ("on_disk", "expected"),
        [
            (_OPEN, _OPEN),
            (_PERSONAL, _PERSONAL),
            (_INTIMATE, _INTIMATE),
            (_UNCLASSIFIED, _PERSONAL),
            ("bogus-tier", _INTIMATE),
        ],
    )
    @pytest.mark.parametrize("body", [_ESSAY_REWRITE_BENIGN, _ESSAY_REWRITE_INTIMATE])
    def test_a_material_rewrite_keeps_the_recorded_tier(
        self, tmp_path: Path, body: str, on_disk: str, expected: str
    ) -> None:
        """Only a missing tier is filled in, and an unreadable one is spelled out.

        ``voice_proxy_eligible`` is the serialised copy of a derived field, so
        it must follow the tier that was written.
        """
        vault = _make_vault(tmp_path)
        frag, path = self._seed(vault, tier=on_disk)

        VaultWriter(vault_path=vault).update_fragment(
            frag, body, reclassify_threshold=0.9
        )

        post = frontmatter.load(str(path))
        assert post.content == body
        assert post["privacy_tier"] == expected
        assert post["voice_proxy_eligible"] is (expected != _INTIMATE)
