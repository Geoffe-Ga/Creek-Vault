"""``GET /v1/praxis`` and ``GET /v1/praxis/{praxis_id}`` (#2184).

The routes adapt :mod:`creek_mcp.praxis_pages`, the admission
``creek.praxis.read`` uses (#2183): a page is served only when its own
``privacy_tier`` stamp and every fragment it was derived from are within the
caller's ceiling. These tests drive the real app in process over fixture
vaults: pages written by the real praxis writer, journal entries written by
the real ``PUT /v1/journal-entries`` route. No network, no model, no clock.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import frontmatter
import pytest

from creek.classify.praxis_writer import write_praxis_pages
from creek.models import (
    Authorship,
    Fragment,
    FragmentSource,
    PraxisPotential,
    PraxisType,
    PrivacyTier,
    SourcePlatform,
)
from creek_mcp import praxis_pages
from creek_mcp.api.models import CAPABILITY_SINCE_MINOR, Capability
from creek_mcp.tools.journal import journal_staged_path
from tests.helpers import write_fragment_file
from tests.v1_api_support import (
    CAPABILITIES_PATH,
    CONSUMER,
    OTHER_TOKEN,
    STRONG_TOKEN,
    blank_request_id,
    client,
    headers,
    seed_vault,
    verifier,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from starlette.testclient import TestClient

PRAXIS_PATH: Final[str] = "/v1/praxis"
"""The listing route, spelled as a consumer would."""

_MINOR: Final[str] = "0.49"
"""The minor that first publishes ``praxis``, as a literal."""

_BELOW_MINOR: Final[str] = "0.48"
"""The newest minor whose vendored contract has no praxis route."""

_HTTP_OK: Final[int] = 200
_HTTP_FORBIDDEN: Final[int] = 403
_HTTP_CONFLICT: Final[int] = 409
_HTTP_UNPROCESSABLE: Final[int] = 422
_HTTP_UNAVAILABLE: Final[int] = 503

_INTIMATE_CANARY: Final[str] = "INTIMATE-CANARY-2184"
"""Planted in the intimate source's title and body; must never be served."""


@pytest.fixture(name="vault")
def _vault(tmp_path: Path) -> Path:
    """Return a seeded, empty vault."""
    return seed_vault(tmp_path / "vault")


@pytest.fixture(name="api")
def _api(vault: Path) -> Iterator[TestClient]:
    """Yield a client over an app serving *vault*, two consumers configured."""
    with client(vault_path=vault) as opened:
        yield opened


def _source(
    vault: Path,
    frag_id: str,
    *,
    title: str,
    praxis_type: PraxisType = PraxisType.HABIT,
    tier: PrivacyTier = PrivacyTier.PERSONAL,
    body: str = "A practice I keep.",
) -> None:
    """Write one explicit, model-typed source fragment."""
    fragment = Fragment(
        id=frag_id,
        title=title,
        source=FragmentSource(platform=SourcePlatform.MARKDOWN, author=Authorship.SELF),
        praxis_potential=PraxisPotential.EXPLICIT,
        praxis_type=praxis_type,
        privacy_tier=tier,
    )
    write_fragment_file(vault=vault, fragment=fragment, body=body)


def _three_cadences(vault: Path) -> None:
    """One model-written page per cadence."""
    _source(vault, "frag-sit", title="Morning sit")
    _source(
        vault, "frag-letter", title="Sunday letter", praxis_type=PraxisType.COMMITMENT
    )
    _source(vault, "frag-tired", title="Tired", praxis_type=PraxisType.INSIGHT)
    assert write_praxis_pages(vault).written == 3


def _hand_page(
    vault: Path,
    name: str,
    *,
    praxis_id: str,
    sources: list[str],
    derived_by: str | None = None,
) -> None:
    """Write a hand-made ``Daily`` page, as a pre-#2183 writer or an owner would."""
    meta: dict[str, Any] = {
        "type": "praxis",
        "id": praxis_id,
        "title": f"Page {name}",
        "praxis_type": "habit",
        "status": "proposed",
        "derived_from": sources,
        "privacy_tier": "personal",
    }
    if derived_by is not None:
        meta["derived_by"] = derived_by
    target = vault / "04-Praxis" / "Daily" / f"{name}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        frontmatter.dumps(frontmatter.Post("Body.", **meta)), encoding="utf-8"
    )


def _list(api: TestClient, **kwargs: Any) -> dict[str, Any]:
    """List at ``personal`` (or as *kwargs* say) and return the body."""
    response = api.get(PRAXIS_PATH, headers=headers(ceiling="personal", **kwargs))
    assert response.status_code == _HTTP_OK, response.text
    body: dict[str, Any] = response.json()
    return body


def test_lists_and_reads_one_page_per_cadence(api: TestClient, vault: Path) -> None:
    """Cadence order; every field; the read nests the page and adds its body."""
    _three_cadences(vault)

    listed = _list(api)

    assert listed["status"] == "ok"
    assert listed["tier_ceiling"] == "personal"
    assert listed["keyword_derived"] == 0
    assert [page["cadence"] for page in listed["pages"]] == [
        "Daily",
        "Seasonal",
        "Situational",
    ]
    daily = listed["pages"][0]
    assert daily["praxis_id"] == "praxis-frag-sit"
    assert daily["praxis_type"] == "habit"
    assert daily["status"] == "proposed"
    assert daily["title"] == "A practice I keep."
    assert daily["sources"] == [
        {"fragment_id": "frag-sit", "title": "Morning sit", "external_id": None}
    ]
    assert daily["derivation"] == {"potential": "model", "cadence": "model"}

    read = api.get(
        f"{PRAXIS_PATH}/praxis-frag-letter", headers=headers(ceiling="personal")
    )

    assert read.status_code == _HTTP_OK, read.text
    body = read.json()
    assert set(body) == {"status", "tier_ceiling", "page", "markdown"}
    assert body["page"] == listed["pages"][1]
    assert body["markdown"].startswith("Praxis `A practice I keep.`")


def test_an_intimate_sourced_page_is_absent_and_refused_like_a_made_up_id(
    api: TestClient, vault: Path
) -> None:
    """No id is an existence oracle: the envelopes are byte-identical."""
    _three_cadences(vault)
    _source(
        vault,
        "frag-dark",
        title=f"Dark {_INTIMATE_CANARY}",
        tier=PrivacyTier.INTIMATE,
        body=f"{_INTIMATE_CANARY} what I promised.",
    )
    write_praxis_pages(vault)

    listed = _list(api)
    intimate = api.get(
        f"{PRAXIS_PATH}/praxis-frag-dark", headers=headers(ceiling="personal")
    )
    made_up = api.get(f"{PRAXIS_PATH}/praxis-nope", headers=headers(ceiling="personal"))

    assert "praxis-frag-dark" not in [page["praxis_id"] for page in listed["pages"]]
    assert intimate.status_code == made_up.status_code == _HTTP_FORBIDDEN
    assert intimate.json()["code"] == "privacy_refused"
    assert blank_request_id(intimate.json()) == blank_request_id(made_up.json())
    assert _INTIMATE_CANARY not in json.dumps(listed) + intimate.text


def test_an_open_caller_is_not_served_a_personal_page(
    api: TestClient, vault: Path
) -> None:
    """The ceiling header decides, exactly as on ``/v1/reflections``."""
    _three_cadences(vault)

    response = api.get(PRAXIS_PATH, headers=headers())

    assert response.json()["pages"] == []


def test_a_keyword_derived_page_says_so_on_the_wire(
    api: TestClient, vault: Path
) -> None:
    """An unstamped (pre-#2183) page reports ``keyword`` and is counted."""
    _source(vault, "frag-old", title="Old")
    _hand_page(vault, "legacy", praxis_id="praxis-frag-old", sources=["frag-old"])

    listed = _list(api)
    read = api.get(
        f"{PRAXIS_PATH}/praxis-frag-old", headers=headers(ceiling="personal")
    )

    assert listed["keyword_derived"] == 1
    assert listed["pages"][0]["derivation"] == {
        "potential": "keyword",
        "cadence": "keyword",
    }
    assert read.json()["page"]["derivation"]["potential"] == "keyword"


def test_two_pages_claiming_one_id_are_refused(api: TestClient, vault: Path) -> None:
    """An ambiguous id authorizes neither page."""
    _source(vault, "frag-a", title="A")
    _hand_page(vault, "one", praxis_id="praxis-twin", sources=["frag-a"])
    _hand_page(vault, "two", praxis_id="praxis-twin", sources=["frag-a"])

    read = api.get(f"{PRAXIS_PATH}/praxis-twin", headers=headers(ceiling="personal"))

    assert read.json()["code"] == "privacy_refused"


def _put_entry(api: TestClient, external_id: str, *, token: str | None = None) -> str:
    """Write one journal entry over ``/v1`` and return the fragment id it became."""
    kwargs: dict[str, Any] = {"ceiling": "personal"}
    if token is not None:
        kwargs["token"] = token
    response = api.put(
        f"/v1/journal-entries/{external_id}",
        json={
            "content": f"Entry {external_id}: I sit each morning.",
            "tier": "personal",
        },
        headers=headers(**kwargs),
    )
    assert response.status_code == _HTTP_OK, response.text
    fragment_id: str = response.json()["fragment_id"]
    return fragment_id


def test_external_id_names_only_the_callers_own_journal_entry(
    api: TestClient, vault: Path
) -> None:
    """Own entry: its external id. Another consumer's entry or a plain note: null."""
    mine = _put_entry(api, "entry-42")
    theirs = _put_entry(api, "entry-7", token=OTHER_TOKEN)
    _source(vault, "frag-note", title="Note")
    _hand_page(
        vault,
        "mixed",
        praxis_id="praxis-mixed",
        sources=[mine, theirs, "frag-note"],
        derived_by="model",
    )

    read = api.get(f"{PRAXIS_PATH}/praxis-mixed", headers=headers(ceiling="personal"))
    as_other = api.get(
        f"{PRAXIS_PATH}/praxis-mixed",
        headers=headers(token=OTHER_TOKEN, ceiling="personal"),
    )

    assert read.status_code == _HTTP_OK, read.text
    assert [src["external_id"] for src in read.json()["page"]["sources"]] == [
        "entry-42",
        None,
        None,
    ]
    assert [src["external_id"] for src in as_other.json()["page"]["sources"]] == [
        None,
        "entry-7",
        None,
    ]


def test_a_caller_below_the_minor_is_neither_told_nor_served(api: TestClient) -> None:
    """A ``0.48`` caller gets ``incompatible_version`` and no capability."""
    listed = api.get(
        PRAXIS_PATH, headers=headers(minor=_BELOW_MINOR, ceiling="personal")
    )
    read = api.get(f"{PRAXIS_PATH}/praxis-x", headers=headers(minor=_BELOW_MINOR))
    old = api.get(CAPABILITIES_PATH, headers=headers(minor=_BELOW_MINOR)).json()
    new = api.get(CAPABILITIES_PATH, headers=headers(minor=_MINOR)).json()

    assert listed.status_code == read.status_code == _HTTP_CONFLICT
    assert listed.json()["code"] == "incompatible_version"
    assert "praxis" not in old["capabilities"]
    assert "praxis" in new["capabilities"]
    assert CAPABILITY_SINCE_MINOR[Capability.PRAXIS] == _MINOR


def test_an_unaddressable_id_is_invalid_request(api: TestClient) -> None:
    """An id no page could carry is refused on its shape, before any lookup."""
    response = api.get(f"{PRAXIS_PATH}/%7F", headers=headers(ceiling="personal"))

    assert response.status_code == _HTTP_UNPROCESSABLE
    assert response.json()["code"] == "invalid_request"


def test_the_audit_records_has_id_only(api: TestClient, vault: Path) -> None:
    """One entry per request; the id never reaches the trail."""
    _three_cadences(vault)

    api.get(PRAXIS_PATH, headers=headers(ceiling="personal"))
    api.get(f"{PRAXIS_PATH}/praxis-frag-sit", headers=headers(ceiling="personal"))

    lines = (vault / "00-Creek-Meta" / "audit" / "mcp.jsonl").read_text(
        encoding="utf-8"
    )
    mine = [
        json.loads(line)
        for line in lines.splitlines()
        if json.loads(line)["tool"] == "creek.praxis.read"
    ]
    assert [entry["args_summary"] for entry in mine] == [
        {"has_id": False},
        {"has_id": True},
    ]
    assert "frag-sit" not in "".join(
        line for line in lines.splitlines() if "creek.praxis.read" in line
    )


def _legacy_entry_source(vault: Path, external_id: str, *, staged_text: str) -> str:
    """Stage an unscoped (pre-0.16) journal entry and a fragment recording it.

    Returns:
        The fragment id, whose ``source.origin_key`` names the staged file.
    """
    staged = journal_staged_path(vault, external_id)
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(staged_text, encoding="utf-8")
    fragment = Fragment(
        id=f"frag-{external_id}",
        title="Legacy entry",
        source=FragmentSource(
            platform=SourcePlatform.JOURNAL,
            author=Authorship.SELF,
            origin_key=staged.relative_to(vault).as_posix(),
        ),
        privacy_tier=PrivacyTier.PERSONAL,
    )
    write_fragment_file(vault=vault, fragment=fragment, body="An old entry.")
    return fragment.id


def _source_external_ids(api: TestClient, praxis_id: str) -> list[str | None]:
    """Read one page at ``personal`` and return its sources' external ids."""
    response = api.get(
        f"{PRAXIS_PATH}/{praxis_id}", headers=headers(ceiling="personal")
    )
    assert response.status_code == _HTTP_OK, response.text
    return [src["external_id"] for src in response.json()["page"]["sources"]]


def test_a_pre_scope_entry_is_the_callers_only_when_it_is_the_sole_consumer(
    vault: Path,
) -> None:
    """The unscoped inbox belongs to the caller only with one configured consumer."""
    fragment_id = _legacy_entry_source(
        vault, "old-1", staged_text="---\nsource_id: old-1\n---\nAn old entry.\n"
    )
    _hand_page(
        vault,
        "legacy",
        praxis_id="praxis-legacy",
        sources=[fragment_id],
        derived_by="model",
    )
    sole = verifier({CONSUMER: (STRONG_TOKEN,)})

    with (
        client(vault_path=vault) as shared,
        client(vault_path=vault, verifier=sole) as own,
    ):
        assert _source_external_ids(shared, "praxis-legacy") == [None]
        assert _source_external_ids(own, "praxis-legacy") == ["old-1"]


@pytest.mark.parametrize(
    "staged_text",
    [
        "---\nsource_id: someone-else\n---\nA re-pointed entry.\n",
        "---\nsource_id: [unclosed\n---\nBroken.\n",
        "---\nsource_id: 7\n---\nNot a string.\n",
        "no front matter at all\n",
    ],
)
def test_a_staged_entry_that_does_not_re_derive_its_path_names_no_external_id(
    vault: Path, staged_text: str
) -> None:
    """A tampered, unparsable or id-less staged entry is never trusted."""
    fragment_id = _legacy_entry_source(vault, "old-2", staged_text=staged_text)
    _hand_page(vault, "p", praxis_id="praxis-p", sources=[fragment_id])

    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        assert _source_external_ids(api, "praxis-p") == [None]


def test_a_symlinked_or_missing_staged_entry_names_no_external_id(vault: Path) -> None:
    """The staged file must be a real file where the origin key says."""
    linked = _legacy_entry_source(
        vault, "old-3", staged_text="---\nsource_id: old-3\n---\nx\n"
    )
    staged = journal_staged_path(vault, "old-3")
    real = staged.with_name("real.md")
    staged.rename(real)
    staged.symlink_to(real)
    missing = _legacy_entry_source(
        vault, "old-4", staged_text="---\nsource_id: old-4\n---\nx\n"
    )
    journal_staged_path(vault, "old-4").unlink()
    _hand_page(vault, "p", praxis_id="praxis-p", sources=[linked, missing])

    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        assert _source_external_ids(api, "praxis-p") == [None, None]


def test_no_vault_is_unavailable_on_both_routes(tmp_path: Path) -> None:
    """A missing vault is ``503``, never an empty ``200``."""
    with client(vault_path=tmp_path / "absent") as api:
        listed = api.get(PRAXIS_PATH, headers=headers(ceiling="personal"))
        read = api.get(f"{PRAXIS_PATH}/praxis-x", headers=headers(ceiling="personal"))

    assert listed.status_code == read.status_code == _HTTP_UNAVAILABLE
    assert listed.json()["code"] == read.json()["code"] == "unavailable"


@pytest.mark.parametrize("reader", ["list_admitted", "read_admitted_id"])
def test_a_vault_read_fault_is_unavailable(
    api: TestClient, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """An ``OSError`` mid-read is ``503``, with nothing of it on the wire."""

    def _fault(*_args: object) -> None:
        msg = "LEAK-MARKER-2184 /secret/path"
        raise OSError(msg)

    monkeypatch.setattr(praxis_pages, reader, _fault)

    path = PRAXIS_PATH if reader == "list_admitted" else f"{PRAXIS_PATH}/praxis-x"
    response = api.get(path, headers=headers(ceiling="personal"))

    assert response.status_code == _HTTP_UNAVAILABLE
    assert "LEAK-MARKER" not in response.text


def _origin_source(vault: Path, frag_id: str, origin_key: str) -> str:
    """Write a fragment whose ``source.origin_key`` is exactly ``origin_key``."""
    fragment = Fragment(
        id=frag_id,
        title="Pointed entry",
        source=FragmentSource(
            platform=SourcePlatform.JOURNAL,
            author=Authorship.SELF,
            origin_key=origin_key,
        ),
        privacy_tier=PrivacyTier.PERSONAL,
    )
    write_fragment_file(vault=vault, fragment=fragment, body="Pointed.")
    return fragment.id


def _reads_of(monkeypatch: pytest.MonkeyPatch, targets: set[Path]) -> list[Path]:
    """Record every ``Path.read_text`` of one of ``targets``."""
    seen: list[Path] = []
    real_read = Path.read_text

    def _spy(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.resolve() in targets:
            seen.append(self)
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _spy)
    return seen


def test_an_origin_key_outside_the_callers_inbox_is_never_followed(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``origin_key`` is vault content, so it is contained before any read.

    An absolute path, a ``..`` escape, or another vault note each names no
    ``external_id``, and no file outside the caller's own inbox is opened.
    """
    outside = tmp_path / "outside.md"
    outside.write_text(
        "---\nsource_id: old-9\n---\nNot the vault's.\n", encoding="utf-8"
    )
    inbox = journal_staged_path(vault, "old-9").parent
    inbox.mkdir(parents=True, exist_ok=True)
    note = vault / "note.md"
    note.write_text("---\nsource_id: old-9\n---\nA plain note.\n", encoding="utf-8")
    keys = [
        str(outside),
        "../" + outside.name,
        inbox.relative_to(vault).as_posix() + "/../../note.md",
        "note.md",
    ]
    sources = [_origin_source(vault, f"frag-o{i}", key) for i, key in enumerate(keys)]
    _hand_page(vault, "p", praxis_id="praxis-p", sources=sources)
    outside_reads = _reads_of(monkeypatch, {outside.resolve(), note.resolve()})

    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        assert _source_external_ids(api, "praxis-p") == [None] * len(keys)
    assert outside_reads == []


def test_an_inbox_symlinked_out_of_the_vault_names_no_external_id(
    vault: Path, tmp_path: Path
) -> None:
    """A staged path resolving outside the vault is refused, though it re-derives."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    staged = journal_staged_path(vault, "old-8")
    (elsewhere / staged.name).write_text(
        "---\nsource_id: old-8\n---\nOutside.\n", encoding="utf-8"
    )
    staged.parent.parent.mkdir(parents=True, exist_ok=True)
    staged.parent.symlink_to(elsewhere, target_is_directory=True)
    fragment_id = _origin_source(
        vault, "frag-sym", staged.relative_to(vault).as_posix()
    )
    _hand_page(vault, "p", praxis_id="praxis-p", sources=[fragment_id])

    with client(
        vault_path=vault, verifier=verifier({CONSUMER: (STRONG_TOKEN,)})
    ) as api:
        assert _source_external_ids(api, "praxis-p") == [None]
