"""``POST /v1/letters`` writes in the owner's voice, and says when it does (#2126).

A letter is the owner's Higher Self expanding a margin note. When the vault
holds owner-authored style (skills, admitted register samples, the voice
fingerprint) the prompt carries it and the response says ``voice: "owner"``;
otherwise the prompt is unchanged and the response says
``voice: "higher_self"``. The field is served from
:data:`~creek_mcp.api.models.VOICE_SINCE_MINOR` and omitted below it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

import frontmatter
from starlette.testclient import TestClient

from creek.care.guardrail import CARE_POLICY
from creek.classify.llm.pool_boundary import (
    POOL_PROMPT_CHARS_PER_TOKEN,
    POOL_PROMPT_TOKEN_CAP,
    pool_prompt_within_cap,
)
from creek.models import PrivacyTier
from creek.reply_voice import HIGHER_SELF_STYLE, ReplyStyle, ReplyVoice
from creek.voice_drafts import (
    VoiceDraftDocument,
    create_voice_draft_if_absent,
    read_voice_draft,
)
from creek_mcp.api.models import (
    CONTRACT_MINOR,
    VOICE_SINCE_MINOR,
    LetterResponse,
)
from creek_mcp.tools.letter import LetterSource, build_letter_prompt
from creek_mcp.tools.letter_prompt import LetterBeside
from tests.test_reply_voice import OWNER_STYLE
from tests.v1_api_support import build_app, envelope, headers, seed_vault

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import httpx

_EXTERNAL_ID: Final[str] = "adepthood-voicedraft-2126aa"
_ENTRY: Final[str] = "zz-entry-2126-zz I walked the long way home to hear the river."
_ANCHOR: Final[str] = "hear the river"
_NOTE: Final[str] = "zz-note-2126-zz You already know how to wait."
_LETTER: Final[str] = "zz-letter-2126-zz you already keep this practice."
_PRIOR_VOICE_MINOR: Final[str] = "0.34"
"""The minor immediately below the one that serves ``voice``.

Spelled rather than derived from :data:`VOICE_SINCE_MINOR`, so the boundary
is asserted rather than moved with it.
"""
_OWNER_INSTRUCTIONS: Final[tuple[str, ...]] = (
    "Write in lowercase only.",
    "Never use em-dashes.",
    "Keep every sentence short.",
)


class _Spy:
    """A tier-keyed letter factory recording every letter's prompt.

    Asked where the entry stands, it answers with nothing.
    """

    def __init__(self) -> None:
        """Start with no prompts."""
        self.prompts: list[str] = []

    def __call__(self, tier: PrivacyTier, *, max_tokens: int) -> Callable[[str], str]:
        """Return a completion that records its prompt and answers a letter."""
        del tier, max_tokens

        def _complete(prompt: str) -> str:
            if "<note>" not in prompt:
                return "{}"
            self.prompts.append(prompt)
            return _LETTER

        return _complete


def _source() -> LetterSource:
    """Return one letter source."""
    return LetterSource(
        content=_ENTRY,
        note=_NOTE,
        anchor_text=_ANCHOR,
        kind="pattern",
        tier=PrivacyTier.PERSONAL,
        title=None,
    )


def _owner_skill(vault: Path, extra: str = "") -> None:
    """Install the owner-authored voice-core skill the issue names."""
    path = vault / "creek-skills" / "meta" / "voice-core.SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(OWNER_STYLE + extra, encoding="utf-8")


def _post(
    vault: Path,
    spy: _Spy,
    *,
    minor: str = CONTRACT_MINOR,
    ceiling: str = "personal",
    content: str = _ENTRY,
) -> httpx.Response:
    """POST one letter through the real adapter."""
    body: dict[str, Any] = {
        "content": content,
        "note": {"kind": "pattern", "anchor_text": _ANCHOR, "note": _NOTE},
        "tier": "personal",
    }
    app = build_app(vault_path=vault, letter_llm_factory=lambda: spy)
    with TestClient(app) as client:
        return client.post(
            f"/v1/letters/{_EXTERNAL_ID}",
            json=body,
            headers=headers(ceiling=ceiling, minor=minor),
        )


# --------------------------------------------------------------------------- #
# The prompt
# --------------------------------------------------------------------------- #


def test_the_higher_self_prompt_is_unchanged_without_owner_style() -> None:
    """No owner evidence: exactly today's prompt."""
    assert build_letter_prompt(_source()) == build_letter_prompt(
        _source(), LetterBeside(style=HIGHER_SELF_STYLE)
    )
    assert "owner's own style" not in build_letter_prompt(_source())


def test_the_owner_prompt_keeps_care_first_and_the_whole_adept_framing() -> None:
    """Care policy, then who is writing, then the owner's style, then the material."""
    style = ReplyStyle(ReplyVoice.OWNER, ("zz-style-zz " + OWNER_STYLE,))

    prompt = build_letter_prompt(_source(), LetterBeside(style=style))

    assert prompt.startswith(CARE_POLICY)
    assert "as their Whole Adept: the same person, further along" in prompt
    assert (
        prompt.index("Whole Adept")
        < prompt.index("zz-style-zz")
        < prompt.index("<note>")
    )
    for instruction in _OWNER_INSTRUCTIONS:
        assert instruction in prompt


def test_the_whole_adept_still_rides_the_wave_and_never_arrived() -> None:
    """The one who writes back has learned the turns, and has not left them (#1836).

    The course says a Whole Adept has no permanent residence, and the prompt
    itself asks for no arrival, so its narrator cannot be someone who arrived.
    """
    prompt = build_letter_prompt(_source())

    assert "the rises and the falls still come round for you" in prompt
    assert "Promise no arrival, no permanence and no cure" in prompt
    assert "became whole" not in prompt
    assert "worked your way through all of it" not in prompt


# --------------------------------------------------------------------------- #
# The route
# --------------------------------------------------------------------------- #


def test_owner_style_reaches_the_provider_prompt_and_voice_is_owner(
    tmp_path: Path,
) -> None:
    """Lowercase, no em-dashes, short sentences: all reach the provider."""
    vault = seed_vault(tmp_path / "vault")
    _owner_skill(vault)
    spy = _Spy()

    response = _post(vault, spy)

    assert response.status_code == 200, response.text
    parsed = LetterResponse.model_validate(envelope(response))
    assert parsed.voice == "owner"
    assert len(spy.prompts) == 1
    for instruction in _OWNER_INSTRUCTIONS:
        assert instruction in spy.prompts[0]


def test_without_owner_evidence_the_letter_is_the_higher_self(
    tmp_path: Path,
) -> None:
    """Never a refusal: the letter is written, and says whose voice it is."""
    vault = seed_vault(tmp_path / "vault")
    spy = _Spy()

    response = _post(vault, spy)

    assert response.status_code == 200, response.text
    assert envelope(response)["voice"] == "higher_self"
    assert "owner's own style" not in spy.prompts[0]


def test_the_voice_is_stored_with_the_letter_and_returned_on_a_repeat(
    tmp_path: Path,
) -> None:
    """An unchanged letter reports the voice it was written in, with no dial."""
    vault = seed_vault(tmp_path / "vault")
    _owner_skill(vault)
    spy = _Spy()

    first = envelope(_post(vault, spy))
    (vault / "creek-skills" / "meta" / "voice-core.SKILL.md").unlink()
    again = envelope(_post(vault, spy))

    assert first["action"] == "created"
    assert again["action"] == "unchanged"
    assert first["voice"] == again["voice"] == "owner"
    assert len(spy.prompts) == 1
    record = read_voice_draft(vault_path=vault, external_id=_EXTERNAL_ID)
    assert record is not None
    assert record.voice == "owner"


def test_a_draft_stored_without_a_voice_reads_as_the_higher_self(
    tmp_path: Path,
) -> None:
    """Every letter before #2126 was written in the generic Higher Self voice."""
    vault = seed_vault(tmp_path / "vault")
    _owner_skill(vault)
    create_voice_draft_if_absent(
        vault_path=vault,
        external_id=_EXTERNAL_ID,
        document=VoiceDraftDocument(
            content=_LETTER, title=None, tier=PrivacyTier.PERSONAL
        ),
        existing_is_admitted=lambda _tier: True,
    )
    post = frontmatter.load(
        str(next((vault / "11-Other-Authors" / "ai-as-user").glob("*.md")))
    )
    assert "voice" not in post["voice_draft"]

    body = envelope(_post(vault, _Spy()))

    assert body["action"] == "unchanged"
    assert body["voice"] == "higher_self"


def test_a_prior_minor_is_not_served_the_voice_field(tmp_path: Path) -> None:
    """Closed response schemas: a 0.34 consumer must not see an unknown key."""
    vault = seed_vault(tmp_path / "vault")
    _owner_skill(vault)

    response = _post(vault, _Spy(), minor=_PRIOR_VOICE_MINOR)

    assert response.status_code == 200, response.text
    assert "voice" not in envelope(response)
    assert VOICE_SINCE_MINOR == "0.35"


def test_a_prior_minor_gets_the_pre_2126_prompt_even_with_owner_evidence(
    tmp_path: Path,
) -> None:
    """A caller that cannot read ``voice`` is never sent prose it cannot label.

    The owner style is applied only from :data:`VOICE_SINCE_MINOR`: below it the
    provider prompt is byte-identical to the generic Higher Self prompt, and the
    letter is stored as written in that voice, so a later 0.35 repeat says so.
    """
    vault = seed_vault(tmp_path / "vault")
    _owner_skill(vault)
    spy = _Spy()

    response = _post(vault, spy, minor=_PRIOR_VOICE_MINOR)

    assert response.status_code == 200, response.text
    assert spy.prompts == [build_letter_prompt(_source())]
    for instruction in _OWNER_INSTRUCTIONS:
        assert instruction not in spy.prompts[0]
    record = read_voice_draft(vault_path=vault, external_id=_EXTERNAL_ID)
    assert record is not None
    assert record.voice == "higher_self"
    assert envelope(_post(vault, spy))["voice"] == "higher_self"


def test_owner_register_samples_above_the_ceiling_never_reach_the_prompt(
    tmp_path: Path,
) -> None:
    """An ``open`` caller's letter is not grounded in personal samples."""
    from tests.test_revoice_evidence import FIXTURES, write_sample

    vault = seed_vault(tmp_path / "vault")
    for index in (1, 2, 3, 4):
        write_sample(
            vault,
            f"personal-{index}",
            (FIXTURES / "owner-samples" / "personal.txt").read_text() * 3,
            tier=PrivacyTier.PERSONAL,
        )
    spy = _Spy()
    body: dict[str, Any] = {
        "content": _ENTRY,
        "note": {"kind": "pattern", "anchor_text": _ANCHOR, "note": _NOTE},
        "tier": "open",
    }
    app = build_app(vault_path=vault, letter_llm_factory=lambda: spy)
    with TestClient(app) as client:
        response = client.post(
            f"/v1/letters/{_EXTERNAL_ID}",
            json=body,
            headers=headers(ceiling="open"),
        )

    assert envelope(response)["voice"] == "higher_self"
    assert "Owner style profile" not in spy.prompts[0]


def test_an_owner_voiced_letter_is_rated_and_logged_not_refused(
    tmp_path: Path,
) -> None:
    """Monitoring only: the letter is written as before and its rating logged."""
    from creek.generate.ai_style.rating import VOICE_RATINGS_RELPATH
    from tests.test_revoice_evidence import install_owner_fingerprint

    vault = seed_vault(tmp_path / "vault")
    _owner_skill(vault)
    install_owner_fingerprint(vault)

    response = _post(vault, _Spy())

    assert response.status_code == 200, response.text
    assert envelope(response)["voice"] == "owner"
    assert "voice_rating" not in envelope(response)
    [entry] = [
        json.loads(line)
        for line in (vault / VOICE_RATINGS_RELPATH).read_text().splitlines()
    ]
    assert entry["tool"] == "creek.letter"
    assert entry["rated"] is True
    assert envelope(response)["letter"] not in json.dumps(entry)


def test_a_higher_self_letter_is_not_rated(tmp_path: Path) -> None:
    """The generic voice is not meant to match the owner's fingerprint.

    No owner evidence at all (the fingerprint alone counts as owner style),
    so the letter is the Higher Self's and nothing is logged; an owner letter
    without a fingerprint would log an unrated line.
    """
    from creek.generate.ai_style.rating import VOICE_RATINGS_RELPATH

    vault = seed_vault(tmp_path / "vault")

    response = _post(vault, _Spy())

    assert envelope(response)["voice"] == "higher_self"
    assert not (vault / VOICE_RATINGS_RELPATH).exists()


def test_an_owner_style_too_large_for_the_cap_falls_back_to_the_higher_self(
    tmp_path: Path,
) -> None:
    """The letter is written in the generic voice, not refused (#2143).

    The pool refuses a prompt over its cap, so sending the oversize style cost
    the writer the whole letter. The stored draft names the voice that was
    used, so a repeat answers the same one.
    """
    vault = seed_vault(tmp_path / "vault")
    _owner_skill(vault, "x " * (POOL_PROMPT_TOKEN_CAP * POOL_PROMPT_CHARS_PER_TOKEN))
    spy = _Spy()

    response = _post(vault, spy)
    repeat = _post(vault, spy)

    assert response.status_code == 200, response.text
    assert envelope(response)["voice"] == "higher_self"
    assert envelope(repeat)["voice"] == "higher_self"
    assert spy.prompts == [build_letter_prompt(_source())]
    assert pool_prompt_within_cap(spy.prompts[0])


def test_an_entry_too_large_for_the_cap_still_reaches_the_configured_model(
    tmp_path: Path,
) -> None:
    """The fallback drops the style only: a long entry is never trimmed here.

    The cap is the pool's, and a vault's own model has none, so the provider
    decides whether the generic prompt is too long for it.
    """
    vault = seed_vault(tmp_path / "vault")
    _owner_skill(vault)
    spy = _Spy()
    entry = "y " * (POOL_PROMPT_TOKEN_CAP * POOL_PROMPT_CHARS_PER_TOKEN)

    response = _post(vault, spy, content=entry)

    assert response.status_code == 200, response.text
    assert envelope(response)["voice"] == "higher_self"
    assert entry.strip() in spy.prompts[0]
