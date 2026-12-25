"""The Claude Desktop extension starts the installed Creek for the chosen vault.

The extension is a manifest and a launcher; Creek itself is installed by
``install.sh``. ``.github/workflows/release.yml`` opens the built file on a
clean Mac and starts the real server through it. These tests hold what that run
cannot see: what the extension asks for, and what a person without Creek reads.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Final

_EXTENSION: Final[Path] = Path(__file__).resolve().parents[2] / "claude-desktop"
_LAUNCHER: Final[Path] = _EXTENSION / "server" / "start.sh"


def _manifest() -> dict[str, Any]:
    """Return the extension's manifest."""
    manifest: dict[str, Any] = json.loads(
        (_EXTENSION / "manifest.json").read_text(encoding="utf-8")
    )
    return manifest


def _start(home: Path, vault: str) -> subprocess.CompletedProcess[str]:
    """Run the launcher as an app opened from the Dock would."""
    return subprocess.run(
        ["/bin/sh", str(_LAUNCHER), vault],
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_vault_is_picked_as_a_folder_and_handed_to_the_launcher() -> None:
    """The owner chooses a folder; nothing is typed into a settings file."""
    manifest = _manifest()
    vault = manifest["user_config"]["vault"]
    assert vault["type"] == "directory"
    assert vault["required"] is True
    server = manifest["server"]
    assert server["mcp_config"]["args"] == [
        "${__dirname}/" + server["entry_point"],
        "${user_config.vault}",
    ]
    assert (_EXTENSION / server["entry_point"]).is_file()


def test_the_extension_never_asks_for_intimate_notes() -> None:
    """The flag that lifts the cap is the owner's to add, not the extension's."""
    for path in (_EXTENSION / "manifest.json", _LAUNCHER):
        assert "allow-intimate" not in path.read_text(encoding="utf-8")


def test_calls_are_logged_under_the_app_s_own_name() -> None:
    """The vault's log can tell Claude Desktop from other assistants."""
    env = _manifest()["server"]["mcp_config"]["env"]
    assert env == {"CREEK_MCP_CONSUMER": "claude-desktop"}


def test_the_launcher_finds_creek_where_the_installer_puts_it(tmp_path: Path) -> None:
    """The Dock's PATH leaves out ``~/.local/bin``; a space in the path survives."""
    creek = tmp_path / ".local" / "bin" / "creek-tools-mcp"
    creek.parent.mkdir(parents=True)
    creek.write_text('#!/bin/sh\nprintf "%s|" "$@"\n', encoding="utf-8")
    creek.chmod(0o755)
    run = _start(tmp_path, "/Users/me/My Vault")
    assert run.returncode == 0, run.stderr
    assert run.stdout == "--vault|/Users/me/My Vault|"


def test_without_creek_the_log_says_what_to_install(tmp_path: Path) -> None:
    """A person who skipped the install reads why nothing works."""
    run = _start(tmp_path, "/anywhere")
    assert run.returncode == 1
    assert "Creek is not installed on this computer" in run.stderr
    assert not run.stdout
