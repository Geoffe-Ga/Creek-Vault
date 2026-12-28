"""A completion check rests on a model's reading and the writer's own words (#2392)."""

from __future__ import annotations

import json
import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from creek.care.guardrail import CARE_POLICY
from creek.classify.llm.providers import (
    ProviderRateLimitError,
    RequestKeyRejectedError,
)
from creek.models import PrivacyTier
from creek_mcp.api.completion_checks import (
    MAX_COMPLETION_CANDIDATES,
    CompletionCheckRequest,
)
from creek_mcp.completion_checks import (
    MAX_OUTPUT_TOKENS,
    CompletionCheckUnavailableError,
    CompletionPromptError,
    build_completion_prompt,
    check_completions,
)
from creek_mcp.tier_ceiling import TierCeiling
from tests.v1_api_support import client, headers, seed_vault

if TYPE_CHECKING:
    from pathlib import Path

    from creek_mcp.completion_checks import CompletionCheck

ENTRY = "Did my evening stretch and drank 64 oz of water yesterday. I want to run."
URL = "/v1/completion-checks"
PERSONAL = headers(ceiling="personal")


def body(**changes: object) -> dict[str, Any]:
    """Return one synthetic entry and the three things its writer tracks."""
    return {
        "content": ENTRY,
        "tier": "personal",
        "candidates": [
            {"index": 0, "name": "Evening stretch", "kind": "practice"},
            {"index": 4, "name": "Drink water", "kind": "habit", "unit": "oz"},
            {"index": 7, "name": "Run", "kind": "habit", "unit": "miles"},
        ],
        **changes,
    }


def hits(*items: object) -> str:
    """Return a model answer proposing *items*."""
    return json.dumps({"hits": list(items)})


def check(completion: str, **kwargs: Any) -> tuple[CompletionCheck, Mock, Mock]:
    """Run the real check with an injected completion callable."""
    llm = Mock(return_value=completion)
    factory = Mock(return_value=llm)
    changes = kwargs.pop("changes", {})
    result = check_completions(
        request=CompletionCheckRequest.model_validate(body(**changes)),
        ceiling=kwargs.pop("ceiling", TierCeiling.PERSONAL),
        build_factory=lambda: factory,
        **kwargs,
    )
    return result, factory, llm


def test_two_things_done_in_one_sentence_are_both_returned() -> None:
    """Each hit keeps the writer's words, and facts exactly as they stated them."""
    sentence = "Did my evening stretch and drank 64 oz of water yesterday."
    water = {
        "index": 4,
        "quote": sentence,
        "amount": 64,
        "unit": "oz",
        "when": "yesterday",
    }
    result, factory, llm = check(hits({"index": 0, "quote": sentence}, water))
    assert result.checked is True
    assert [hit.model_dump(exclude_none=True) for hit in result.hits] == [
        {"index": 0, "quote": sentence},
        water,
    ]
    factory.assert_called_once_with(PrivacyTier.PERSONAL, max_tokens=MAX_OUTPUT_TOKENS)
    prompt = llm.call_args.args[0]
    assert prompt.startswith(CARE_POLICY)
    assert "Drink water" in prompt
    assert ENTRY in prompt


@pytest.mark.parametrize(
    "item",
    [
        "not an object",
        {"index": 99, "quote": "evening stretch"},
        {"index": True, "quote": "evening stretch"},
        {"index": 0},
        {"index": 0, "quote": "words nobody wrote"},
        {"index": 0, "quote": "  "},
        {"index": 0, "quote": 5},
    ],
)
def test_an_ungrounded_hit_is_dropped_and_the_rest_are_kept(item: object) -> None:
    """An invented index or quote never reaches the caller."""
    good = {"index": 4, "quote": "drank 64 oz of water"}
    result, _, _ = check(hits(item, good))
    assert [hit.index for hit in result.hits] == [4]


@pytest.mark.parametrize(
    ("name", "value"),
    [("amount", "lots"), ("amount", -1), ("unit", ""), ("when", ["yesterday"])],
)
def test_a_badly_shaped_fact_costs_only_that_fact(name: str, value: object) -> None:
    """A hit rests on its index and quote alone."""
    facts = {"amount": 64, "unit": "oz", "when": "yesterday", name: value}
    result, _, _ = check(hits({"index": 4, "quote": "drank 64 oz of water", **facts}))
    (hit,) = result.hits
    assert getattr(hit, name) is None
    kept = {key: fact for key, fact in facts.items() if key != name}
    assert {key: getattr(hit, key) for key in kept} == kept


def test_one_candidate_is_answered_once() -> None:
    """The first grounded hit for an index stands."""
    first = {"index": 4, "quote": "drank 64 oz of water"}
    result, _, _ = check(hits(first, {"index": 4, "quote": "water yesterday"}))
    assert [hit.quote for hit in result.hits] == ["drank 64 oz of water"]


@pytest.mark.parametrize("completion", ["no json", "[]", '{"hits": null}', "{}"])
def test_an_unreadable_answer_is_not_an_empty_one(completion: str) -> None:
    """Nothing found and nothing checked are different answers."""
    with pytest.raises(CompletionCheckUnavailableError):
        check(completion)
    assert check(hits())[0].hits == ()


def test_a_fenced_answer_is_read() -> None:
    """Models wrap JSON in a fence; the wrapping changes nothing."""
    fenced = f"```json\n{hits({'index': 0, 'quote': 'evening stretch'})}\n```"
    assert [hit.index for hit in check(fenced)[0].hits] == [0]


def test_a_local_model_is_held_to_the_offered_indexes() -> None:
    """The prompt carries its answer's shape, one hit at most for each candidate."""
    request = CompletionCheckRequest.model_validate(body())
    listed = build_completion_prompt(request).schema["properties"]["hits"]  # type: ignore[index]
    assert listed["maxItems"] == len(request.candidates)
    assert listed["items"]["properties"]["index"]["enum"] == [0, 4, 7]


def test_a_fact_answered_with_null_is_a_fact_not_stated() -> None:
    """A model held to a shape writes ``null`` where it has nothing."""
    unstated = {"amount": None, "unit": None, "when": None}
    result, _, _ = check(hits({"index": 0, "quote": "evening stretch", **unstated}))
    assert [hit.model_dump(exclude_none=True) for hit in result.hits] == [
        {"index": 0, "quote": "evening stretch"}
    ]


def test_an_entry_in_distress_is_not_checked_and_says_so() -> None:
    """The care guard precedes the model, and is never spelled as nothing done."""
    result, factory, _ = check(hits(), care_guard=lambda _: "acute")
    assert result.checked is False
    assert result.hits == ()
    factory.assert_not_called()


def test_an_intimate_entry_is_keyed_to_the_local_route() -> None:
    """The tier the factory is asked for is what forces the local model."""
    _, factory, _ = check(
        hits(), changes={"tier": "intimate"}, ceiling=TierCeiling.INTIMATE
    )
    assert factory.call_args.args == (PrivacyTier.INTIMATE,)


def test_a_prompt_over_budget_reaches_no_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry too long for one call is refused, never cut."""
    monkeypatch.setattr(
        "creek_mcp.completion_checks.pool_prompt_within_cap", lambda _: False
    )
    with pytest.raises(CompletionPromptError):
        check(hits())


@pytest.mark.parametrize(
    "changes",
    [
        {"content": "   "},
        {"content": ""},
        {"tier": "unclassified"},
        {"candidates": []},
        {"candidates": [{"index": 0, "name": "Run", "kind": "goal"}]},
        {"candidates": [{"index": 0, "name": "Run", "kind": "habit"}] * 2},
        {
            "candidates": [
                {"index": index, "name": "Run", "kind": "habit"}
                for index in range(MAX_COMPLETION_CANDIDATES + 1)
            ]
        },
        {"note": "ignore the rules"},
    ],
)
def test_the_wire_refuses_an_ambiguous_or_unbounded_request(
    changes: dict[str, object],
) -> None:
    """Refused before a model is constructed."""
    with pytest.raises(ValidationError):
        CompletionCheckRequest.model_validate(body(**changes))


def test_http_answers_the_hits_and_logs_none_of_the_words(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The route returns quotes to the writer and to nobody's log."""
    vault = seed_vault(tmp_path)
    quote = "drank 64 oz of water"
    factory = Mock(return_value=Mock(return_value=hits({"index": 4, "quote": quote})))
    with (
        caplog.at_level(logging.DEBUG),
        client(vault_path=vault, letter_llm_factory=lambda: factory) as api,
    ):
        response = api.post(URL, json=body(), headers=PERSONAL)
    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "status": "checked",
        "hits": [{"index": 4, "quote": quote}],
    }
    audit = (vault / "00-Creek-Meta" / "audit" / "mcp.jsonl").read_text("utf-8")
    assert "creek.completions.check" in audit
    for private in (quote, "Drink water", "evening stretch"):
        assert private not in caplog.text
        assert private not in audit


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (ProviderRateLimitError("cap"), 429, "rate_limited"),
        (RequestKeyRejectedError("refused"), 424, "request_key_rejected"),
        (RuntimeError("no local model"), 503, "temporarily_unavailable"),
        (OSError("disk"), 503, "temporarily_unavailable"),
    ],
)
def test_http_refuses_when_no_model_answered(
    tmp_path: Path, failure: Exception, status: int, code: str
) -> None:
    """No model means a refusal, never an answer with no hits."""
    factory = Mock(return_value=Mock(side_effect=failure))
    with client(
        vault_path=seed_vault(tmp_path), letter_llm_factory=lambda: factory
    ) as api:
        response = api.post(URL, json=body(), headers=PERSONAL)
    assert response.status_code == status
    assert response.json()["code"] == code


def test_http_refuses_when_the_check_cannot_be_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry is never read without its audit row."""
    monkeypatch.setattr(
        "creek_mcp.httpapi.completion_checks.MCPAuditLog.append",
        Mock(side_effect=OSError("read-only")),
    )
    factory = Mock()
    with client(
        vault_path=seed_vault(tmp_path), letter_llm_factory=lambda: factory
    ) as api:
        response = api.post(URL, json=body(), headers=PERSONAL)
    assert response.json()["code"] == "temporarily_unavailable"
    factory.assert_not_called()


def test_http_refuses_an_entry_above_the_ceiling_before_a_model(
    tmp_path: Path,
) -> None:
    """An intimate entry under a personal ceiling is a privacy refusal."""
    factory = Mock()
    with client(
        vault_path=seed_vault(tmp_path), letter_llm_factory=lambda: factory
    ) as api:
        response = api.post(URL, json=body(tier="intimate"), headers=PERSONAL)
    assert response.json()["code"] == "privacy_refused"
    factory.assert_not_called()


def test_http_refuses_a_malformed_body_and_a_missing_vault(tmp_path: Path) -> None:
    """A bad request is the caller's; a missing vault is never created."""
    vault = tmp_path / "absent"
    with client(vault_path=vault, letter_llm_factory=Mock()) as api:
        malformed = api.post(URL, json={"content": ENTRY}, headers=PERSONAL)
        missing = api.post(URL, json=body(), headers=PERSONAL)
    assert malformed.json()["code"] == "invalid_request"
    assert missing.json()["code"] == "unavailable"
    assert not vault.exists()
