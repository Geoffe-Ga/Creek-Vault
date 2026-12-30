"""Tier-A consumption of the bot-capture dir (#687).

The CrawDad bot appends ``discord-capture/<channel>/<date>.jsonl`` in the
lowercase Discord message schema. The last class covers the privacy tier the
operator declared for a channel (#1262), read off the note that was written.
These tests prove the creek side reshapes that
dir into the Data-Package layout and ingests it via the existing
``DiscordIngestor`` — with no parser rewrite — and that a backfill that overlaps
the live stream is idempotent at ingest (stable message ids).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import frontmatter
import pytest

from creek.config import DiscordSourceConfig
from creek.ingest.discord import (
    ingest_capture_dir,
    stage_capture_as_data_package,
)

if TYPE_CHECKING:
    from pathlib import Path


def _make_vault(tmp_path: Path) -> Path:
    """Scaffold the minimal vault folders the writer needs."""
    vault = tmp_path / "vault"
    for d in ("00-Creek-Meta/Processing-Log", "01-Fragments/Messages"):
        (vault / d).mkdir(parents=True, exist_ok=True)
    return vault


def _capture_line(*, msg_id: str, ts: str, content: str) -> str:
    """One JSONL line in the schema CrawDad's MessageCapture writes."""
    return json.dumps(
        {
            "id": msg_id,
            "timestamp": ts,
            "content": content,
            "author": {"name": "Ada"},
        }
    )


def _tiered_line(
    msg_id: str,
    minute: int,
    *,
    channel_id: str = "555",
    reply_to: str | None = None,
    **extra: Any,
) -> str:
    """One line as CrawDad has written it since #1262, plus *extra* keys.

    ``crawdad/tests/test_capture.py`` pins the same keys on the writing side.
    Minutes ten or more apart make separate notes.
    """
    record: dict[str, Any] = {
        "id": msg_id,
        "timestamp": f"2026-06-26T10:{minute:02d}:00+00:00",
        "content": f"message {msg_id} is a thought worth keeping",
        "channelId": channel_id,
        "author": {"id": "7", "name": "Ada", "isBot": False},
    }
    if reply_to is not None:
        record["reference"] = {"messageId": reply_to}
    return json.dumps(record | extra)


def _write_capture(
    capture_dir: Path, channel: str, date: str, lines: list[str]
) -> None:
    """Append capture *lines* to ``<capture_dir>/<channel>/<date>.jsonl``."""
    path = capture_dir / channel / f"{date}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _fragments(vault: Path) -> list[Path]:
    """Every fragment markdown file under 01-Fragments."""
    return sorted((vault / "01-Fragments").rglob("*.md"))


class TestCaptureSubpathConfig:
    """The capture dir is a vault-relative, traversal-safe config field."""

    def test_default_is_discord_capture(self) -> None:
        """The bot-capture dir defaults to ``discord-capture``."""
        assert DiscordSourceConfig().capture_subpath == "discord-capture"

    def test_absolute_path_rejected(self) -> None:
        """An absolute capture path is refused (must stay in the vault)."""
        try:
            DiscordSourceConfig(capture_subpath="/etc/discord")
        except ValueError as exc:
            assert "vault-relative" in str(exc)
        else:  # pragma: no cover - the assertion above is the contract
            msg = "expected ValueError for absolute capture_subpath"
            raise AssertionError(msg)

    def test_parent_traversal_rejected(self) -> None:
        """A ``..``-traversing capture path is refused."""
        try:
            DiscordSourceConfig(capture_subpath="../escape")
        except ValueError as exc:
            assert "vault-relative" in str(exc)
        else:  # pragma: no cover - the assertion above is the contract
            msg = "expected ValueError for parent-traversing capture_subpath"
            raise AssertionError(msg)


class TestStageCaptureAsDataPackage:
    """Reshaping the capture dir produces the Data-Package layout the parser reads."""

    def test_reshapes_deduped_and_sorted(self, tmp_path: Path) -> None:
        """Lines across files dedupe by id and sort chronologically."""
        capture = tmp_path / "discord-capture"
        _write_capture(
            capture,
            "general",
            "2026-06-26",
            [
                _capture_line(
                    msg_id="100", ts="2026-06-26T10:00:00+00:00", content="hi"
                ),
                _capture_line(
                    msg_id="098", ts="2026-06-26T09:58:00+00:00", content="earlier"
                ),
                _capture_line(  # duplicate id (live stream + backfill overlap)
                    msg_id="100", ts="2026-06-26T10:00:00+00:00", content="hi"
                ),
            ],
        )
        staging = tmp_path / "staging"
        stage_capture_as_data_package(capture, staging)

        messages_file = staging / "messages" / "general" / "messages.json"
        messages = json.loads(messages_file.read_text(encoding="utf-8"))
        assert [m["id"] for m in messages] == ["098", "100"]  # deduped + sorted
        channel = json.loads(
            (staging / "messages" / "general" / "channel.json").read_text(
                encoding="utf-8"
            )
        )
        assert channel["name"] == "general"

    def test_missing_capture_dir_is_noop(self, tmp_path: Path) -> None:
        """A non-existent capture dir reshapes to nothing (no crash)."""
        staging = tmp_path / "staging"
        stage_capture_as_data_package(tmp_path / "absent", staging)
        assert not (staging / "messages").exists()


class TestIngestCaptureDir:
    """End-to-end: a capture dir becomes vault fragments, idempotently."""

    def test_ingests_messages(self, tmp_path: Path) -> None:
        """A captured message lands as a fragment in the vault."""
        vault = _make_vault(tmp_path)
        capture = tmp_path / "discord-capture"
        _write_capture(
            capture,
            "general",
            "2026-06-26",
            [
                _capture_line(
                    msg_id="100",
                    ts="2026-06-26T10:00:00+00:00",
                    content="a private reflection worth keeping in the vault",
                )
            ],
        )

        written = ingest_capture_dir(capture, vault)

        assert written > 0
        assert len(_fragments(vault)) == written

    def test_overlapping_rerun_is_idempotent(self, tmp_path: Path) -> None:
        """A second ingest over an overlapping capture writes no duplicate."""
        vault = _make_vault(tmp_path)
        capture = tmp_path / "discord-capture"
        _write_capture(
            capture,
            "general",
            "2026-06-26",
            [
                _capture_line(
                    msg_id="100",
                    ts="2026-06-26T10:00:00+00:00",
                    content="a private reflection worth keeping in the vault",
                )
            ],
        )
        ingest_capture_dir(capture, vault)
        before = len(_fragments(vault))
        assert before > 0

        # Backfill re-captures the same id into a later file; ingest again.
        _write_capture(
            capture,
            "general",
            "2026-06-27",
            [
                _capture_line(
                    msg_id="100",
                    ts="2026-06-26T10:00:00+00:00",
                    content="a private reflection worth keeping in the vault",
                )
            ],
        )
        ingest_capture_dir(capture, vault)

        assert len(_fragments(vault)) == before  # stable id -> no duplicate


class TestDeclaredTier:
    """The tier declared for the channel is the tier of the note (#1262)."""

    @staticmethod
    def _ingest(tmp_path: Path, lines: list[str]) -> Path:
        """Ingest *lines* as one channel's capture; return the vault."""
        vault = _make_vault(tmp_path)
        capture = tmp_path / "discord-capture"
        _write_capture(capture, "general", "2026-06-26", lines)
        ingest_capture_dir(capture, vault)
        return vault

    @staticmethod
    def _tiers(vault: Path) -> dict[str, str]:
        """Map each captured message's number to its note's tier on disk."""
        return {
            word: str(post["privacy_tier"])
            for path in _fragments(vault)
            for post in (frontmatter.load(str(path)),)
            for line in post.content.splitlines()
            if line.startswith("**Ada**: message ")
            for word in (line.split()[2],)
        }

    @pytest.mark.parametrize("tier", ["open", "personal", "intimate"])
    def test_the_note_lands_at_the_declared_tier(
        self, tmp_path: Path, tier: str
    ) -> None:
        """What the operator declared is what the note's header says."""
        vault = self._ingest(tmp_path, [_tiered_line("1", 0, privacy_tier=tier)])

        assert self._tiers(vault) == {"1": tier}

    def test_an_intimate_note_is_kept_out_of_the_voice_proxy(
        self, tmp_path: Path
    ) -> None:
        """The field derived from the tier is written to match it."""
        vault = self._ingest(tmp_path, [_tiered_line("1", 0, privacy_tier="intimate")])

        (path,) = _fragments(vault)
        assert frontmatter.load(str(path))["voice_proxy_eligible"] is False

    def test_an_old_record_without_the_new_fields_lands_personal(
        self, tmp_path: Path
    ) -> None:
        """A tree an older bot wrote still ingests, and never as ``open``."""
        old = _capture_line(
            msg_id="1",
            ts="2026-06-26T10:00:00+00:00",
            content="message 1 is a thought worth keeping",
        )

        assert self._tiers(self._ingest(tmp_path, [old])) == {"1": "personal"}

    @pytest.mark.parametrize("blank", [None, "", "unclassified"])
    def test_a_blank_tier_lands_personal(
        self, tmp_path: Path, blank: str | None
    ) -> None:
        """A tier that says nothing is no tier, so it is not ``open`` either."""
        vault = self._ingest(tmp_path, [_tiered_line("1", 0, privacy_tier=blank)])

        assert self._tiers(vault) == {"1": "personal"}

    @pytest.mark.parametrize("unreadable", ["all", "intimte", "OPEN", 3, ["open"]])
    def test_a_tier_nobody_can_read_lands_intimate(
        self, tmp_path: Path, unreadable: object
    ) -> None:
        """A mark with a typo in it may have meant ``intimate`` (ADR-0021).

        ``all`` is one of these: it is how far a reader may see, not a level.
        """
        vault = self._ingest(tmp_path, [_tiered_line("1", 0, privacy_tier=unreadable)])

        assert self._tiers(vault) == {"1": "intimate"}

    def test_each_message_keeps_the_tier_it_was_captured_at(
        self, tmp_path: Path
    ) -> None:
        """A channel declared differently later does not change earlier notes."""
        vault = self._ingest(
            tmp_path,
            [
                _tiered_line("1", 0, privacy_tier="intimate"),
                _tiered_line("2", 20, privacy_tier="personal"),
                _tiered_line("3", 40, privacy_tier="open"),
            ],
        )

        assert self._tiers(vault) == {"1": "intimate", "2": "personal", "3": "open"}

    def test_a_note_takes_the_strictest_tier_of_its_messages(
        self, tmp_path: Path
    ) -> None:
        """Messages a minute apart are one note, as private as its most private."""
        vault = self._ingest(
            tmp_path,
            [
                _tiered_line("1", 0, privacy_tier="open"),
                _tiered_line("2", 1, privacy_tier="intimate"),
                _tiered_line("3", 2, privacy_tier="open"),
            ],
        )

        assert self._tiers(vault) == dict.fromkeys("123", "intimate")

    def test_a_reply_is_as_private_as_what_it_quotes(self, tmp_path: Path) -> None:
        """The quoted words stand in the reply's note, so their tier does too."""
        vault = self._ingest(
            tmp_path,
            [
                _tiered_line("1", 0, privacy_tier="intimate"),
                _tiered_line("2", 20, privacy_tier="open"),
                _tiered_line("3", 40, privacy_tier="open", reply_to="1"),
            ],
        )

        assert self._tiers(vault) == {"1": "intimate", "2": "open", "3": "intimate"}

    def test_an_old_record_takes_the_strictest_tier_its_channel_names(
        self, tmp_path: Path
    ) -> None:
        """What an older bot wrote in an ``intimate`` channel is not ``personal``."""
        vault = self._ingest(
            tmp_path,
            [
                _tiered_line("1", 0),
                _tiered_line("2", 20, privacy_tier="open"),
                _tiered_line("3", 40, privacy_tier="intimate"),
            ],
        )

        assert self._tiers(vault) == {"1": "intimate", "2": "open", "3": "intimate"}

    def test_an_old_record_in_an_open_channel_is_still_personal(
        self, tmp_path: Path
    ) -> None:
        """Only a record that says ``open`` lands ``open``."""
        vault = self._ingest(
            tmp_path,
            [_tiered_line("1", 0), _tiered_line("2", 20, privacy_tier="open")],
        )

        assert self._tiers(vault) == {"1": "personal", "2": "open"}

    def test_a_repeated_message_keeps_its_strictest_tier(self, tmp_path: Path) -> None:
        """A second line for one message cannot take its tier away."""
        vault = self._ingest(
            tmp_path,
            [
                _tiered_line("1", 0, privacy_tier="intimate"),
                _tiered_line("1", 0, privacy_tier="open"),
                _tiered_line("1", 0),
            ],
        )

        assert self._tiers(vault) == {"1": "intimate"}

    @pytest.mark.parametrize(
        ("owners", "recorded"),
        [("intimate", "open"), ("personal", "open"), ("open", "intimate")],
    )
    def test_reading_again_never_moves_a_tier_the_owner_set(
        self, tmp_path: Path, owners: str, recorded: str
    ) -> None:
        """A note in the vault is the owner's to mark, whatever the record says."""
        vault = self._ingest(tmp_path, [_tiered_line("1", 0, privacy_tier=recorded)])
        (path,) = _fragments(vault)
        post = frontmatter.load(str(path))
        post["privacy_tier"] = owners
        path.write_text(frontmatter.dumps(post), encoding="utf-8")

        ingest_capture_dir(tmp_path / "discord-capture", vault)

        assert self._tiers(vault) == {"1": owners}

    def test_a_note_filed_before_the_upgrade_is_not_filed_twice(
        self, tmp_path: Path
    ) -> None:
        """The new fields are not part of what makes a note the same note."""
        old = _capture_line(
            msg_id="1",
            ts="2026-06-26T10:00:00+00:00",
            content="message 1 is a thought worth keeping",
        )
        vault = self._ingest(tmp_path, [old])

        self._ingest(tmp_path, [_tiered_line("1", 0, privacy_tier="intimate")])

        assert self._tiers(vault) == {"1": "personal"}
        assert len(_fragments(vault)) == 1

    def test_the_staged_channel_keeps_its_real_id_and_tier(
        self, tmp_path: Path
    ) -> None:
        """The folder is the channel's name; the package keeps its Discord id."""
        capture = tmp_path / "discord-capture"
        lines = [
            _tiered_line("1", 0),
            _tiered_line("2", 20, privacy_tier="open"),
            _tiered_line("3", 40, privacy_tier="intimate"),
        ]
        _write_capture(capture, "general", "2026-06-26", lines)
        staging = tmp_path / "staging"

        stage_capture_as_data_package(capture, staging)

        staged = json.loads(
            (staging / "messages/general/channel.json").read_text(encoding="utf-8")
        )
        assert staged == {"id": "555", "name": "general", "privacy_tier": "intimate"}

    def test_two_channels_with_one_name_are_not_given_one_id(
        self, tmp_path: Path
    ) -> None:
        """A folder two channels share says neither's id."""
        capture = tmp_path / "discord-capture"
        _write_capture(
            capture,
            "general",
            "2026-06-26",
            [_tiered_line("1", 0), _tiered_line("2", 20, channel_id="556")],
        )
        staging = tmp_path / "staging"

        stage_capture_as_data_package(capture, staging)

        staged = json.loads(
            (staging / "messages/general/channel.json").read_text(encoding="utf-8")
        )
        assert staged == {"id": "general", "name": "general"}

    def test_a_message_flagged_as_a_bots_is_left_out(self, tmp_path: Path) -> None:
        """The flag is the one the Discord filter already reads."""
        bot = {"id": "8", "name": "Ada", "isBot": True}
        vault = self._ingest(
            tmp_path, [_tiered_line("1", 0), _tiered_line("2", 20, author=bot)]
        )

        assert self._tiers(vault) == {"1": "personal"}
