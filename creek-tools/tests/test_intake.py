"""What every incoming note gets before it is written: a tier and a scan.

The owner's rule (2026-12-23): what they bring in is Personal unless they mark
it, one file or a whole import at a time, and everything is scanned for secrets
and personal details. The secrets below are synthetic.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import frontmatter
import pytest
from typer.testing import CliRunner

from creek.cli import app
from creek.config import RedactionConfig
from creek.ingest.base import IngestedFragment
from creek.ingest.intake import (
    FLAG_ONLY,
    FLAGGED_KEY,
    MASKED,
    MASKED_KEY,
    IntakeTally,
    SecretScan,
    settle_tier,
    take_in,
)
from creek.ingest.markdown import MarkdownIngestor
from creek.ingest.pipeline import run_ingest
from creek.models import Fragment, FragmentSource, PrivacyTier, SourcePlatform
from creek.redact.patterns import PATTERN_METADATA

if TYPE_CHECKING:
    from pathlib import Path

_CARD = "4111 1111 1111 1111"
_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
_KEY_LINES = ("synthetickeymaterial" * 3 + "\n") * 3
_PEM_LABEL = "RSA PRIVATE" + " KEY"
_PEM = f"-----BEGIN {_PEM_LABEL}-----\n{_KEY_LINES}-----END {_PEM_LABEL}-----"


def _item(
    body: str, *, title: str = "A note", tier: str = "unclassified"
) -> IngestedFragment:
    """Assemble an incoming note, as an ingestor would."""
    return IngestedFragment(
        fragment=Fragment(
            id="frag-intake000001",
            title=title,
            source=FragmentSource(platform=SourcePlatform.MARKDOWN),
            privacy_tier=PrivacyTier(tier),
        ),
        body=body,
        extra_frontmatter={"kept": "as it was"},
    )


def _scan(**settings: object) -> SecretScan:
    """Build a scan from redaction settings."""
    return SecretScan(RedactionConfig(**settings))


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """The least of a vault an import will write to."""
    root = tmp_path / "vault"
    for folder in ("00-Creek-Meta", "01-Fragments"):
        (root / folder).mkdir(parents=True)
    return root


def _only_note(vault: Path) -> frontmatter.Post:
    """Load the one note the import wrote."""
    (path,) = (vault / "01-Fragments").rglob("*.md")
    return frontmatter.load(str(path))


def _import(
    vault: Path, source: Path, tier: PrivacyTier | None = None, *, resort: float = 0.0
) -> list[str]:
    """Import *source* and return the warnings the operator saw."""
    said: list[str] = []
    result = run_ingest(
        ingestor_cls=MarkdownIngestor,
        source_type="markdown",
        input_path=source,
        vault_path=vault,
        privacy_tier=tier,
        reclassify_threshold=resort,
        on_warning=said.append,
    )
    assert result.errors == []
    return said


class TestTier:
    """Personal unless marked, by file or as a whole."""

    @pytest.mark.parametrize(
        ("own", "declared", "filed"),
        [
            ("unclassified", None, "personal"),
            ("unclassified", "open", "open"),
            ("unclassified", "intimate", "intimate"),
            ("open", None, "open"),
            ("intimate", None, "intimate"),
            ("intimate", "open", "intimate"),
            ("open", "intimate", "intimate"),
        ],
    )
    def test_the_more_private_mark_holds(
        self, own: str, declared: str | None, filed: str
    ) -> None:
        """Neither mark can lower the other, and no mark is Personal."""
        whole = None if declared is None else PrivacyTier(declared)

        assert settle_tier(PrivacyTier(own), whole) is PrivacyTier(filed)

    @pytest.mark.parametrize(
        ("mark", "filed"),
        [
            ("", "personal"),
            ("privacy_tier:\n", "personal"),
            ("privacy_tier: null\n", "personal"),
            ('privacy_tier: ""\n', "personal"),
            ("privacy_tier: open\n", "open"),
        ],
    )
    def test_a_file_marks_itself_in_its_own_front_matter(
        self, vault: Path, tmp_path: Path, mark: str, filed: str
    ) -> None:
        """Even a diary about recovery is Personal until its owner says so."""
        source = tmp_path / "in"
        source.mkdir()
        (source / "diary.md").write_text(
            f"---\n{mark}title: Diary\n---\nNinety days of sobriety today.\n",
            encoding="utf-8",
        )

        _import(vault, source)

        assert _only_note(vault)["privacy_tier"] == filed

    def test_a_whole_import_marks_a_file_whose_own_mark_is_empty(
        self, vault: Path, tmp_path: Path
    ) -> None:
        """An empty mark says nothing, so the import's own holds."""
        source = tmp_path / "diary.md"
        source.write_text("---\nprivacy_tier:\n---\nA quiet day.\n", encoding="utf-8")

        _import(vault, source, PrivacyTier.INTIMATE)

        assert _only_note(vault)["privacy_tier"] == "intimate"

    def test_an_emptied_mark_in_the_vault_is_personal_after_an_edit(
        self, vault: Path, tmp_path: Path
    ) -> None:
        """The rewrite used to read ``null`` as a word it did not know."""
        source = tmp_path / "in"
        source.mkdir()
        diary = source / "diary.md"
        diary.write_text("A quiet day by the river.\n", encoding="utf-8")
        _import(vault, source)
        (note,) = (vault / "01-Fragments").rglob("*.md")
        filed = note.read_text(encoding="utf-8")
        assert "privacy_tier: personal\n" in filed
        emptied = filed.replace("privacy_tier: personal\n", "privacy_tier:\n")
        note.write_text(emptied, encoding="utf-8")

        diary.write_text("Nothing of the first text is left.\n", encoding="utf-8")
        _import(vault, source, resort=0.9)

        assert _only_note(vault).content == "Nothing of the first text is left."
        assert _only_note(vault)["privacy_tier"] == "personal"

    def test_the_command_line_names_a_file_it_left_out(
        self, vault: Path, tmp_path: Path
    ) -> None:
        """A mark nobody can read keeps its file out, and the run says which."""
        source = tmp_path / "in"
        source.mkdir()
        for name, mark in (("empty", ""), ("typo", " intimat")):
            (source / f"{name}.md").write_text(
                f"---\nprivacy_tier:{mark}\n---\nThe {name} one.\n", encoding="utf-8"
            )
        common = ["--type", "markdown", "--input", str(source), "--vault", str(vault)]

        result = CliRunner().invoke(app, ["ingest", *common, "--yes"])

        said = "".join(result.output.split())
        assert "Ingested1fragment(s).Errors:1" in said
        assert "typo.md" in said.partition("Errors:1")[2]
        assert _only_note(vault).content == "The empty one."

    def test_the_command_line_marks_a_whole_import(
        self, vault: Path, tmp_path: Path
    ) -> None:
        """``creek ingest --tier intimate`` files every note as Intimate."""
        source = tmp_path / "in"
        source.mkdir()
        (source / "diary.md").write_text("A quiet day.\n", encoding="utf-8")
        common = ["--type", "markdown", "--input", str(source), "--vault", str(vault)]

        result = CliRunner().invoke(
            app, ["ingest", *common, "--yes", "--tier", "intimate"]
        )

        assert result.exit_code == 0, result.output
        assert _only_note(vault)["privacy_tier"] == "intimate"

    def test_the_command_line_refuses_a_tier_it_does_not_know(
        self, vault: Path, tmp_path: Path
    ) -> None:
        """A typo writes nothing rather than filing at a guess."""
        common = ["--type", "markdown", "--input", str(tmp_path), "--vault", str(vault)]

        result = CliRunner().invoke(app, ["ingest", *common, "--tier", "privat"])

        assert result.exit_code == 2
        assert list((vault / "01-Fragments").rglob("*.md")) == []


class TestScan:
    """Dangerous findings are masked; ordinary ones are only named."""

    def test_every_pattern_is_either_masked_or_flagged(self) -> None:
        """A pattern added later is masked until someone decides otherwise."""
        assert frozenset(PATTERN_METADATA) == MASKED | FLAG_ONLY
        assert not MASKED & FLAG_ONLY
        assert {"private_key", "password", "credit_card", "ssn"} <= MASKED

    @pytest.mark.parametrize(
        ("text", "secret", "kind"),
        [
            (f"aws {_AWS_KEY} here", _AWS_KEY, "api_key"),
            (f"card {_CARD} here", _CARD, "credit_card"),
            ("ssn 219-09-9999 here", "219-09-9999", "ssn"),
            ("password: hunter2xyz here", "hunter2xyz", "password"),
            (f"key\n{_PEM}\nhere", "synthetickeymaterial", "private_key"),
        ],
    )
    def test_a_secret_is_masked_and_named(
        self, text: str, secret: str, kind: str
    ) -> None:
        """The words around it survive; the secret does not."""
        stored, masked, _flagged = _scan().scan(text)

        assert secret not in stored
        assert stored.endswith("here")
        assert kind in masked

    @pytest.mark.parametrize(
        ("text", "kind"),
        [
            ("write to ada@example.com", "email"),
            ("call 415-555-0199 later", "phone_number"),
            ("the box at 192.168.0.17", "ipv4"),
            ("session 012KEDndipumwysQwPrzuBHV", "high_entropy_string"),
        ],
    )
    def test_a_personal_detail_is_named_and_left(self, text: str, kind: str) -> None:
        """The owner's own words are not edited over a phone number."""
        assert _scan().scan(text) == (text, set(), {kind})

    @pytest.mark.parametrize(
        "text",
        [
            "https://example.com/articles/how-to-build-a-second-brain-quickly",
            "/Users/ada/Documents/journal/2026",
            "journal-2026-07-31-evening-pages.md",
            "adepthood-entry-2026-07-31T06-12-00Z",
            "Woke at 06:12:33 and slept badly.",
        ],
    )
    def test_ordinary_text_is_not_called_random(self, text: str) -> None:
        """A list that names every link teaches the owner to ignore it."""
        assert _scan().scan(text) == (text, set(), set())

    def test_the_settings_turn_it_off_or_only_report(self) -> None:
        """``enabled`` and ``dry_run`` mean here what they mean elsewhere."""
        text = "password: hunter2xyz"

        assert _scan(enabled=False).scan(text) == (text, set(), set())
        assert _scan(dry_run=True).scan(text) == (text, set(), {"password"})

    def test_a_custom_pattern_is_masked(self) -> None:
        """A pattern the owner added is one they want gone."""
        stored, masked, _ = _scan(custom_patterns={"badge": r"BADGE-\d+"}).scan(
            "badge BADGE-42 lost"
        )

        assert "BADGE-42" not in stored
        assert masked == {"badge"}

    def test_an_unreadable_config_still_scans(self, vault: Path) -> None:
        """A typo in the settings must not switch the scan off."""
        (vault / "creek_config.yaml").write_text("redaction: [", encoding="utf-8")

        _stored, masked, _ = SecretScan.for_vault(vault).scan("password: hunter2xyz")

        assert masked == {"password"}


class TestTakeIn:
    """The two rules together, on the note that is written."""

    def test_the_title_is_scanned_too(self) -> None:
        """A chat export's first line becomes the title, secret and all."""
        taken = take_in(_item("nothing", title="password: hunter2xyz"), _scan())

        assert "hunter2xyz" not in taken.fragment.title
        assert taken.extra_frontmatter[MASKED_KEY] == ["password"]

    def test_a_clean_note_gains_no_keys(self) -> None:
        """Only its tier is settled."""
        item = _item("a quiet day")

        taken = take_in(item, _scan())

        assert taken.extra_frontmatter == {"kept": "as it was"}
        assert taken.body == item.body
        assert taken.fragment.privacy_tier == PrivacyTier.PERSONAL
        assert item.fragment.privacy_tier == PrivacyTier.UNCLASSIFIED

    def test_an_import_masks_the_note_and_leaves_the_file(
        self, vault: Path, tmp_path: Path
    ) -> None:
        """The operator is told what was found, never what it said."""
        source = tmp_path / "in"
        source.mkdir()
        text = f"Card {_CARD}, mail ada@example.com.\n"
        (source / "note.md").write_text(text, encoding="utf-8")

        said = _import(vault, source)

        note = _only_note(vault)
        assert _CARD not in note.content
        assert note[MASKED_KEY] == ["credit_card"]
        assert note[FLAGGED_KEY] == ["email"]
        assert (source / "note.md").read_text(encoding="utf-8") == text
        assert [line for line in said if "note(s)" in line] == [
            "Masked in the notes written (the imported files are unchanged): "
            "credit card in 1 note(s).",
            "Found and left in the notes written: email in 1 note(s).",
        ]

        assert _import(vault, source) == [], "an unchanged re-import says nothing"

    def test_an_edit_refreshes_what_the_note_is_said_to_hold(
        self, vault: Path, tmp_path: Path
    ) -> None:
        """A secret added later is masked, and one taken out loses its label."""
        source = tmp_path / "in"
        source.mkdir()
        file = source / "note.md"
        for text, masked in (
            ("a quiet day\n", None),
            ("a quiet day, password: hunter2xyz\n", ["password"]),
            ("a quiet day again\n", None),
        ):
            file.write_text(text, encoding="utf-8")
            _import(vault, source)

            note = _only_note(vault)
            assert "hunter2xyz" not in note.content
            assert note.get(MASKED_KEY) == masked

    def test_a_quiet_run_has_nothing_to_say(self) -> None:
        """No finding means no sentence."""
        tally = IntakeTally()
        tally.add(_item("a quiet day"))

        assert tally.advisories() == []
