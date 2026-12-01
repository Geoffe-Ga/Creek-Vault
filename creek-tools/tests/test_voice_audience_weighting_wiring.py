"""The vault's ``voice_audience_weighting`` reaches the exemplar path (#1313).

The config section shipped with epic #632/#633/#634 and is honoured by the
voice *fingerprint*, but every construction on the *exemplar* path
(``VoiceProfileGenerator``, ``VoiceExemplarCollector``,
``generate_register_samples``) substituted a fresh
:class:`~creek.config.VoiceAudienceWeightingConfig`, so the vault's setting
was inert: ranking applied the 1.5x ``open`` multiplier even with
``enabled: false`` on disk.

Every test here runs from a **config-less working directory with
``CREEK_CONFIG`` unset**. That is not incidental — it is the half of the
suite that separates a real fix from one wired to the bare process-wide
``load_config()``, which resolves ``creek_config.yaml`` against the *current
directory* (``creek/config.py``) and never looks inside the vault. A fix
that satisfies the structural guard while sourcing config from the cwd stays
inert for ``creek report --type voice --vault X`` and would pass a suite that
set ``CREEK_CONFIG``.

Since #2161 a model chooses the exemplars (a deterministic fake here, the
``voice_model`` fixture), told each candidate's audience; the weighting no
longer ranks. What it still governs on this path is the profile's measured
``citation_density``, which these tests observe through the rate the profile's
voice prompt states. The tests that pinned the weighting's effect on the
ranking, the persisted sample set, the profile's sample passages and the
rhetorical-move tallies were deleted with the hand-weighted ranking and the
regex move counts: none of those outputs carries a weighted quantity any more.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from creek.cli import app
from creek.config import (
    CreekConfig,
    VoiceAudienceWeightingConfig,
    generate_default_config,
)
from creek.generate.voice import DEFAULT_MAX_PER_REGISTER
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools.report import report_tool

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pathlib import Path

    from tests.generate.voice_model import FakeVoiceModel

runner = CliRunner()


@pytest.fixture(autouse=True)
def _judged(voice_model: FakeVoiceModel) -> FakeVoiceModel:
    """Every report in this module runs with a configured (fake) voice model."""
    return voice_model


_CITED_BODY = "word " * 99 + "https://example.com/source"
"""100 words carrying one outbound link: a citation density of exactly 10.0."""

_UNCITED_BODY = "word " * 100
"""100 words carrying no citation signal: a density of 0.0."""

_CITE_RATE_RE = re.compile(r"you cite at roughly (?P<rate>[\d.]+) markers per 1000")


def _seed_citation_corpus(vault: Path) -> None:
    """Seed an OPEN fragment that cites and a PERSONAL one that does not.

    The profile's citation density is the audience-weighted mean of the two
    rates (10.0 and 0.0): ``5.0`` unweighted, ``6.0`` under the default 1.5x
    ``open`` authority, ``3.3`` under a 0.5x one.

    Args:
        vault: Vault root to seed.
    """
    _write_voice_fragment(vault, "a-open", tier="open", body=_CITED_BODY)
    _write_voice_fragment(vault, "b-personal", tier="personal", body=_UNCITED_BODY)


def _cite_rate(vault: Path, register: str = "confessional") -> str:
    """Return the citation rate a register's profile prompt states."""
    text = (vault / "07-Voice" / f"{register}-profile.md").read_text(encoding="utf-8")
    match = _CITE_RATE_RE.search(text)
    assert match is not None, text
    return match.group("rate")


_SAMPLES_SUBPATH = ("07-Voice", "Register-Samples")


def _voice_body(marker: str) -> str:
    """Return a body of 232 whitespace tokens: the marker plus 33 seven-word clauses."""
    return f"{marker} " + ("the creek of thought flows gently downstream " * 33)


def _write_voice_fragment(
    vault: Path,
    frag_id: str,
    *,
    tier: str = "personal",
    register: str = "confessional",
    confidence: str = "conviction",
    representativeness: str | None = None,
    body: str | None = None,
) -> Path:
    """Write one exemplar-eligible fragment with hand-built frontmatter.

    A local clone of ``tests/test_cli.py``'s helper rather than an import:
    private test helpers are not shared across modules in this suite (the
    house rule stated at ``tests/test_mcp_report_tier_ceiling.py``).

    ``title`` is set equal to *frag_id* so the ``_Summary.md`` wikilink is the
    unambiguous ``- [[<id>|<id>]]``, which is what the ordering assertions
    read.

    Args:
        vault: Vault root.
        frag_id: Fragment id, file stem and title.
        tier: ``privacy_tier`` value.
        register: ``voice.voice_register`` value.
        confidence: ``voice.confidence`` value.
        representativeness: Optional ``representativeness`` value; omitted
            from the frontmatter entirely when ``None``.
        body: Markdown body; defaults to a length-bonus-eligible body.

    Returns:
        Path of the written fragment file.
    """
    folder = vault / "01-Fragments" / "Journal"
    folder.mkdir(parents=True, exist_ok=True)
    rep_line = (
        f"representativeness: {representativeness}\n"
        if representativeness is not None
        else ""
    )
    target = folder / f"{frag_id}.md"
    target.write_text(
        f'---\ntype: fragment\nid: {frag_id}\ntitle: "{frag_id}"\n'
        f"source:\n  platform: journal\n  author: self\n"
        f"frequency:\n  primary: F5\n"
        f"wavelength:\n  phase: rising\n  mode: express\n"
        f"voice:\n  voice_register: {register}\n  confidence: {confidence}\n"
        f"privacy_tier: {tier}\n{rep_line}---\n"
        f"{body if body is not None else _voice_body(frag_id)}\n",
        encoding="utf-8",
    )
    return target


def _write_vault_config(
    vault: Path,
    *,
    enabled: bool,
    privacy_tier_authority: dict[str, float] | None = None,
    fingerprint_path: str | None = None,
) -> Path:
    """Seed ``<vault>/00-Creek-Meta/creek_config.yaml`` the way ``creek init`` does.

    Dumps the full :class:`~creek.config.CreekConfig` default model — the exact
    block ``generate_default_config`` writes into every scaffolded vault — with
    only the audience-weighting knob edited. Using the full dump rather than a
    minimal fragment is deliberate: it is the shape real vaults carry, and it
    proves the fix reads a realistic file rather than a hand-trimmed one.

    Args:
        vault: Vault root.
        enabled: Value for ``voice_audience_weighting.enabled``.
        privacy_tier_authority: Optional replacement authority map, for the
            custom-multiplier cases.
        fingerprint_path: Optional non-default ``ai_style.fingerprint_path``.
            The fingerprint fix moved ``ai_style`` onto the vault's config in
            the same line as the weighting, so this is what lets a test pin
            that half independently.

    Returns:
        Path of the written config file.
    """
    data: dict[str, Any] = CreekConfig().model_dump(mode="json")
    data["vault_path"] = str(vault)
    weighting: dict[str, Any] = data["voice_audience_weighting"]
    weighting["enabled"] = enabled
    if privacy_tier_authority is not None:
        weighting["privacy_tier_authority"] = privacy_tier_authority
    if fingerprint_path is not None:
        data["ai_style"]["fingerprint_path"] = fingerprint_path
    meta = vault / "00-Creek-Meta"
    meta.mkdir(parents=True, exist_ok=True)
    target = meta / "creek_config.yaml"
    target.write_text(yaml.dump(data, sort_keys=False), encoding="utf-8")
    return target


def _weighted_vault(
    tmp_path: Path,
    *,
    enabled: bool,
    name: str = "vault",
    privacy_tier_authority: dict[str, float] | None = None,
) -> Path:
    """Build a scaffolded vault whose own config sets the weighting knob.

    Args:
        tmp_path: Pytest temporary directory.
        enabled: Value for ``voice_audience_weighting.enabled``.
        name: Directory name, so one test can build two vaults.
        privacy_tier_authority: Optional replacement authority map.

    Returns:
        The vault root.
    """
    vault = tmp_path / name
    (vault / "01-Fragments" / "Journal").mkdir(parents=True, exist_ok=True)
    _write_vault_config(
        vault,
        enabled=enabled,
        privacy_tier_authority=privacy_tier_authority,
    )
    return vault


def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run from a directory holding no ``creek_config.yaml``, ``CREEK_CONFIG`` unset.

    This is the discipline that makes every assertion in this module
    load-bearing: with a cwd config in reach, a fix wired to the bare
    process-wide ``load_config()`` would pass while leaving
    ``creek report --vault X`` inert.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        tmp_path: Pytest temporary directory.
    """
    monkeypatch.delenv("CREEK_CONFIG", raising=False)
    nowhere = tmp_path / "nowhere"
    nowhere.mkdir(exist_ok=True)
    monkeypatch.chdir(nowhere)


def _summary_links(vault: Path, register: str = "confessional") -> list[str]:
    """Return the wikilink lines of a register's ``_Summary.md``, in order."""
    summary = vault.joinpath(*_SAMPLES_SUBPATH, register, "_Summary.md")
    return [
        line.strip()
        for line in summary.read_text(encoding="utf-8").splitlines()
        if line.startswith("- [[")
    ]


def _run_report(vault: Path, report_type: str, *args: str) -> None:
    """Invoke ``creek report --type <report_type> --vault <vault>``; assert exit 0."""
    result = runner.invoke(
        app,
        ["report", "--type", report_type, "--vault", str(vault), *args],
    )
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(("enabled", "rate"), [(False, "5.0"), (True, "6.0")])
def test_report_voice_weights_citation_density_by_the_vault_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    rate: str,
) -> None:
    """``enabled`` in the VAULT's config decides the profile's citation rate.

    The two vaults differ in exactly one config value and state two different
    rates, so neither result can be explained by the fixture.
    """
    _isolate(monkeypatch, tmp_path)
    vault = _weighted_vault(tmp_path, enabled=enabled)
    _seed_citation_corpus(vault)

    _run_report(vault, "voice")

    assert _cite_rate(vault) == rate


def _seed_cut_corpus(vault: Path) -> None:
    """Seed one OPEN fragment plus a full cap's worth of PERSONAL ones.

    ``z-open`` sorts last by id, so with the weighting **off** every fragment
    ties at base 5 and the ascending-id tiebreak cuts exactly ``z-open``. With
    it **on**, ``z-open``'s 1.5x multiplier lifts it to the front and a
    PERSONAL fragment is cut instead. That makes the top-N *set*, not merely
    its order, depend on the config value.

    Args:
        vault: Vault root to seed.
    """
    for index in range(DEFAULT_MAX_PER_REGISTER):
        _write_voice_fragment(vault, f"p-{index:02d}", tier="personal")
    _write_voice_fragment(vault, "z-open", tier="open")


def _persisted_stems(vault: Path, register: str = "confessional") -> set[str]:
    """Return the persisted sample filenames in *register*, minus the summary."""
    register_dir = vault.joinpath(*_SAMPLES_SUBPATH, register)
    if not register_dir.is_dir():
        return set()
    return {p.name for p in register_dir.glob("*.md") if p.name != "_Summary.md"}


def test_custom_privacy_tier_authority_reaches_the_citation_rate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator-set ``open`` authority below ``personal``'s lowers the rate."""
    _isolate(monkeypatch, tmp_path)
    vault = _weighted_vault(
        tmp_path,
        enabled=True,
        privacy_tier_authority={
            "open": 0.5,
            "personal": 1.0,
            "unclassified": 0.75,
            "intimate": 0.0,
        },
    )
    _seed_citation_corpus(vault)

    _run_report(vault, "voice")

    assert _cite_rate(vault) == "3.3"


def test_the_vault_config_beats_a_cwd_config_that_names_the_vault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no ``--vault``, the VAULT's own config still wins.

    Deliberately does not use :func:`_isolate`: this test needs a cwd config,
    because it pins the one case where the two resolutions genuinely diverge.
    ``creek report`` finds its vault from the cwd file, while the voice
    handlers re-resolve from the *resolved* vault path — so the cwd config
    names the vault and enables the weighting, and the vault's own config
    disables it. The vault's file is the intended winner for vault-scoped
    behaviour.
    """
    monkeypatch.delenv("CREEK_CONFIG", raising=False)
    vault = _weighted_vault(tmp_path, enabled=False)
    _seed_citation_corpus(vault)

    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    outer: dict[str, Any] = CreekConfig().model_dump(mode="json")
    outer["vault_path"] = str(vault)
    outer["voice_audience_weighting"]["enabled"] = True
    (cwd / "creek_config.yaml").write_text(
        yaml.dump(outer, sort_keys=False),
        encoding="utf-8",
    )
    monkeypatch.chdir(cwd)

    result = runner.invoke(app, ["report", "--type", "voice"])
    assert result.exit_code == 0, result.output

    assert _cite_rate(vault) == "5.0"


_MEMBERSHIP_CEILINGS = ["all", "open"]
assert len(_MEMBERSHIP_CEILINGS) == 2, (
    "An emptied parametrize list would silently skip the privacy cases and "
    "hide them behind a green gate."
)


@pytest.mark.parametrize("ceiling", _MEMBERSHIP_CEILINGS)
def test_weighting_can_never_widen_corpus_membership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ceiling: str,
) -> None:
    """No authority value can admit an intimate or above-ceiling fragment.

    The knob weights a measurement; membership is decided upstream and
    independently by ``within_ceiling`` and ``_eligible_register``, before the
    model is shown anything. So even a deliberately absurd ``intimate: 10.0``
    cannot pull an intimate fragment in — and under a narrowed ceiling an
    above-ceiling PERSONAL fragment stays out too.

    Asserted at both ceilings because the two gates are separate: the consent
    gate excludes intimate content at every ceiling, while ``--include-tier
    open`` additionally excludes PERSONAL.

    Note what this test is and is not. It would have passed against the
    pre-#1313 code too — back then the config was ignored outright, so
    ``intimate: 10.0`` was never applied to anything. It is therefore a
    forward-looking invariant guard, **not** evidence that the fix works;
    the ordering and membership tests above are that. What it protects is
    the property the fix makes newly reachable: now that operator-set
    authorities really do reach the ranking, this pins that they still
    cannot reach the gates.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest monkeypatch fixture.
        ceiling: The ``--include-tier`` value under test.
    """
    _isolate(monkeypatch, tmp_path)
    vault = _weighted_vault(
        tmp_path,
        enabled=True,
        privacy_tier_authority={
            "open": 1.5,
            "personal": 1.0,
            "unclassified": 0.75,
            "intimate": 10.0,
        },
    )
    _write_voice_fragment(vault, "a-open", tier="open")
    _write_voice_fragment(vault, "b-personal", tier="personal")
    _write_voice_fragment(vault, "c-intimate", tier="intimate")

    _run_report(vault, "voice", "--include-tier", ceiling)

    persisted = _persisted_stems(vault)
    links = " ".join(_summary_links(vault))
    # Positive control FIRST. Every assertion below is a non-membership claim,
    # and ``_persisted_stems`` returns an empty set for a missing directory —
    # so without proof that something WAS persisted, an outage would satisfy
    # the whole test.
    assert "a-open.md" in persisted, persisted
    assert "c-intimate.md" not in persisted, (
        "A 10.0 intimate authority pulled an INTIMATE fragment into the "
        "verbatim-copied register samples. The weighting must never override "
        "the consent gate."
    )
    assert "c-intimate" not in links
    if ceiling == "open":
        assert "b-personal.md" not in persisted, (
            "An above-ceiling PERSONAL fragment survived --include-tier open."
        )
        assert "b-personal" not in links


def test_shipped_default_config_is_byte_identical_to_the_code_default(
    tmp_path: Path,
) -> None:
    """Activation is a provable no-op for a vault nobody edited.

    ``generate_default_config`` dumps the full model, so every vault ``creek
    init`` ever created carries a literal ``voice_audience_weighting`` block.
    This asserts that block deserialises to exactly the object the exemplar
    path was already using — which is the whole reason activating the config
    is safe to ship without an opt-in flag.
    """
    target = tmp_path / "creek_config.yaml"
    generate_default_config(target)
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))

    seeded = VoiceAudienceWeightingConfig.model_validate(
        raw["voice_audience_weighting"],
    )
    assert seeded == VoiceAudienceWeightingConfig()


def _voice_tree(vault: Path) -> dict[str, list[str]]:
    """Return every ``07-Voice`` file's content, minus generation timestamps.

    Args:
        vault: Vault root.

    Returns:
        Mapping of relative path to its timestamp-free lines.
    """
    root = vault / "07-Voice"
    out: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        out[str(path.relative_to(root))] = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if "generated_at" not in line and "generated_date" not in line
        ]
    return out


def test_untouched_default_config_produces_unchanged_voice_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vault with the shipped default matches one with no config at all.

    "No config at all" is what the exemplar path effectively used before the
    fix — the fabricated ``VoiceAudienceWeightingConfig()``. Byte-identical
    ``07-Voice/`` output between the two (timestamps excluded) is the direct
    evidence that operators who never touched the knob see no change.
    """
    _isolate(monkeypatch, tmp_path)
    seeded = _weighted_vault(tmp_path, enabled=True, name="seeded")
    bare = tmp_path / "bare"
    (bare / "01-Fragments" / "Journal").mkdir(parents=True)
    (bare / "00-Creek-Meta").mkdir(parents=True)
    for vault in (seeded, bare):
        _seed_cut_corpus(vault)

    _run_report(seeded, "voice")
    _run_report(bare, "voice")

    seeded_tree = _voice_tree(seeded)
    # Non-emptiness first: two empty trees compare equal, so without this the
    # assertion below would pass just as happily if the report wrote nothing
    # at all — proving no-op-ness by producing no output either way.
    assert len(seeded_tree) > 1, seeded_tree
    assert seeded_tree == _voice_tree(bare)


def test_lexicon_output_is_invariant_to_the_audience_weighting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _judged: FakeVoiceModel,
) -> None:
    """The lexicon is unranked, therefore unweighted — pinned as a tripwire.

    This test exists **instead of** threading ``audience_weighting`` into
    ``generate_lexicon``. That edit would be a no-op no test could fail on:
    ``collect_all_exemplars`` performs no ranking or capping,
    ``extract_patterns`` is called there with no ``weights=``, and
    ``build_lexicon`` reads ``patterns`` only for ``metaphor_families``. See
    the ``Note:`` on :func:`creek.generate.lexicon.generate_lexicon`.

    Unlike a structural-guard exclusion, this goes red the day the lexicon
    starts consuming a weighted metric — at which point the deliberate
    decision it pins needs revisiting rather than silently rotting.
    """
    _isolate(monkeypatch, tmp_path)
    on_vault = _weighted_vault(tmp_path, enabled=True, name="on")
    off_vault = _weighted_vault(tmp_path, enabled=False, name="off")
    for vault in (on_vault, off_vault):
        _seed_cut_corpus(vault)
        # Give the one OPEN fragment a borrowed term the fake model names and
        # quotes verbatim into `glossary.md`. That is what gives the tripwire
        # teeth: if `collect_all_exemplars` ever gained a weighted ranking or
        # a cap, `z-open` would leave one side's corpus and this sentence
        # would vanish from one glossary only.
        _write_voice_fragment(
            vault,
            "z-open",
            tier="open",
            body=(
                "The sangha is not the point and the dharma is not the point. "
                + _voice_body("z-open")
            ),
        )

    def borrowings(notes: list[str]) -> dict[str, object]:
        """Name the two borrowings wherever their sentence appears."""
        sentence = "The sangha is not the point and the dharma is not the point."
        quotes = [
            {"note": index, "sentence": sentence}
            for index, note in enumerate(notes, start=1)
            if sentence in note
        ]
        return {
            "metaphor_families": [],
            "rhetorical_moves": [],
            "coinages": [],
            "borrowed_terms": [
                {"term": term, "tradition": "buddhist", "quotes": quotes}
                for term in ("sangha", "dharma")
            ],
        }

    _judged.extract = borrowings
    _run_report(on_vault, "lexicon")
    _run_report(off_vault, "lexicon")

    def _lexicon_tree(vault: Path) -> dict[str, list[str]]:
        root = vault / "07-Voice" / "Lexicon"
        return {
            str(p.relative_to(root)): [
                line
                for line in p.read_text(encoding="utf-8").splitlines()
                if "generated_date" not in line and "generated_at" not in line
            ]
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    on_tree = _lexicon_tree(on_vault)
    assert on_tree, "The lexicon report wrote nothing to assert on."
    # Pin the lever, so the invariance below is a real observation rather than
    # a comparison of two outputs that happen to contain nothing distinctive.
    # ``z-open``'s borrowed terms must actually be reaching the glossary; if a
    # refactor stops them, this fails loudly instead of leaving the tripwire
    # silently toothless.
    glossary = "\n".join(on_tree["glossary.md"])
    assert "sangha" in glossary and "dharma" in glossary, glossary[:400]

    assert on_tree == _lexicon_tree(off_vault)


def _fingerprint(vault: Path) -> dict[str, Any]:
    """Return the persisted voice fingerprint as a dict."""
    path = vault / "00-Creek-Meta" / "voice-fingerprint.json"
    return dict(json.loads(path.read_text(encoding="utf-8")))


_PERSONAL_ZEROED_AUTHORITY = {
    "open": 1.5,
    "personal": 0.0,
    "unclassified": 0.75,
    "intimate": 0.0,
}
"""The shipped tier authorities with ``personal`` zeroed, for the fingerprint.

Needed because the *shipped* map has no reachable zero on that path. Its only
``0.0`` is ``intimate``, and ``_eligible_texts`` drops intimate fragments
before it ever multiplies an authority in — so under the defaults every
eligible fragment keeps a positive weight and ``fragment_count`` is the same
with the weighting on or off. Every other factor bottoms out at ``0.1``
(``platform_authority["journal"]``) or ``0.3``
(``representativeness_authority["reference"]``), never zero.

Zeroing ``personal`` puts a genuine ``if weight > 0.0`` exclusion within
reach, which is what turns the persisted ``fragment_count`` into an exact
integer observable. The alternative — comparing feature *rates* — is not
available on this fixture: every extractor in ``FINGERPRINT_FEATURES`` returns
the same value for every :func:`_voice_body`, so a weighted mean over them
equals the unweighted one and the two artifacts come out byte-identical.
Passing the same map to both vaults keeps ``enabled`` the only difference
between them, and proves the whole config object reaches ``build_fingerprint``
rather than a boolean.
"""


def _seed_fingerprint_corpus(vault: Path) -> None:
    """Seed one OPEN and one PERSONAL fragment for the fingerprint path.

    Both are ``journal``/``self`` and non-intimate, so both clear the
    authorship and privacy filters and the only thing that can separate them is
    the audience authority. Under :data:`_PERSONAL_ZEROED_AUTHORITY` the
    PERSONAL fragment's combined weight is exactly ``0.0``, and on this path —
    unlike the exemplar path — a zero weight is a membership gate rather than a
    de-ranking.

    Args:
        vault: Vault root to seed.
    """
    _write_voice_fragment(vault, "f-open", tier="open")
    _write_voice_fragment(vault, "f-personal", tier="personal")


def _fingerprint_vaults(tmp_path: Path) -> tuple[Path, Path]:
    """Build the ``(weighted, unweighted)`` fingerprint vault pair.

    Both carry :data:`_PERSONAL_ZEROED_AUTHORITY` and the same two fragments;
    they differ in ``voice_audience_weighting.enabled`` and nothing else.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        The enabled vault and the disabled vault.
    """
    vaults: list[Path] = []
    for name, enabled in (("on", True), ("off", False)):
        vault = _weighted_vault(
            tmp_path,
            enabled=enabled,
            name=name,
            privacy_tier_authority=_PERSONAL_ZEROED_AUTHORITY,
        )
        _seed_fingerprint_corpus(vault)
        vaults.append(vault)
    return vaults[0], vaults[1]


def test_cli_fingerprint_reads_the_vault_config_not_the_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``report --type fingerprint --vault X`` honours X's own config.

    This site *looked* wired before #1313 — it did read
    ``voice_audience_weighting`` — but through a bare ``load_config()``, which
    resolves against the current directory and never opens the vault's file.
    From a config-less cwd it therefore ran on built-in defaults and silently
    ignored ``--vault``. Only a test that refuses to set ``CREEK_CONFIG`` or
    chdir into the vault can see that.

    The observable is ``fragment_count``, pinned by value on both sides: a
    ``0.0`` authority is a genuine membership gate here (``if weight > 0.0``
    in ``_eligible_texts``), so the weighted run fingerprints one fragment and
    the unweighted run fingerprints both. Asserting the two artifacts merely
    *differ* would be weaker and, on this corpus, wrong — see
    :data:`_PERSONAL_ZEROED_AUTHORITY`.
    """
    _isolate(monkeypatch, tmp_path)
    on_vault, off_vault = _fingerprint_vaults(tmp_path)

    _run_report(on_vault, "fingerprint")
    _run_report(off_vault, "fingerprint")

    assert _fingerprint(on_vault)["fragment_count"] == 1
    assert _fingerprint(off_vault)["fragment_count"] == 2


_CUSTOM_FINGERPRINT_PATH = "00-Creek-Meta/custom-fingerprint.json"
"""A non-default ``ai_style.fingerprint_path``, to pin the other half."""


def test_fingerprint_reads_ai_style_from_the_vault_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fingerprint fix moved ``ai_style`` onto the vault's config as well.

    ``_report_fingerprint`` derived BOTH ``ai_style`` and
    ``voice_audience_weighting`` from one bare ``load_config()``, so replacing
    it with the vault-scoped resolution corrected two config sections in a
    single line. The weighting half is covered by the ranking tests; without
    this one a mutant that reverted only the ``ai_style`` half would survive
    every other assertion in the module.

    ``fingerprint_path`` is the observable because it decides where the
    artifact is written — a claim no ranking assertion can make.
    """
    _isolate(monkeypatch, tmp_path)
    vault = tmp_path / "vault"
    (vault / "01-Fragments" / "Journal").mkdir(parents=True)
    _write_vault_config(
        vault,
        enabled=True,
        fingerprint_path=_CUSTOM_FINGERPRINT_PATH,
    )
    _seed_fingerprint_corpus(vault)

    _run_report(vault, "fingerprint")

    assert (vault / _CUSTOM_FINGERPRINT_PATH).is_file(), (
        "The fingerprint did not land at the vault config's fingerprint_path, "
        "so ai_style is still being read from the cwd rather than the vault."
    )
    assert not (vault / "00-Creek-Meta" / "voice-fingerprint.json").exists()


def _mcp_report(vault: Path, report_type: str, ceiling: TierCeiling) -> None:
    """Drive the MCP ``report`` tool directly and assert it did not refuse."""
    result = report_tool(
        vault_path=vault,
        report_type=report_type,
        privacy_tier_ceiling=ceiling,
        consumer="test",
    )
    assert result.get("status") != "refused", result


def test_mcp_voice_report_reads_the_vault_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP ``report_type="voice"`` tool honours the vault's weighting.

    Asserted on the PROFILE, deliberately, not on ``Register-Samples/``: the
    MCP voice tool does not write register samples, and that divergence from
    the CLI is a recorded decision (#1204), not an oversight to tidy up here.
    """
    _isolate(monkeypatch, tmp_path)
    on_vault = _weighted_vault(tmp_path, enabled=True, name="on")
    off_vault = _weighted_vault(tmp_path, enabled=False, name="off")
    _seed_citation_corpus(on_vault)
    _seed_citation_corpus(off_vault)

    _mcp_report(on_vault, "voice", TierCeiling.ALL)
    _mcp_report(off_vault, "voice", TierCeiling.ALL)

    assert _cite_rate(on_vault) == "6.0"
    assert _cite_rate(off_vault) == "5.0"
    assert not (on_vault / "07-Voice" / "Register-Samples").exists(), (
        "The MCP voice tool wrote register samples. That it does not is a "
        "recorded decision (#1204); if it changes, this module needs the "
        "membership assertions the CLI half already carries."
    )


def test_mcp_fingerprint_report_reads_the_vault_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP ``report_type="fingerprint"`` tool honours the vault's weighting.

    Same bare-``load_config()`` defect as the CLI fingerprint handler, on the
    other surface. ``fingerprint`` is tier-blind, so it is served only at the
    ``ALL`` ceiling, and its refusal below that is asserted by
    ``tests/test_mcp_report_tier_ceiling.py`` rather than restated here.
    """
    _isolate(monkeypatch, tmp_path)
    on_vault, off_vault = _fingerprint_vaults(tmp_path)

    _mcp_report(on_vault, "fingerprint", TierCeiling.ALL)
    _mcp_report(off_vault, "fingerprint", TierCeiling.ALL)

    assert _fingerprint(on_vault)["fragment_count"] == 1
    assert _fingerprint(off_vault)["fragment_count"] == 2


_AUTHENTICITY_CASES = [(True, "ON"), (False, "OFF")]
assert len(_AUTHENTICITY_CASES) == 2, (
    "An emptied parametrize list would silently skip both halves of the "
    "voice-authenticity assertion and hide the fix behind a green gate."
)


@pytest.mark.parametrize(("enabled", "expected"), _AUTHENTICITY_CASES)
def test_voice_authenticity_reports_the_vaults_weighting_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool,
    expected: str,
) -> None:
    """``creek voice-authenticity`` reports the vault's setting, not a default.

    ``_probe_audience_mix`` previously constructed a fresh
    ``VoiceAudienceWeightingConfig()`` and reported its ``enabled`` value —
    so the diagnostic printed ``ON`` for every vault in existence, including
    ones that had switched the feature off. A diagnostic reporting its own
    default back as an observation is worse than no diagnostic.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest monkeypatch fixture.
        enabled: The vault's configured value.
        expected: The literal token the summary line must carry.
    """
    _isolate(monkeypatch, tmp_path)
    vault = _weighted_vault(tmp_path, enabled=enabled)
    _write_voice_fragment(vault, "a-personal", tier="personal")

    result = runner.invoke(app, ["voice-authenticity", "--vault", str(vault)])
    assert result.exit_code == 0, result.output
    # The audience-mix line runs past the 80-column default and Rich soft-wraps
    # it, so whitespace is collapsed before matching. Without this the
    # assertion is really about where the line happened to break, and
    # ``weighting:`` and its value can land on opposite sides of the fold.
    assert f"weighting: {expected}" in " ".join(result.output.split())

    as_json = runner.invoke(
        app,
        ["voice-authenticity", "--vault", str(vault), "--json"],
    )
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.output)
    assert payload["audience_mix"]["weighting_active"] is enabled


def test_mcp_config_resolution_stays_lazy_for_config_less_report_types(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale vault config must not break the report types that never read one.

    ``_vault_config`` is called inside the three voice generators rather than
    at ``report_tool``'s fan-out, and this is the test that keeps it there.
    That fan-out serves all eleven report types, eight of which read no config
    at all. ``CreekConfig`` forbids extra keys, so resolving eagerly would turn
    a stale-but-harmless ``<vault>/00-Creek-Meta/creek_config.yaml`` — one an
    older creek wrote, or an operator typo'd — into an unhandled
    ``ValidationError`` on ``report_type="tags"``, a type that worked fine
    before #1313.

    Written as a guard against a plausible future "simplification" (hoisting
    the resolution to the one obvious place) rather than against today's code.
    """
    _isolate(monkeypatch, tmp_path)
    vault = tmp_path / "vault"
    (vault / "01-Fragments" / "Journal").mkdir(parents=True)
    meta = vault / "00-Creek-Meta"
    meta.mkdir(parents=True)
    data: dict[str, Any] = CreekConfig().model_dump(mode="json")
    data["vault_path"] = str(vault)
    data["a_key_no_creek_version_ever_had"] = True
    (meta / "creek_config.yaml").write_text(
        yaml.dump(data, sort_keys=False),
        encoding="utf-8",
    )
    _write_voice_fragment(vault, "a-personal", tier="personal")

    # Sanity: that config really is unloadable, so the test is not vacuous.
    with pytest.raises(ValidationError):
        CreekConfig.model_validate(data)

    _mcp_report(vault, "tags", TierCeiling.ALL)


def test_fill_voice_step_honours_the_vault_audience_weighting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``creek fill`` reaches ``_report_voice`` unattended, and it obeys there too.

    ``fill`` is the "make my vault prod-ready" umbrella, and its
    ``report/voice`` step is how most vaults ever get register samples at all
    (#879) — so the vault's config has to reach the exemplar path down that
    route, not only down the one an operator types by hand.

    The plan is built by the production ``_build_fill_steps`` and its own
    ``report/voice`` entry is invoked, rather than driving the whole command.
    ``creek fill``'s first step, ``link/embeddings``, instantiates a
    ``SentenceTransformer``, which reaches for model weights over the network;
    ``fill`` catches the failure and carries on, so the command would still
    *work*, but a unit test that waits on an HTTP timeout is not hermetic.
    Nothing is stubbed in exchange: the callable invoked here is the production
    lambda, calling the production ``_report_voice`` with the production
    arguments, so a weighting dropped on that route still fails this.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest monkeypatch fixture.
    """
    from creek.cli import _build_fill_steps, _load_config_for_vault

    _isolate(monkeypatch, tmp_path)
    vault = _weighted_vault(tmp_path, enabled=False)
    _seed_citation_corpus(vault)

    steps = dict(
        _build_fill_steps(vault, _load_config_for_vault(vault), with_compost=False),
    )
    assert "report/voice" in steps
    steps["report/voice"]()

    assert _cite_rate(vault) == "5.0"
