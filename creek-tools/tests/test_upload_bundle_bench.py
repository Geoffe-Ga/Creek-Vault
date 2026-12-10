"""Benchmark: seconds per member for one bundle of 500 small notes (#2309).

The figure sets the real ceiling on how fast a folder can come in through
``POST /v1/upload-bundles`` (adepthood#3884): one bundle of
:data:`~creek_mcp.api.models.MAX_BUNDLE_MEMBERS` small markdown members, every
one a fresh ingest, timed end to end through the tool. ``slow``-marked, so it
stays off the merge path; run it with ``./scripts/test.sh --all``.
"""

from __future__ import annotations

import base64
import io
import sys
import time
import zipfile
from typing import TYPE_CHECKING, Final

import pytest

from creek_mcp.api.models import MAX_BUNDLE_MEMBERS
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.upload_bundle import upload_bundle_tool

if TYPE_CHECKING:
    from pathlib import Path

_UNBOUNDED_BUDGET_SECONDS: Final[float] = 3600.0
"""A budget no run reaches, so every member is timed rather than deferred."""


def _note(index: int) -> bytes:
    """Return a small, distinct synthetic note.

    Args:
        index: The note's position.

    Returns:
        A few hundred bytes of markdown.
    """
    return (
        f"# Note {index}\n\nsynthetic-bench-note-{index}. "
        "The creek ran high after the rain and the path stayed muddy.\n"
    ).encode()


@pytest.mark.slow
def test_seconds_per_member_for_a_full_bundle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ingest one full bundle and record seconds per member.

    Args:
        tmp_path: The vault root.
        capsys: Lets the figure through to the terminal.
    """
    for sub in ("00-Creek-Meta/State", "00-Creek-Meta/audit", "01-Fragments"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    members = [
        (f"Notes/n{index:03d}.md", f"bench-{index}")
        for index in range(MAX_BUNDLE_MEMBERS)
    ]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, (path, _id) in enumerate(members):
            archive.writestr(path, _note(index))
    content = base64.b64encode(buffer.getvalue()).decode("ascii")

    start = time.perf_counter()
    result = upload_bundle_tool(
        vault_path=tmp_path,
        content_base64=content,
        members=members,
        tier="open",
        privacy_tier_ceiling=TierCeiling.OPEN,
        budget_seconds=_UNBOUNDED_BUDGET_SECONDS,
    )
    elapsed = time.perf_counter() - start

    assert [row["outcome"] for row in result["members"]] == ["created"] * len(members)
    with capsys.disabled():
        sys.stdout.write(
            f"\nupload-bundle: {len(members)} members in {elapsed:.2f}s, "
            f"{elapsed / len(members):.4f}s per member\n"
        )
