"""A paced voice pass lets the content lock go while it sleeps (#2337).

#2226 put the ``/v1`` voice pass under the managed :class:`~creek._pacing.CpuPacer`,
but the pass ran wholly inside ``hold_content_mutation``, so every pacer sleep
held the vault's content-mutation lock and an upload (or a classify or link
pass) arriving meanwhile was refused ``busy`` for the whole of a long, paced
pass. Now every pacer consultation happens with the lock let go, and the pass
takes it back before it writes.

Letting go is only safe because nothing read before a release is written from
without being read again after it: a fragment withdrawn, re-tiered or edited
while the lock was let go is re-read under the lock before its register's
samples or profile are written, so it is dropped, or written as it now is.

The pacer is a stand-in that never sleeps: each consultation probes the lock
and may act as a foreground writer would, so every assertion is on an exact,
deterministic sequence of calls with no real clock involved.
"""

from __future__ import annotations

import base64
import os
from typing import TYPE_CHECKING, Any, Final

import pytest

import creek.generate.voice as voice_module
from creek._fslock import VaultLockTimeoutError, vault_lock
from creek._pacing import CpuPacer
from creek.vault.mutations import content_mutation_lock_path
from creek_mcp.tier_ceiling import TierCeiling
from creek_mcp.tools import voice_profiles as voice_profiles_module
from creek_mcp.tools.upload import upload_tool
from tests.generate.voice_model import FakeVoiceModel, voice_judge

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from creek.generate.voice_judge import VoiceJudge

_FRAGMENTS: Final[int] = 5
"""Three confessional and two analytical exemplars in every test vault."""

_SAMPLES: Final[tuple[str, str]] = ("Register-Samples", "**/*.md")
"""Where under ``07-Voice`` the pass copies its register samples."""

_PROFILES: Final[tuple[str, str]] = (".", "*-profile.md")
"""Where under ``07-Voice`` the pass writes its register profiles."""

# The order the pass consults the pacer in, for the five-fragment vault: the
# samples walk reads ana-0, ana-1, conf-0, conf-1, conf-2 (calls 1-5); the
# confessional register is written, then paced once per sample (6-8); the
# analytical register likewise (9-10); then the profiles walk (11-15).
_SAMPLES_WALK_AFTER_CONF_0: Final[int] = 5
_BETWEEN_REGISTERS: Final[int] = 6
_PROFILES_WALK_AFTER_CONF_0: Final[int] = 15


def _fragment_text(frag_id: str, register: str, *, tier: str, body: str) -> str:
    """Return one exemplar-eligible fragment file's text."""
    return (
        f'---\ntype: fragment\nid: "{frag_id}"\ntitle: "Title {frag_id}"\n'
        "source:\n  platform: journal\n  author: self\n"
        f"voice:\n  voice_register: {register}\n  confidence: conviction\n"
        f"privacy_tier: {tier}\n---\n{body}\n"
    )


def _body(frag_id: str) -> str:
    """Return a body that names its fragment, so any copy of it is findable."""
    return f"{frag_id} the creek flows on. It carries the sediment downstream. " * 10


def _path(vault: Path, frag_id: str) -> Path:
    """Return where *frag_id*'s fragment file lives."""
    return vault / "01-Fragments" / "Journal" / f"{frag_id}.md"


def _register_of(frag_id: str) -> str:
    """Return the register the fixture gives *frag_id*."""
    return "analytical" if frag_id.startswith("ana-") else "confessional"


def _rewrite(vault: Path, frag_id: str, *, tier: str, body: str) -> None:
    """Replace *frag_id*'s file atomically, as every vault writer does."""
    target = _path(vault, frag_id)
    staging = target.with_suffix(".tmp")
    staging.write_text(
        _fragment_text(frag_id, _register_of(frag_id), tier=tier, body=body),
        encoding="utf-8",
    )
    os.replace(staging, target)


def _vault(tmp_path: Path, name: str = "vault") -> Path:
    """Return a vault with three confessional and two analytical exemplars."""
    vault = tmp_path / name
    for sub in ("00-Creek-Meta/State", "00-Creek-Meta/audit", "01-Fragments"):
        (vault / sub).mkdir(parents=True)
    _path(vault, "x").parent.mkdir(parents=True)
    for frag_id in ("conf-0", "conf-1", "conf-2", "ana-0", "ana-1"):
        _rewrite(vault, frag_id, tier="personal", body=_body(frag_id))
    return vault


def _lock_is_free(vault: Path) -> bool:
    """Return whether a writer could take *vault*'s content lock right now."""
    try:
        with vault_lock(content_mutation_lock_path(vault), timeout=0):
            return True
    except VaultLockTimeoutError:
        return False


def _as_writer(vault: Path, change: Callable[[], None]) -> Callable[[], None]:
    """Return *change*, run the way a foreground writer runs: under the lock."""

    def run() -> None:
        with vault_lock(content_mutation_lock_path(vault), timeout=0):
            change()

    return run


class _ProbingPacer(CpuPacer):
    """A pacer that never sleeps: it probes the lock and may act as a writer.

    Attributes:
        calls: How many times the pass consulted it.
        free: Whether the content lock was free at each consultation.
    """

    def __init__(
        self, vault: Path, actions: Mapping[int, Callable[[], None]] | None = None
    ) -> None:
        """Probe *vault*'s lock, running ``actions[n]`` at the n-th call."""
        super().__init__(1.0)
        self._vault = vault
        self._actions = dict(actions or {})
        self.calls = 0
        self.free: list[bool] = []

    def pace(self) -> float:
        """Record whether the lock is free, run this call's action; owe nothing."""
        self.calls += 1
        self.free.append(_lock_is_free(self._vault))
        action = self._actions.get(self.calls)
        if action is not None:
            action()
        return 0.0


@pytest.fixture(autouse=True)
def _fake_judge(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the ``/v1`` tool's judge be a fresh deterministic fake model."""

    def _judge(*_args: object) -> VoiceJudge:
        return voice_judge(FakeVoiceModel())

    monkeypatch.setattr(voice_profiles_module, "voice_judge_for", _judge)


def _run(vault: Path, pacer: CpuPacer | None) -> dict[str, Any]:
    """Run the ``/v1`` voice pass over *vault* with *pacer*."""
    return voice_profiles_module.voice_profiles_tool(
        vault_path=vault,
        privacy_tier_ceiling=TierCeiling.ALL,
        consumer="test",
        pacer=pacer,
    )


def _voice_files(vault: Path, where: tuple[str, str]) -> dict[str, str]:
    """Return the files *where* names, by relative path, timestamps dropped."""
    folder, pattern = where
    root = vault / "07-Voice" / folder
    return {
        str(path.relative_to(root)): "\n".join(
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.startswith(("generated_at:", "generated_date:"))
        )
        for path in sorted(root.glob(pattern))
    }


def _mentions(vault: Path, where: tuple[str, str], frag_id: str) -> list[str]:
    """Return the files *where* names whose name or text mentions *frag_id*."""
    return [
        name
        for name, text in _voice_files(vault, where).items()
        if frag_id in name or frag_id in text
    ]


def test_every_pacer_consultation_finds_the_content_lock_free(
    tmp_path: Path,
) -> None:
    """The pass never sleeps holding the lock, and still writes what it did."""
    vault = _vault(tmp_path)
    pacer = _ProbingPacer(vault)

    result = _run(vault, pacer)

    assert result["status"] == "ok", result
    assert result["samples_written"] == _FRAGMENTS
    assert pacer.calls == _PROFILES_WALK_AFTER_CONF_0
    assert pacer.free == [True] * pacer.calls


def test_the_lock_is_held_again_once_the_pass_returns_to_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every fragment read and every write happens with the lock held."""
    vault = _vault(tmp_path)
    reads: list[bool] = []
    real_load = voice_module._load_fragment_with_body

    def _probing_load(md_file: Path) -> object:
        reads.append(_lock_is_free(vault))
        return real_load(md_file)

    monkeypatch.setattr(voice_module, "_load_fragment_with_body", _probing_load)

    result = _run(vault, _ProbingPacer(vault))

    assert result["status"] == "ok", result
    assert reads
    assert not any(reads)


def test_an_upload_during_a_paced_sleep_is_accepted_and_changes_no_result(
    tmp_path: Path,
) -> None:
    """The acceptance test of #2337: the upload lands, the pass is unchanged."""
    vault = _vault(tmp_path, "paced")
    uploads: list[dict[str, Any]] = []

    def _upload() -> None:
        uploads.append(
            upload_tool(
                vault_path=vault,
                filename="notes.txt",
                content_base64=base64.b64encode(b"a note about the river").decode(),
                external_id="u-during-pass",
                tier="open",
                privacy_tier_ceiling=TierCeiling.ALL,
                wait_for_lock=False,
            )
        )

    paced = _run(vault, _ProbingPacer(vault, {1: _upload}))
    plain_vault = _vault(tmp_path, "plain")
    plain = _run(plain_vault, None)

    assert [upload["status"] for upload in uploads] == ["ok"], uploads
    assert paced == plain
    assert _voice_files(vault, _SAMPLES) == _voice_files(plain_vault, _SAMPLES)
    assert _voice_files(vault, _PROFILES) == _voice_files(plain_vault, _PROFILES)


@pytest.mark.parametrize(
    ("call", "frag_id"),
    [
        (_SAMPLES_WALK_AFTER_CONF_0, "conf-0"),
        (_BETWEEN_REGISTERS, "ana-0"),
    ],
    ids=["mid-walk", "between-registers"],
)
@pytest.mark.parametrize("change", ["withdrawn", "re-tiered-intimate"])
def test_a_fragment_changed_while_the_lock_was_let_go_is_not_sampled(
    tmp_path: Path, call: int, frag_id: str, change: str
) -> None:
    """A sample is never written from a read taken before the lock was let go."""
    vault = _vault(tmp_path)

    def _change() -> None:
        if change == "withdrawn":
            _path(vault, frag_id).unlink()
        else:
            _rewrite(vault, frag_id, tier="intimate", body=_body(frag_id))

    result = _run(vault, _ProbingPacer(vault, {call: _as_writer(vault, _change)}))

    assert result["status"] == "ok", result
    assert result["samples_written"] == _FRAGMENTS - 1
    assert _mentions(vault, _SAMPLES, frag_id) == []
    assert _mentions(vault, _PROFILES, frag_id) == []


def test_a_fragment_edited_while_the_lock_was_let_go_is_sampled_as_it_now_is(
    tmp_path: Path,
) -> None:
    """A fragment still eligible after the change is re-read, not dropped."""
    vault = _vault(tmp_path)
    edited = "conf-0 was rewritten while the pass slept. " * 10

    def _edit() -> None:
        _rewrite(vault, "conf-0", tier="personal", body=edited)

    result = _run(
        vault,
        _ProbingPacer(vault, {_SAMPLES_WALK_AFTER_CONF_0: _as_writer(vault, _edit)}),
    )

    assert result["status"] == "ok", result
    assert result["samples_written"] == _FRAGMENTS
    sample = vault / "07-Voice" / "Register-Samples" / "confessional" / "conf-0.md"
    assert edited.strip() in sample.read_text(encoding="utf-8")


def test_a_fragment_withdrawn_during_the_profiles_walk_leaves_its_profile(
    tmp_path: Path,
) -> None:
    """The profiles half re-reads its register before it writes the profile."""
    vault = _vault(tmp_path)

    def _withdraw() -> None:
        _path(vault, "conf-0").unlink()

    result = _run(
        vault,
        _ProbingPacer(
            vault, {_PROFILES_WALK_AFTER_CONF_0: _as_writer(vault, _withdraw)}
        ),
    )

    assert result["status"] == "ok", result
    assert _mentions(vault, _PROFILES, "conf-0") == []
    assert _mentions(vault, _PROFILES, "conf-1") != []
