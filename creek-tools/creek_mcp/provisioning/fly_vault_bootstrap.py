"""Minimal root bootstrap for one Fly-replay vault Machine."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

from creek_mcp.container_runtime import ContainerConfigurationError, is_mounted_volume
from creek_mcp.provisioning.pool_bundle import (
    POOL_VENDOR_KEY_GUEST_PATH,
    pool_secret_files,
)
from creek_mcp.provisioning.pool_sidecar import key_file_owner, start_pool_sidecar

if TYPE_CHECKING:
    from collections.abc import Callable

_SERVICE_UID: Final[int] = 10001
_SERVICE_GID: Final[int] = 10001
_VAULT_ROOT: Final[Path] = Path("/vault")
_MOUNTINFO: Final[Path] = Path("/proc/self/mountinfo")
_MAX_SECRET_BYTES: Final[int] = 1024 * 1024
_SECRET_FILES: Final[tuple[Path, ...]] = (
    Path("/run/secrets/creek_consumer_tokens"),
    Path("/run/secrets/creek_replay_state"),
)
"""Every injected file this runtime expects, listed rather than enumerated.

The pool's manifest and credential files join the list when the Machine's own
environment declares a pool bundle (ADR-0016 Decision 6, T12), so they are
normalized exactly like the entries above.  ``/run/secrets`` is never scanned:
an unlisted file is not normalized and a listed one that is absent is a
startup refusal."""


def _expected_secret_files() -> tuple[Path, ...]:
    """Return the listed secret files, including this activation's pool files.

    Returns:
        The paths to validate and normalize.

    Raises:
        ContainerConfigurationError: When a pool is configured under a
            credential kind this runtime does not recognize.
    """
    try:
        return (*_SECRET_FILES, *pool_secret_files(os.environ))
    except ValueError as exc:
        raise ContainerConfigurationError(
            "Fly vault pool secret declaration is invalid"
        ) from exc


def prepare_runtime_paths(
    *,
    vault_root: Path = _VAULT_ROOT,
    mountinfo: Path = _MOUNTINFO,
    secret_files: tuple[Path, ...] | None = None,
    uid: int = _SERVICE_UID,
    gid: int = _SERVICE_GID,
    vendor_key_file: Path = Path(POOL_VENDOR_KEY_GUEST_PATH),
) -> None:
    """Validate and narrowly normalize the encrypted mount and injected files.

    In sidecar mode (#1896) *vendor_key_file* is normalized to the sidecar's
    user rather than to the service user, so the vault process can never read
    the key.
    """
    if os.geteuid() != 0:
        raise ContainerConfigurationError("Fly vault bootstrap requires root")
    expected = _expected_secret_files() if secret_files is None else secret_files
    try:
        metadata = vault_root.lstat()
    except OSError as exc:
        raise ContainerConfigurationError("Fly vault volume is unavailable") from exc
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or vault_root.is_symlink()
        or not is_mounted_volume(vault_root, mountinfo)
    ):
        raise ContainerConfigurationError("Fly vault path must be an exact volume")
    os.chown(vault_root, uid, gid, follow_symlinks=False)
    os.chmod(vault_root, 0o700, follow_symlinks=False)
    sidecar_key = key_file_owner(os.environ)
    for path in expected:
        if sidecar_key is not None and path == vendor_key_file:
            # Sidecar mode (#1896): the proxy reads its key from this file, so
            # it belongs to the proxy's user, and the vault's can't read it.
            _normalize_secret(path, uid=sidecar_key[0], gid=sidecar_key[1])
            continue
        _normalize_secret(path, uid=uid, gid=gid)
    _remove_empty_recovery_directory(vault_root)


def _remove_empty_recovery_directory(vault_root: Path) -> None:
    """Admit a fresh ext4 mount without removing recovered or existing data."""
    recovery = vault_root / "lost+found"
    if (
        list(vault_root.iterdir()) != [recovery]
        or recovery.is_symlink()
        or not recovery.is_dir()
    ):
        return
    try:
        recovery.rmdir()
    except OSError as exc:
        raise ContainerConfigurationError(
            "Fly vault recovery directory must be empty before initialization"
        ) from exc


def _normalize_secret(path: Path, *, uid: int, gid: int) -> None:
    """Validate one exact regular Fly file and normalize it by descriptor."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ContainerConfigurationError("Fly vault secret is unavailable") from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_size <= 0
            or metadata.st_size > _MAX_SECRET_BYTES
        ):
            raise ContainerConfigurationError("Fly vault secret is invalid")
        os.fchown(descriptor, uid, gid)
        os.fchmod(descriptor, 0o400)
    finally:
        os.close(descriptor)


def drop_privileges_and_run(
    *,
    run: Callable[[], None] | None = None,
) -> None:
    """Permanently become Creek's service identity before importing runtime."""
    os.umask(0o077)
    os.setgroups([])
    os.setgid(_SERVICE_GID)
    os.setuid(_SERVICE_UID)
    if os.geteuid() != _SERVICE_UID or os.getegid() != _SERVICE_GID:
        raise ContainerConfigurationError("Fly vault privilege drop did not converge")
    (run or _run_vault)()


def _run_vault() -> None:
    """Import the long-running vault only after the privilege drop."""
    from creek_mcp import fly_vault_runtime

    fly_vault_runtime.main()


def main() -> None:
    """Prepare exact Fly paths and enter the replay runtime unprivileged."""
    try:
        prepare_runtime_paths()
        # Before the drop: only root can start the proxy as its own user. One that
        # cannot start is recorded and leaves the pool failing closed (#1896).
        start_pool_sidecar(os.environ)
        drop_privileges_and_run()
    except ContainerConfigurationError as exc:
        print(f"creek-fly-vault: startup refused: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
