"""``/v1`` end to end: classify fills ``04-Praxis``, reflections publish it (#2122).

Before #2122, ``ReflectionResponse.related_praxis`` was empty for every vault:
:mod:`creek_mcp.compiled_pages` reads ``04-Praxis/`` pages, and no code path
ever wrote one. This drives the whole seam a ``/v1`` client sees, over the real
ASGI app and a vault built by the ``creek init`` scaffold:

1. a fragment that writes a practice down, tiered ``personal`` the way
   ``POST /v1/uploads`` tiers one;
2. ``POST /v1/classifications`` (an ``llm`` job, the only method since
   #2156) — the model's verdict marks it ``explicit`` (the only producer of
   that axis since #2158) and, in the same locked pass, the ``04-Praxis/Daily``
   page is written;
3. ``POST /v1/reflections`` on that fragment — and ``related_praxis`` now
   names the page.

The model is a canned provider (:mod:`tests.canned_model`): the real prompt
and parser run, with no network and no live provider.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest
from starlette.testclient import TestClient

from tests.canned_model import CannedProvider, install_canned_provider
from tests.v1_api_support import (
    REFLECTIONS_PATH,
    build_app,
    classify_over_v1,
    headers,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from creek.models import PrivacyTier

pytestmark = [pytest.mark.e2e]

_HTTP_OK: Final[int] = 200

_FRAGMENT_ID: Final[str] = "frag-2122-v1-sit"

_BODY: Final[str] = (
    "From now on, I'm committing to a 10-minute morning sit.\n"
    "I will keep the cushion by the window."
)
"""Practice language; the page exists because the model says ``explicit``."""

_TITLE: Final[str] = "Cushion notes"
"""The fragment's title, which keys the canned model's answer."""

_MODEL_ANSWER: Final[str] = (
    "voice:\n  voice_register: analytical\n  confidence: settled\n"
    "praxis:\n  potential: explicit\n  type: habit\n"
)
"""The model's verdict: an explicit habit, in a non-INTIMATE voice."""

_QUOTE: Final[str] = "I'm committing to a 10-minute morning sit"
"""A verbatim span of :data:`_BODY`, so the stub's note survives the quote gate."""

_PRAXIS_TITLE: Final[str] = "From now on, I'm committing to a 10-minute morning sit."
"""The page title: the fragment's first sentence."""

_CEILING: Final[str] = "personal"


def _stub_factory() -> Callable[..., Callable[[str], str]]:
    """Return an LLM factory whose completion is one well-formed note."""
    turn = json.dumps(
        {"notes": [{"quote": _QUOTE, "kind": "pattern", "note": "A daily sit."}]}
    )

    def _factory(tier: PrivacyTier, *, max_tokens: int) -> Callable[[str], str]:
        _ = (tier, max_tokens)
        return lambda _prompt: turn

    return _factory


def _seed(vault: Path) -> None:
    """Write the practice fragment, tiered and unclassified, into *vault*."""
    notes = vault / "01-Fragments" / "Notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / f"{_FRAGMENT_ID}.md").write_text(
        frontmatter.dumps(
            frontmatter.Post(
                content=_BODY,
                type="fragment",
                id=_FRAGMENT_ID,
                title=_TITLE,
                source={"platform": "markdown", "author": "self"},
                privacy_tier=_CEILING,
            )
        ),
        encoding="utf-8",
    )


def _reflect(api: TestClient) -> dict[str, Any]:
    """Reflect on the seeded fragment and return the decoded payload."""
    response = api.post(
        REFLECTIONS_PATH,
        json={"entry_ref": _FRAGMENT_ID},
        headers=headers(ceiling=_CEILING),
    )
    assert response.status_code == _HTTP_OK, response.text
    payload: dict[str, Any] = response.json()
    return payload


def test_v1_classification_fills_praxis_and_reflections_return_it(
    synthetic_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Classify over ``/v1``, then ``related_praxis`` names the written page."""
    install_canned_provider(monkeypatch, CannedProvider({_TITLE: _MODEL_ANSWER}))
    _seed(synthetic_vault)
    app = build_app(
        vault_path=synthetic_vault,
        reflect_llm_factory=lambda: _stub_factory(),
    )
    with TestClient(app) as api:
        # Control: nothing to publish before the pass runs.
        assert "related_praxis" not in _reflect(api)

        classified = classify_over_v1(api, request_headers=headers(ceiling=_CEILING))
        assert classified["state"] == "succeeded", classified
        assert classified["result"]["complete"] is True

        pages = sorted((synthetic_vault / "04-Praxis" / "Daily").glob("*.md"))
        assert len(pages) == 1
        meta = frontmatter.load(str(pages[0])).metadata
        assert meta["derived_from"] == [_FRAGMENT_ID]
        assert meta["privacy_tier"] == _CEILING

        related = _reflect(api)["related_praxis"]

    assert [row["title"] for row in related] == [_PRAXIS_TITLE]
    assert related[0]["praxis_type"] == "habit"
    assert related[0]["status"] == "proposed"
