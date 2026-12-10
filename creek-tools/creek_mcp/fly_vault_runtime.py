"""Fly-replay-only bootstrap for one isolated managed vault.

Every vault this entry point serves is Adepthood-managed, so it is local-only
whether or not the managed-vault marker is present (#1863): cloud consent in
the environment refuses startup, and consent is pinned off while it serves.

Beside the replayed ``/v1`` and ``/mcp`` listener it installs the vault's
owed-alert outbox and serves the two-route private listener the control plane
pulls owed alerts from (#2049), bound to the Machine's 6PN address alone.

The public listener exits by itself once the vault is idle (#2204): no request
in flight, no job running, queued or waiting to resume, and nothing received
for :data:`~creek_mcp.httpapi.idle_exit.IDLE_EXIT_SECONDS`. The shutdown is
graceful and the process exits 0, so the Machine's lifetime follows the work
inside it. Requests to the alerts listener are not activity.
"""

from __future__ import annotations

import argparse
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING, Final

import uvicorn

from creek.classify.llm.consent import managed_local_only
from creek.classify.llm.local_boundary import LOOPBACK_ONLY_ENV
from creek.classify.llm.pool_meter import pool_spend_meter
from creek.config import CONFIG_PATH_ENV_VAR
from creek.vault_alerts import VAULT_ALERTS_PORT, installed_vault_alert_outbox
from creek_mcp.container_runtime import (
    ContainerConfigurationError,
    ContainerSettings,
    agent_verifier_for,
    load_consumer_secret,
    prepare_vault,
    require_local_only,
)
from creek_mcp.content_free_logs import content_free_logging
from creek_mcp.httpapi.app import create_app
from creek_mcp.httpapi.idle_exit import serve_until_idle
from creek_mcp.httpapi.vault_alerts import build_vault_alerts_app
from creek_mcp.provisioning.pilot_control import validate_fly_runtime
from creek_mcp.provisioning.production_secrets import read_owner_only_file
from creek_mcp.provisioning.replay_contract import is_replay_state
from creek_mcp.remote_auth import (
    CONSUMER_TOKENS_ENV,
    announce_rotation_window,
    announce_ungated_consumers,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from creek_mcp.httpapi.vault_alerts import VaultAlertsApplication

REPLAY_STATE_FILE_ENV: Final[str] = "CREEK_CONTAINER_FLY_REPLAY_STATE_FILE"
_DEFAULT_REPLAY_STATE = Path("/run/secrets/creek_replay_state")
_VAULT_PATH_ENV_VAR: Final[str] = "CREEK_VAULT_PATH"
_LISTENER_STOP_SECONDS: Final[float] = 5.0


@dataclass(frozen=True, slots=True)
class FlyVaultSettings:
    """Ordinary vault settings plus immutable Fly runtime attestation."""

    container: ContainerSettings
    replay_state_file: Path
    fly_app_name: str
    fly_machine_id: str
    fly_region: str
    fly_private_ip: str

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> FlyVaultSettings:
        """Load path-only settings and require Fly's injected coordinates."""
        source = os.environ if environ is None else environ
        require_local_only(source)
        app_name = source.get("FLY_APP_NAME", "")
        machine_id = source.get("FLY_MACHINE_ID", "")
        region = source.get("FLY_REGION", "")
        private_ip = source.get("FLY_PRIVATE_IP", "")
        expected_app = source.get("CREEK_CONTAINER_EXPECTED_FLY_APP", "")
        expected_region = source.get("CREEK_CONTAINER_EXPECTED_FLY_REGION", "")
        if app_name != expected_app:
            raise ValueError("Fly runtime attestation is invalid")
        validate_fly_runtime(
            app_name,
            machine_id,
            fly_region=region,
            expected_region=expected_region,
            fly_private_ip=private_ip,
        )
        return cls(
            replace(ContainerSettings.from_environ(source), managed=True),
            Path(source.get(REPLAY_STATE_FILE_ENV, str(_DEFAULT_REPLAY_STATE))),
            app_name,
            machine_id,
            region,
            private_ip,
        )


def _load_replay_state(path: Path) -> str:
    """Read one owner-only exact base64url replay state."""
    try:
        state: str = read_owner_only_file(path).decode("ascii")
    except (UnicodeError, ValueError) as exc:
        raise ContainerConfigurationError("Fly replay state is unreadable") from exc
    if not is_replay_state(state):
        raise ContainerConfigurationError("Fly replay state is invalid")
    return state


@contextmanager
def _runtime_environment(config_path: Path, vault_path: Path) -> Iterator[None]:
    """Install the runtime paths without leaking process state after shutdown."""
    names = (
        CONFIG_PATH_ENV_VAR,
        _VAULT_PATH_ENV_VAR,
        CONSUMER_TOKENS_ENV,
        LOOPBACK_ONLY_ENV,
    )
    previous = {name: os.environ.get(name) for name in names}
    try:
        os.environ[CONFIG_PATH_ENV_VAR] = str(config_path)
        os.environ[_VAULT_PATH_ENV_VAR] = str(vault_path)
        os.environ[LOOPBACK_ONLY_ENV] = "1"
        os.environ.pop(CONSUMER_TOKENS_ENV, None)
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@contextmanager
def private_alert_listener(
    app: VaultAlertsApplication, host: str
) -> Iterator[None]:  # pragma: no cover - the one seam that binds the 6PN socket
    """Serve *app* on *host*'s alert port in a thread for the block.

    Tests replace this seam, as they replace :func:`serve`, so no test binds a
    real private address.

    Args:
        app: The owed-alert listener.
        host: The Machine's Fly 6PN address, validated by the settings.

    Yields:
        Nothing; the listener runs until the block ends.
    """
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=VAULT_ALERTS_PORT,
            access_log=False,
            log_config=None,
        )
    )
    thread = Thread(target=server.run, name="creek-vault-alerts", daemon=True)
    thread.start()
    try:
        yield
    finally:
        server.should_exit = True
        thread.join(timeout=_LISTENER_STOP_SECONDS)


def run(settings: FlyVaultSettings) -> None:
    """Serve plaintext only behind Fly Proxy with replay state plus bearer auth.

    Every vault this entry point serves is managed, so its logs are
    content-free throughout, whatever the environment says (#2211).
    """
    with content_free_logging(enabled=True):
        _run(settings)


def _run(settings: FlyVaultSettings) -> None:
    """Run :func:`run`'s startup and serve, inside its logging context."""
    prepared = prepare_vault(settings.container)
    secret = load_consumer_secret(settings.container.consumer_tokens_file)
    replay_state = _load_replay_state(settings.replay_state_file)
    # Follows the mounted secret, so rotating the consumer's token is an edit to
    # the Fly secret, not a Machine restart (#1965).
    verifier = secret.reloading_verifier(settings.container.consumer_tokens_file)
    args = argparse.Namespace(
        host=settings.container.host,
        port=settings.container.port,
        tls_cert=None,
        tls_key=None,
    )
    with (
        _runtime_environment(prepared.config_path, settings.container.vault_path),
        managed_local_only(),
        # Pool spend is metered onto this vault's own volume (#2007).
        pool_spend_meter(settings.container.vault_path),
        installed_vault_alert_outbox(settings.container.vault_path) as outbox,
        private_alert_listener(
            build_vault_alerts_app(
                outbox=outbox,
                verifier=verifier,
                fly_replay_state=replay_state,
            ),
            settings.fly_private_ip,
        ),
    ):
        announce_rotation_window(verifier)
        announce_ungated_consumers(verifier)
        # Returns once the vault is idle; the blocks above then unwind, which
        # stops the alerts listener, and the process exits 0 (#2204).
        serve_until_idle(
            create_app(
                verifier=verifier,
                fly_replay_state=replay_state,
                agent_verifier=agent_verifier_for(settings.container, secret),
            ),
            args,
        )


def main() -> None:
    """Load Fly-only settings and exit cleanly on a startup refusal."""
    try:
        run(FlyVaultSettings.from_environ())
    except (ContainerConfigurationError, ValueError) as exc:
        print(f"creek-fly-vault: startup refused: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":  # pragma: no cover - Machine init contract.
    main()
