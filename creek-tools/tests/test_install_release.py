"""The installer, the release files it downloads, and the workflow that makes them.

``install.sh`` runs on computers we never see, so what it promises is pinned
here: it refuses what it cannot install, it refuses a damaged download, and the
versions it names are the versions the release was built with. The whole install
runs for real on a Mac and on Linux in ``.github/workflows/release.yml``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any, Final

import pytest

from creek import __version__
from tests.shell_command_support import WORKFLOWS_DIR, load_yaml

_CREEK_TOOLS: Final[Path] = Path(__file__).resolve().parents[1]
_INSTALLER: Final[Path] = _CREEK_TOOLS.parent / "install.sh"
_RELEASE: Final[Path] = WORKFLOWS_DIR / "release.yml"
_WHEEL: Final = "creek_tools-9.9.9-py3-none-any.whl"


def _script(path: Path, body: str) -> None:
    """Write an executable shell script."""
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def release(tmp_path: Path) -> Path:
    """Return a folder of release files, stamped 9.9.9, with true checksums."""
    folder = tmp_path / "release"
    folder.mkdir()
    (folder / _WHEEL).write_text("wheel", encoding="utf-8")
    (folder / "constraints.txt").write_text("typer==1\n", encoding="utf-8")
    tool = ["sha256sum"] if shutil.which("sha256sum") else ["shasum", "-a", "256"]
    sums = subprocess.run(
        [*tool, _WHEEL, "constraints.txt"],
        cwd=folder,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    (folder / "SHA256SUMS").write_text(sums, encoding="utf-8")
    text = _INSTALLER.read_text(encoding="utf-8")
    (folder / "install.sh").write_text(
        text.replace("@CREEK_VERSION@", "9.9.9"), encoding="utf-8"
    )
    return folder


def _install(
    release: Path, *, system: str = "Linux", machine: str = "x86_64", macos: str = "15"
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the installer on a pretend computer.

    Args:
        release: The folder of release files.
        system: What ``uname -s`` answers.
        machine: What ``uname -m`` answers.
        macos: What ``sw_vers -productVersion`` answers.

    Returns:
        The finished run, and every line ``uv`` was called with.
    """
    bin_dir = release.parent / "bin"
    bin_dir.mkdir()
    calls = release.parent / "uv-calls"
    calls.touch()
    _script(
        bin_dir / "uname",
        f'case "$1" in -m) echo {machine} ;; *) echo {system} ;; esac',
    )
    _script(bin_dir / "sw_vers", f"echo {macos}")
    _script(bin_dir / "creek", "echo doctor ran")
    _script(
        bin_dir / "uv",
        f'echo "$*" >> "{calls}"\n[ "$2" = dir ] && echo "{bin_dir}"\nexit 0',
    )
    run = subprocess.run(
        ["sh", str(release / "install.sh")],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(release.parent),
            "CREEK_RELEASE_URL": release.as_uri(),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return run, calls.read_text(encoding="utf-8")


def test_it_installs_this_release_with_its_tested_versions(release: Path) -> None:
    """The wheel goes in under the release's constraints, then the check runs."""
    run, calls = _install(release)
    assert run.returncode == 0, run.stderr
    assert "--constraints" in calls
    assert _WHEEL in calls
    assert "doctor ran" in run.stdout


def test_a_damaged_download_is_not_installed(release: Path) -> None:
    """A changed file stops the install before ``uv`` is asked for anything."""
    (release / _WHEEL).write_text("something else", encoding="utf-8")
    run, calls = _install(release)
    assert run.returncode != 0
    assert "damaged" in run.stderr
    assert "install" not in calls


@pytest.mark.parametrize(
    ("system", "machine", "macos", "reason"),
    [
        ("Darwin", "x86_64", "15.1", "Apple chip"),
        ("Darwin", "arm64", "13.7", "macOS 14"),
        ("MINGW64_NT", "x86_64", "", "macOS and Linux only"),
    ],
)
def test_a_computer_it_cannot_serve_is_told_before_any_download(
    release: Path, system: str, machine: str, macos: str, reason: str
) -> None:
    """The refusal says why, and nothing is downloaded or installed."""
    run, calls = _install(release, system=system, machine=machine, macos=macos)
    assert run.returncode == 1
    assert reason in run.stderr
    assert "Downloading" not in run.stdout
    assert not calls


def test_a_supported_mac_is_served(release: Path) -> None:
    """The Apple-chip path is the one buyers take."""
    run, _ = _install(release, system="Darwin", machine="arm64", macos="14.0")
    assert run.returncode == 0, run.stderr


def test_the_repository_copy_says_where_the_real_one_is() -> None:
    """Without a version there is nothing to download, so it says so."""
    run = subprocess.run(
        ["sh", str(_INSTALLER)], capture_output=True, text=True, check=False
    )
    assert run.returncode == 1
    assert "https://github.com/Geoffe-Ga/Creek-Vault/releases" in run.stderr


def test_the_package_reports_the_version_it_is_released_as() -> None:
    """``creek --version`` and the wheel's file name come from two places."""
    project = tomllib.loads(
        (_CREEK_TOOLS / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    assert project["version"] == __version__


def test_the_installer_and_the_workflow_pin_ci_s_uv() -> None:
    """One uv builds, tests and installs a release."""
    pinned = load_yaml(WORKFLOWS_DIR / "ci.yml")["env"]["UV_PINNED_VERSION"]
    assert load_yaml(_RELEASE)["env"]["UV_PINNED_VERSION"] == pinned
    match = re.search(
        r'^UV_VERSION="(.+)"$', _INSTALLER.read_text(encoding="utf-8"), re.M
    )
    assert match is not None
    assert match[1] == pinned


def test_a_release_is_only_ever_drafted_and_only_after_both_installs() -> None:
    """Publishing is a person's decision, and a failed install blocks the draft."""
    jobs: dict[str, Any] = load_yaml(_RELEASE)["jobs"]
    assert set(jobs["install"]["strategy"]["matrix"]["os"]) == {
        "macos-latest",
        "ubuntu-latest",
    }
    assert jobs["draft"]["needs"] == "install"
    assert "tag" in jobs["draft"]["if"]
    commands = [step.get("run", "") for step in jobs["draft"]["steps"]]
    creates = [run for run in commands if "gh release create" in run]
    assert len(creates) == 1
    assert "--draft" in creates[0]
    writers = [name for name, job in jobs.items() if "permissions" in job]
    assert writers == ["draft"]
