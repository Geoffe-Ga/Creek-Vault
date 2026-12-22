"""Encrypted, restart-safe Fly runtime-secret issuance for issue #1805."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import hmac
import json
import logging
import os
import re
import stat
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from creek_mcp.mcp_path import is_allocation_mcp_path
from creek_mcp.provisioning.driver import ProviderError
from creek_mcp.provisioning.fly import FlyRuntimeSecrets
from creek_mcp.provisioning.models import FailureReason, McpOAuthSettings
from creek_mcp.provisioning.pool_bundle import (
    PendingPoolRevocation,
    PoolBundleIssuer,
    PoolCredential,
    PoolCredentialKind,
    PoolRuntimeBundle,
)
from creek_mcp.provisioning.replay_contract import REPLAY_STATE_BYTES, is_replay_state
from creek_mcp.provisioning.routing import RoutingPrincipal
from creek_mcp.provisioning.secret_guard import SERIALIZATION_GUARD, SerializationGuard

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from cryptography.hazmat.primitives.asymmetric.types import (
        CertificateIssuerPrivateKeyTypes,
    )

_MAX_SECRET_FILE_BYTES: Final[int] = 64 * 1024
_MASTER_KEY_BYTES: Final[int] = 32
_NONCE_BYTES: Final[int] = 12
_SAFE_IDENTITY_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9._:@/+\-]{1,255}")
_SAFE_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
_ALLOCATION_DIGEST_LENGTH: Final[int] = 24
_CERTIFICATE_VALIDITY: Final[timedelta] = timedelta(days=30)
_BUNDLE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{24}")
_LOOKUP_KEY_LABEL: Final[bytes] = b"creek routing lookup key v1"
"""Domain label deriving the in-memory lookup key from the master key (#2207)."""
_LOGGER = logging.getLogger(__name__)
_SKIPS_WARNED: set[tuple[str, str]] = set()
"""Each (digest or stray name, reason) this process has already warned (#2283)."""
_SKIPS_LOCK = Lock()


def read_owner_only_file(path: Path, *, maximum: int = _MAX_SECRET_FILE_BYTES) -> bytes:
    """Read one bounded owner-only regular file without following symlinks."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ValueError("secret file is unreadable") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise ValueError("secret file must be owner-only and regular")
        value = os.read(descriptor, maximum + 1)
    finally:
        os.close(descriptor)
    if not value or len(value) > maximum:
        raise ValueError("secret file is empty or too large")
    return value


@dataclass(frozen=True, slots=True)
class _SupersededPool:
    """One rolled-away pool bundle the vendor has not yet confirmed dead (#1918).

    It lives only inside the encrypted document, because the vendor's delete
    needs the credential's full value; :class:`PendingPoolRevocation` is the
    content-free form that leaves it.
    """

    bundle: PoolRuntimeBundle = field(repr=False)
    superseded_at: datetime

    def encode(self) -> dict[str, object]:
        """Return the JSON-ready form stored inside the encrypted document."""
        return {
            "pool": _encode_pool(self.bundle),
            "superseded_at": self.superseded_at.isoformat(),
        }

    @classmethod
    def decode(cls, value: object) -> _SupersededPool:
        """Decode one stored obligation, refusing anything malformed.

        Raises:
            ValueError: When *value* is not a stored obligation.
        """
        if not isinstance(value, dict):
            raise ValueError("stored pending revocation is invalid")
        bundle = _decode_pool(value["pool"])
        superseded_at = datetime.fromisoformat(str(value["superseded_at"]))
        if bundle is None or superseded_at.tzinfo is None:
            raise ValueError("stored pending revocation is invalid")
        return cls(bundle, superseded_at)


@dataclass(frozen=True, slots=True)
class _BundleDocument:
    """Serializable plaintext that exists only while issuing one bundle."""

    activation_id: str = field(repr=False)
    requester_identity: str = field(repr=False)
    consumer_identity: str = field(repr=False)
    consumer_credential: str = field(repr=False)
    replay_state: str = field(repr=False)
    consumer_registry: bytes = field(repr=False)
    tls_certificate: bytes = field(repr=False)
    tls_private_key: bytes = field(repr=False)
    pool: PoolRuntimeBundle | None = field(default=None, repr=False)
    mcp_oauth: McpOAuthSettings | None = field(default=None, repr=False)
    pending_revocations: tuple[_SupersededPool, ...] = field(default=(), repr=False)
    serialization_guard: SerializationGuard = field(
        default=SERIALIZATION_GUARD, init=False, repr=False, compare=False
    )

    def encode(self) -> bytes:
        """Encode the in-memory bundle for authenticated encryption."""
        document = {
            "activation_id": self.activation_id,
            "requester_identity": self.requester_identity,
            "consumer_identity": self.consumer_identity,
            "consumer_credential": self.consumer_credential,
            "replay_state": self.replay_state,
            "consumer_registry": _b64(self.consumer_registry),
            "tls_certificate": _b64(self.tls_certificate),
            "tls_private_key": _b64(self.tls_private_key),
            "pool": None if self.pool is None else _encode_pool(self.pool),
            "mcp_oauth": None if self.mcp_oauth is None else self.mcp_oauth.encode(),
            "pending_revocations": [
                pending.encode() for pending in self.pending_revocations
            ],
        }
        return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()

    @classmethod
    def decode(cls, value: bytes) -> _BundleDocument:
        """Decode a previously authenticated bundle document."""
        try:
            document = json.loads(value)
            if not isinstance(document, dict):
                raise ValueError
            activation = document["activation_id"]
            requester = document["requester_identity"]
            consumer = document["consumer_identity"]
            credential = document["consumer_credential"]
            replay_state = document.get("replay_state")
            if (
                replay_state is None
                and isinstance(activation, str)
                and isinstance(credential, str)
            ):
                replay_state = _legacy_replay_state(activation, credential)
            if (
                not isinstance(activation, str)
                or not activation.strip()
                or not isinstance(requester, str)
                or _SAFE_IDENTITY_RE.fullmatch(requester) is None
                or not isinstance(consumer, str)
                or _SAFE_IDENTITY_RE.fullmatch(consumer) is None
                or not isinstance(credential, str)
                or not credential
                or not is_replay_state(replay_state)
            ):
                raise ValueError
            return cls(
                activation,
                requester,
                consumer,
                credential,
                replay_state,
                _unb64(document["consumer_registry"]),
                _unb64(document["tls_certificate"]),
                _unb64(document["tls_private_key"]),
                _decode_pool(document.get("pool")),
                McpOAuthSettings.decode(document.get("mcp_oauth")),
                _decode_pending(document.get("pending_revocations")),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise ValueError("runtime secret state is invalid") from None

    def runtime(self) -> FlyRuntimeSecrets:
        """Return the provider-facing repr-safe secret bundle."""
        return FlyRuntimeSecrets(
            self.consumer_credential,
            self.replay_state,
            self.consumer_registry,
            self.tls_certificate,
            self.tls_private_key,
            self.pool,
            self.mcp_oauth,
        )


class EncryptedFileFlySecretManager:
    """Issue one CA-signed encrypted runtime bundle per activation.

    The state directory contains AES-GCM ciphertext and content-free revoked
    tombstones only. A successful atomic write precedes any bundle leaving this
    boundary, so a process restart always returns the exact prior plaintext.
    """

    def __init__(
        self,
        state_directory: Path,
        *,
        master_key_file: Path,
        ca_certificate_file: Path,
        ca_private_key_file: Path,
        app_prefix: str,
        clock: Callable[[], datetime] | None = None,
        pool_bundles: PoolBundleIssuer | None = None,
        mcp_oauth: McpOAuthSettings | None = None,
        per_allocation_mcp_resource: bool = False,
    ) -> None:
        """Load mounted key material and validate the owner-only state root.

        *pool_bundles* mints and revokes the per-activation pool bundle of
        ADR-0016 Decision 1 items 1 to 3.  Absent, activations are issued with
        no pool, which is the pool-free path and the standing O3 fallback.

        *mcp_oauth* is written into every activation issued from now on
        (#1974) and, through :meth:`roll_mcp_oauth`, into an existing one on
        request.  An activation already issued keeps what its record holds, so
        configuring it re-verifies no existing Machine.

        *per_allocation_mcp_resource* (#2002, R3-1) scopes each new
        activation's resource to its own ``<edge>/a/<slug>/mcp``, the slug
        minted once here and persisted in the record, so a create retry reads
        back the same one.  Off — the default — every new activation names the
        shared edge resource *mcp_oauth* holds, as before: the edge does not
        route per-allocation paths until #2003.  It changes no existing record
        and no roll; :meth:`roll_mcp_oauth` still writes the shared settings.
        """
        self._pool_bundles = pool_bundles
        self._mcp_oauth = mcp_oauth
        self._per_allocation_mcp_resource = per_allocation_mcp_resource
        self._state_directory = state_directory.resolve()
        self._clock = clock or _utc_now
        _require_owner_only_directory(self._state_directory)
        master_key = read_owner_only_file(master_key_file)
        if len(master_key) != _MASTER_KEY_BYTES:
            raise ValueError("master key file must contain exactly 32 bytes")
        self._cipher = AESGCM(master_key)
        try:
            self._ca_certificate = x509.load_pem_x509_certificate(
                read_owner_only_file(ca_certificate_file)
            )
            loaded_private_key = serialization.load_pem_private_key(
                read_owner_only_file(ca_private_key_file), password=None
            )
        except ValueError as exc:
            raise ValueError("TLS CA files are invalid") from exc
        if not isinstance(
            loaded_private_key,
            (
                dsa.DSAPrivateKey,
                ec.EllipticCurvePrivateKey,
                ed25519.Ed25519PrivateKey,
                ed448.Ed448PrivateKey,
                rsa.RSAPrivateKey,
            ),
        ):
            raise ValueError("TLS CA private key type cannot sign certificates")
        self._ca_private_key: CertificateIssuerPrivateKeyTypes = loaded_private_key
        if not _private_key_matches_certificate(
            self._ca_private_key, self._ca_certificate
        ):
            raise ValueError("TLS CA certificate and private key do not match")
        try:
            constraints = self._ca_certificate.extensions.get_extension_for_class(
                x509.BasicConstraints
            ).value
        except x509.ExtensionNotFound as exc:
            raise ValueError(
                "TLS CA certificate is not a certificate authority"
            ) from exc
        now = self._clock().astimezone(UTC)
        if (
            not constraints.ca
            or now < self._ca_certificate.not_valid_before_utc
            or now >= self._ca_certificate.not_valid_after_utc
        ):
            raise ValueError("TLS CA certificate is not a valid certificate authority")
        if (
            _SAFE_PREFIX_RE.fullmatch(app_prefix) is None
            or len(app_prefix) + _ALLOCATION_DIGEST_LENGTH + 1 > 63
        ):
            raise ValueError("app prefix is invalid")
        self._app_prefix = app_prefix

    def issue(
        self,
        activation_id: str,
        consumer_identity: str,
        *,
        requester_identity: str,
    ) -> FlyRuntimeSecrets:
        """Return the same encrypted-at-rest bundle until it is revoked."""
        identity = _validate_consumer_identity(consumer_identity)
        requester = _validate_identity(
            requester_identity,
            field="requester identity",
        )
        normalized_activation = activation_id.strip()
        digest = _activation_digest(normalized_activation)
        bundle_path, revoked_path = self._paths(digest)
        self._refuse_revoked(bundle_path, revoked_path)
        if bundle_path.exists():
            return self._load_active(
                bundle_path,
                revoked_path,
                digest,
                normalized_activation,
                requester,
                identity,
            )
        document = self._new_bundle(
            normalized_activation,
            digest,
            requester,
            identity,
        )
        encrypted = self._encrypt(document.encode(), _aad(digest))
        try:
            _exclusive_write(bundle_path, encrypted)
        except FileExistsError:
            return self._load_active(
                bundle_path,
                revoked_path,
                digest,
                normalized_activation,
                requester,
                identity,
            )
        self._refuse_revoked(bundle_path, revoked_path)
        return document.runtime()

    def revoke(self, activation_id: str) -> None:
        """Revoke at the pool, then tombstone and remove the encrypted bundle.

        ``FlyProviderDriver.delete`` calls this before it destroys the Machine
        and before the content-free deletion receipt is issued, so the pool
        revocation is confirmed first: an unconfirmed one raises and no receipt
        follows (ADR-0016 Decision 1 item 3, T11).  The local tombstone is
        written only afterwards, so a retry re-attempts the vendor call rather
        than losing the credential's value and leaving a spendable key behind.
        Every credential a roll left owed (#1918) is revoked first, under the
        same rule: none unconfirmed, no tombstone.
        """
        digest = _activation_digest(activation_id)
        bundle_path, revoked_path = self._paths(digest)
        self._revoke_pool_credential(bundle_path, digest)
        with suppress(FileExistsError):
            _exclusive_write(revoked_path, b"revoked\n")
        with suppress(FileNotFoundError):
            bundle_path.unlink()

    def _revoke_pool_credential(self, bundle_path: Path, digest: str) -> None:
        """Revoke this activation's owed and current pool credentials.

        Args:
            bundle_path: The activation's encrypted bundle.
            digest: Its activation digest, the document's AAD.
        """
        if self._pool_bundles is None or not bundle_path.exists():
            return
        document = self._drain_pending(self._pool_bundles, bundle_path, digest)
        if document.pool is not None:
            self._pool_bundles.revoke(document.pool)

    def _drain_pending(
        self,
        issuer: PoolBundleIssuer,
        bundle_path: Path,
        digest: str,
    ) -> _BundleDocument:
        """Revoke every owed credential, clearing each once it is confirmed.

        Each confirmation is made durable before the next vendor call, so an
        outage part-way leaves exactly the unconfirmed ones owed.  A failure
        propagates: a silently skipped revocation is the bug this prevents.

        Args:
            issuer: The pool issuer holding revocation authority.
            bundle_path: The activation's encrypted bundle.
            digest: Its activation digest, the document's AAD.

        Returns:
            The document as stored, owing nothing.
        """
        document = _load_document(self._cipher, bundle_path, digest)
        while document.pending_revocations:
            owed, *rest = document.pending_revocations
            issuer.revoke(owed.bundle)
            document = dataclasses.replace(document, pending_revocations=tuple(rest))
            self._store(bundle_path, digest, document)
        return document

    def _store(self, bundle_path: Path, digest: str, document: _BundleDocument) -> None:
        """Atomically and durably replace one activation's encrypted record."""
        _replace_durably(bundle_path, self._encrypt(document.encode(), _aad(digest)))

    def retry_pending_revocations(self, activation_id: str) -> None:
        """Retry every revocation a roll left owed for one activation (#1918).

        The recovery path after a vendor outage or a crash inside
        :meth:`roll_pool_bundle`; :meth:`revoke` and the next roll retry the
        same obligations on their own.

        Args:
            activation_id: The activation whose owed revocations to retry.

        A tombstone does not stop it: a record that survived beside one still
        owes what it owes, so it is drained, never discarded.

        Raises:
            ValueError: When no pool issuer is configured, or the activation
                has no stored record.
        """
        if self._pool_bundles is None:
            raise ValueError("no pool bundle issuer is configured")
        digest = _activation_digest(activation_id)
        bundle_path, _ = self._paths(digest)
        self._drain_pending(self._pool_bundles, bundle_path, digest)

    def pending_pool_revocations(self) -> tuple[PendingPoolRevocation, ...]:
        """List every owed pool revocation, content-free (#1918).

        Returns:
            One record per owed credential, ordered by activation then age.

        Raises:
            ValueError: When any record is unreadable — one it cannot read
                cannot be proven to owe nothing.
        """
        return _pending_pool_revocations(self._state_directory, self._cipher)

    def roll_pool_bundle(self, activation_id: str) -> PoolRuntimeBundle:
        """Write this activation's next pool bundle version, and return it.

        This is the "write the new bundle version" half of the per-activation
        roll of ADR-0016 Decision 1 item 1.  It is deliberately the only half
        here: updating the Machine config — which restarts a running Machine
        after a drain and leaves a stopped one untouched — and retiring the old
        identity once inventory shows no activation on it belong to T26, which
        the attesting-provider issue owns.  Until the Machine is updated,
        ``_verify_machine`` compares it against the *new* stored version, which
        is what makes the roll observable; every other activation keeps its own
        version and is unaffected.  That window is a refusal, never a fallback
        to another model or destination (Decision 1 item 10).

        A roll is Decision 3.4's re-issue, create-then-delete, so the previous
        credential is always revoked (#1917): :meth:`PoolBundleIssuer.issue`
        always mints, and an issuer that hands the old credential back is
        refused before anything is written, since revoking it would revoke the
        live key and keeping it would make this a roll in name only.

        The revocation is crash-safe (#1918).  The replaced credential is
        recorded as a pending revocation in the **same atomic write** that
        stores the new bundle, and cleared only once the vendor confirms it
        dead; a vendor outage or a crash after that write leaves it owed and
        reachable, never stranded, and :meth:`revoke`,
        :meth:`retry_pending_revocations` or the next roll retries it.  A roll
        retries any earlier obligation *before* minting, so at most one
        superseded credential is ever live, and an unconfirmed revocation still
        raises: it is never made non-fatal.

        Args:
            activation_id: The activation to roll.

        Returns:
            The newly stored bundle.

        Raises:
            ValueError: When no pool issuer is configured, the activation has
                no stored bundle or has been revoked, or the issuer returned
                the credential it was asked to replace.
        """
        issuer = self._pool_bundles
        if issuer is None:
            raise ValueError("no pool bundle issuer is configured")
        digest = _activation_digest(activation_id)
        bundle_path, revoked_path = self._paths(digest)
        self._refuse_revoked(bundle_path, revoked_path)
        document = self._drain_pending(issuer, bundle_path, digest)
        previous = document.pool
        if previous is None:
            raise ValueError("activation carries no pool bundle to roll")
        issued = issuer.issue(f"fly-{digest}")
        if issued.credential == previous.credential:
            raise ValueError("pool issuer returned the credential it replaces")
        rolled = dataclasses.replace(
            issued,
            bundle_version=max(issued.bundle_version, previous.bundle_version + 1),
        )
        owed = _SupersededPool(previous, self._clock().astimezone(UTC))
        self._store(
            bundle_path,
            digest,
            dataclasses.replace(document, pool=rolled, pending_revocations=(owed,)),
        )
        self._refuse_revoked(bundle_path, revoked_path)
        self._drain_pending(issuer, bundle_path, digest)
        return rolled

    def roll_mcp_oauth(self, activation_id: str) -> McpOAuthSettings:
        """Write the rolled MCP OAuth settings into one existing record.

        The record half of the roll; :meth:`FlyProviderDriver.roll_mcp_oauth`
        calls it only once the Machine is proven exactly its pre-roll shape and
        stopped, then updates the Machine to match.  Without the
        per-allocation flag a legacy record takes the configured shared
        settings (#1974).  With it (#2004) a legacy or shared record takes its
        own ``<edge>/a/<slug>/mcp``, the slug minted here once: a record
        already scoped under the configured edge is left as it is, so an
        interrupted roll is retried with the slug it minted.  The replacement
        is atomic, so a concurrent router reads the old record or the new one,
        never a torn one.

        Args:
            activation_id: The activation to roll.

        Returns:
            The settings the record now holds.

        Raises:
            ValueError: When no settings are configured, the activation has no
                stored record or has been revoked, or its record already holds
                other settings — a change of issuer or edge is not this
                transition.
        """
        configured = self._mcp_oauth
        if configured is None:
            raise ValueError("no MCP OAuth settings are configured")
        digest = _activation_digest(activation_id)
        bundle_path, revoked_path = self._paths(digest)
        self._refuse_revoked(bundle_path, revoked_path)
        document = _load_document(self._cipher, bundle_path, digest)
        target = configured.roll_target(
            document.mcp_oauth, per_allocation=self._per_allocation_mcp_resource
        )
        if target == document.mcp_oauth:
            return target
        updated = dataclasses.replace(document, mcp_oauth=target)
        _replace_durably(bundle_path, self._encrypt(updated.encode(), _aad(digest)))
        self._refuse_revoked(bundle_path, revoked_path)
        return target

    def mcp_oauth_is_current(self, settings: McpOAuthSettings) -> bool:
        """Return whether a record holding *settings* needs no roll (#2004).

        Args:
            settings: The settings one record holds.

        Returns:
            ``True`` with nothing configured to roll toward, else whether the
            record is where :meth:`roll_mcp_oauth` would leave it.

        Raises:
            ValueError: When *settings* are no shape the roll recognizes.
        """
        if self._mcp_oauth is None:
            return True
        return self._mcp_oauth.is_rolled(
            settings, per_allocation=self._per_allocation_mcp_resource
        )

    def shared_audience_activations(self) -> tuple[str, ...]:
        """List every live activation not yet on its own resource (#2004).

        The fleet check an operator runs before refusing the shared audience
        at the edge, and that a batch converge (#1869) can reuse.

        Returns:
            The activation ids, sorted; empty once every record is rolled.

        Raises:
            ValueError: When no settings are configured, or any record is
                unreadable — a record it cannot read cannot be proven rolled.
        """
        if self._mcp_oauth is None:
            raise ValueError("no MCP OAuth settings are configured")
        return _shared_audience_activations(
            self._state_directory, self._cipher, self._mcp_oauth
        )

    def _paths(self, digest: str) -> tuple[Path, Path]:
        return (
            self._state_directory / f"{digest}.bundle",
            self._state_directory / f"{digest}.revoked",
        )

    @staticmethod
    def _refuse_revoked(bundle_path: Path, revoked_path: Path) -> None:
        """Make a durable tombstone win every issuance persistence race."""
        if not revoked_path.exists():
            return
        with suppress(FileNotFoundError):
            bundle_path.unlink()
        raise ValueError("runtime secrets for activation are revoked")

    def _load_active(
        self,
        bundle_path: Path,
        revoked_path: Path,
        digest: str,
        activation_id: str,
        requester_identity: str,
        consumer_identity: str,
    ) -> FlyRuntimeSecrets:
        """Load a bundle only while no revocation tombstone exists."""
        self._refuse_revoked(bundle_path, revoked_path)
        document = _load_document(self._cipher, bundle_path, digest)
        self._refuse_revoked(bundle_path, revoked_path)
        if (
            document.activation_id != activation_id
            or document.requester_identity != requester_identity
            or document.consumer_identity != consumer_identity
        ):
            raise ValueError("runtime secret state is invalid")
        return document.runtime()

    def _new_bundle(
        self,
        activation_id: str,
        digest: str,
        requester_identity: str,
        consumer_identity: str,
    ) -> _BundleDocument:
        credential = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
        replay_state = (
            base64.urlsafe_b64encode(os.urandom(REPLAY_STATE_BYTES))
            .rstrip(b"=")
            .decode()
        )
        private_key = ec.generate_private_key(ec.SECP256R1())
        certificate = self._certificate(activation_id, digest, private_key)
        private_pem = private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        pool = (
            None
            if self._pool_bundles is None
            else self._pool_bundles.issue(f"fly-{digest}")
        )
        return _BundleDocument(
            activation_id,
            requester_identity,
            consumer_identity,
            credential,
            replay_state,
            f"{consumer_identity}={credential}\n".encode(),
            certificate.public_bytes(serialization.Encoding.PEM),
            private_pem,
            pool,
            self._new_mcp_oauth(),
        )

    def _new_mcp_oauth(self) -> McpOAuthSettings | None:
        """Return the settings one newly issued record is written with.

        Returns:
            ``None`` without configured settings; else the shared settings, or
            — with the per-allocation flag — a fresh per-allocation scoping.
        """
        if self._mcp_oauth is None or not self._per_allocation_mcp_resource:
            return self._mcp_oauth
        return self._mcp_oauth.for_new_allocation()

    def _certificate(
        self,
        activation_id: str,
        digest: str,
        private_key: ec.EllipticCurvePrivateKey,
    ) -> x509.Certificate:
        now = self._clock().astimezone(UTC)
        hostname = f"*.vm.{self._app_prefix}-{digest}.internal"
        serial = (
            int.from_bytes(hashlib.sha256(activation_id.encode()).digest()[:19], "big")
            or 1
        )
        builder = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
            )
            .issuer_name(self._ca_certificate.subject)
            .public_key(private_key.public_key())
            .serial_number(serial)
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(
                min(
                    now + _CERTIFICATE_VALIDITY,
                    self._ca_certificate.not_valid_after_utc,
                )
            )
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False
            )
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
        )
        if isinstance(
            self._ca_private_key, (ed25519.Ed25519PrivateKey, ed448.Ed448PrivateKey)
        ):
            return builder.sign(self._ca_private_key, None)
        return builder.sign(self._ca_private_key, hashes.SHA256())

    def _encrypt(self, plaintext: bytes, aad: bytes) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        return nonce + self._cipher.encrypt(nonce, plaintext, aad)


class ReadOnlyFlySecretManager:
    """Read existing owner-bound bundles for routing; never issue or revoke."""

    def __init__(self, state_directory: Path, *, master_key_file: Path) -> None:
        """Bind existing encrypted state without loading CA signing authority."""
        self._state_directory = state_directory.resolve()
        _require_owner_only_directory(self._state_directory)
        self._cipher = _routing_cipher(master_key_file)

    def issue(
        self,
        activation_id: str,
        consumer_identity: str,
        *,
        requester_identity: str = "",
    ) -> FlyRuntimeSecrets:
        """Satisfy the driver protocol only with an already-issued active bundle."""
        try:
            digest = _activation_digest(activation_id)
            path = self._state_directory / f"{digest}.bundle"
            revoked = path.with_suffix(".revoked")
            if revoked.exists():
                raise ValueError("runtime secrets are revoked")
            document = _load_document(self._cipher, path, digest)
            if (
                revoked.exists()
                or document.activation_id != activation_id
                or document.requester_identity != requester_identity
                or document.consumer_identity != consumer_identity
            ):
                raise ValueError("runtime secret state is invalid")
        except ValueError:
            raise ProviderError(
                FailureReason.PROVIDER_REJECTED, retryable=False
            ) from None
        return document.runtime()

    def revoke(self, activation_id: str) -> None:
        """Refuse credential revocation outside the provisioning worker."""
        del activation_id
        raise ProviderError(FailureReason.PROVIDER_REJECTED, retryable=False)

    def pending_pool_revocations(self) -> tuple[PendingPoolRevocation, ...]:
        """List owed pool revocations it can see but never discharge (#1918).

        Returns:
            One content-free record per owed credential.
        """
        return _pending_pool_revocations(self._state_directory, self._cipher)

    def runtime_secret_is_unreadable(self, activation_id: str) -> bool:
        """Return whether *activation_id*'s stored record cannot be read (#1919).

        A corrupt or undecryptable record makes
        :meth:`EncryptedFileFlySecretManager.revoke` raise on every attempt,
        because the pool credential inside it cannot be named to the vendor.
        That fails closed on purpose; this only lets the fleet report say so.

        Args:
            activation_id: The activation whose record to try.

        Returns:
            ``True`` only for a record that exists and cannot be read; a
            missing one, or one deleted while it was being read, is ``False``.
        """
        digest = _activation_digest(activation_id)
        path = self._state_directory / f"{digest}.bundle"
        if not path.exists():
            return False
        try:
            _load_document(self._cipher, path, digest)
        except ValueError:
            return path.exists()
        return False


def _encode_pool(bundle: PoolRuntimeBundle) -> dict[str, object]:
    """Serialize one activation's stored pool bundle for encryption at rest.

    The credential travels in full, because the vendor's update and delete
    calls require the value (ADR-0016 Decision 3.4), and it never leaves this
    encrypted document except as a Machine file.

    Args:
        bundle: The activation's stored bundle.

    Returns:
        The JSON-ready document.
    """
    return {
        "bundle_version": bundle.bundle_version,
        "pool_url": bundle.pool_url,
        "manifest_json": bundle.manifest_json,
        "credential_kind": bundle.credential.kind.value,
        "credential_files": [
            [path, _b64(value)] for path, value in bundle.credential.files
        ],
    }


def _decode_pool(value: object) -> PoolRuntimeBundle | None:
    """Decode a previously authenticated pool bundle, or ``None`` when absent.

    Args:
        value: The ``pool`` member of a decoded bundle document.

    Returns:
        The bundle, or ``None`` for a pool-free activation.

    Raises:
        ValueError: When the stored bundle is not a usable pool bundle.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("stored pool bundle is invalid")
    files = value["credential_files"]
    if not isinstance(files, list):
        raise ValueError("stored pool bundle is invalid")
    return PoolRuntimeBundle(
        bundle_version=int(value["bundle_version"]),
        pool_url=str(value["pool_url"]),
        manifest_json=str(value["manifest_json"]),
        credential=PoolCredential(
            PoolCredentialKind(str(value["credential_kind"])),
            tuple((str(entry[0]), _unb64(entry[1])) for entry in files),
        ),
    )


def _decode_pending(value: object) -> tuple[_SupersededPool, ...]:
    """Decode a record's owed revocations; a pre-#1918 record owes none.

    Args:
        value: The ``pending_revocations`` member of a decoded document.

    Returns:
        The obligations, in the order they were recorded.

    Raises:
        ValueError: When the member is present but not a list of obligations.
    """
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("stored pending revocations are invalid")
    return tuple(_SupersededPool.decode(entry) for entry in value)


def _pending_pool_revocations(
    state_directory: Path, cipher: AESGCM
) -> tuple[PendingPoolRevocation, ...]:
    """Return every owed revocation in *state_directory*, content-free.

    A tombstoned record is still read while its file survives: a revocation it
    owes is owed whatever happened to the allocation.  A record that vanishes
    mid-listing (a concurrent deletion) is skipped; anything else unreadable
    fails closed.

    Args:
        state_directory: The encrypted record directory.
        cipher: Its decryption key.

    Returns:
        The records, ordered by activation id and then supersession time.

    Raises:
        ValueError: On a stray file name or an unreadable record.
    """
    owed: list[PendingPoolRevocation] = []
    for bundle_path in sorted(state_directory.glob("*.bundle")):
        digest = bundle_path.stem
        if _BUNDLE_NAME_RE.fullmatch(digest) is None:
            raise ValueError("runtime secret state is invalid")
        try:
            document = _load_document(cipher, bundle_path, digest)
        except ValueError:
            if bundle_path.exists():
                raise
            continue
        owed.extend(
            PendingPoolRevocation(document.activation_id, pending.superseded_at)
            for pending in document.pending_revocations
        )
    return tuple(
        sorted(owed, key=lambda record: (record.activation_id, record.superseded_at))
    )


def _routing_master_key(master_key_file: Path) -> bytes:
    """Read the bounded master key shared by read-only routing adapters."""
    master_key = read_owner_only_file(master_key_file)
    if len(master_key) != _MASTER_KEY_BYTES:
        raise ValueError("master key file must contain exactly 32 bytes")
    return master_key


def _routing_cipher(master_key_file: Path) -> AESGCM:
    """Load the bounded decryption key shared by read-only routing adapters."""
    return AESGCM(_routing_master_key(master_key_file))


_Stamp = tuple[int, int, int, int]
"""A bundle file's identity: inode, size, and modification and change times."""


@dataclass(frozen=True, slots=True)
class _LookupKeys:
    """One readable bundle's keyed digests: never a token, never an identity.

    Each is ``HMAC-SHA256`` under the verifier's lookup key, which is itself
    derived from the master key (#2207), so a digest reveals nothing about
    its input to anyone without that key and is only ever held in memory.
    """

    credential: bytes = field(repr=False)
    consumer: bytes = field(repr=False)
    resource: bytes | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Candidate:
    """One indexed bundle whose lookup key matched the presented input."""

    path: Path
    digest: str


class _RoutingIndex:
    """The in-memory map from keyed digests to bundle files (#2207).

    Before it, every lookup decrypted every bundle. The index decrypts a
    bundle once, when it first appears or its file changes, and keeps only
    the keyed digests of what a lookup selects by. A lookup compares the
    presented input's digest with each entry in constant time and returns
    the matching files; the caller then decrypts and verifies each of those
    in full, so the index can narrow a lookup but never authenticate one.

    Every lookup re-lists the directory and stats each bundle, so an
    issue, a roll or a revocation by another process is seen at once: a new
    or replaced file (issuance links, a roll renames) has a new stamp and is
    read again, and a tombstone removes its bundle before any comparison.
    A damaged, tombstoned or stray bundle is skipped exactly as #2198 made it.
    """

    def __init__(
        self, state_directory: Path, cipher: AESGCM, lookup_key: bytes
    ) -> None:
        """Bind the directory and keys, then index every bundle once."""
        self._state_directory = state_directory
        self._cipher = cipher
        self._lookup_key = lookup_key
        self._lock = Lock()
        self._entries: dict[str, tuple[_Stamp, _LookupKeys | None]] = {}
        with self._lock:
            for _ in self._refresh():
                pass

    def digest(self, kind: str, value: str) -> bytes:
        """Return the keyed lookup digest of *value* as a *kind* field."""
        message = kind.encode() + b"\x00" + value.encode()
        return hmac.new(self._lookup_key, message, hashlib.sha256).digest()

    def candidates(self, kind: str, presented: bytes) -> tuple[_Candidate, ...]:
        """Refresh the index and return every bundle whose *kind* key matches.

        Every usable entry is compared, match or not, with
        :func:`hmac.compare_digest` over equal-length digests.
        """
        matched: list[_Candidate] = []
        with self._lock:
            for path, digest, keys in self._refresh():
                held = _lookup_field(keys, kind)
                if held is not None and hmac.compare_digest(held, presented):
                    matched.append(_Candidate(path, digest))
        return tuple(matched)

    def _refresh(self) -> Iterator[tuple[Path, str, _LookupKeys]]:
        """Yield each usable bundle's keys, re-reading only changed files."""
        seen: set[str] = set()
        for bundle_path in sorted(self._state_directory.glob("*.bundle")):
            digest = bundle_path.stem
            if _BUNDLE_NAME_RE.fullmatch(digest) is None:
                _skip_stray(digest)
                continue
            seen.add(digest)
            keys = self._usable_keys(bundle_path, digest)
            if keys is not None:
                yield bundle_path, digest, keys
        for gone in self._entries.keys() - seen:
            del self._entries[gone]

    def _usable_keys(self, bundle_path: Path, digest: str) -> _LookupKeys | None:
        """Return one bundle's keys, or ``None`` after logging why it is skipped."""
        revoked_path = bundle_path.with_suffix(".revoked")
        if revoked_path.exists():
            _skip(digest, "revoked")
            return None
        stamp = _stamp(bundle_path)
        cached = self._entries.get(digest)
        if cached is None or cached[0] != stamp:
            cached = (stamp, self._read_keys(bundle_path, digest))
            self._entries[digest] = cached
        if revoked_path.exists():
            _skip(digest, "revoked")
            return None
        if cached[1] is None:
            _skip(digest, "unreadable")
        return cached[1]

    def _read_keys(self, bundle_path: Path, digest: str) -> _LookupKeys | None:
        """Decrypt one bundle and keep only its keyed lookup digests."""
        try:
            document = _load_document(self._cipher, bundle_path, digest)
        except ValueError:
            return None
        oauth = document.mcp_oauth
        return _LookupKeys(
            credential=self.digest("credential", document.consumer_credential),
            consumer=self.digest("consumer", document.consumer_identity),
            resource=(
                None
                if oauth is None
                else self.digest(
                    "resource",
                    _resource_key(oauth.resource_url, oauth.authorization_server),
                )
            ),
        )


def _lookup_field(keys: _LookupKeys, kind: str) -> bytes | None:
    """Return the digest of *keys* that a *kind* lookup selects by."""
    if kind == "credential":
        return keys.credential
    if kind == "consumer":
        return keys.consumer
    return keys.resource


def _resource_key(resource_url: str, authorization_server: str) -> str:
    """Encode one (resource, issuer) pair unambiguously for its lookup digest."""
    return json.dumps([resource_url, authorization_server])


def _stamp(path: Path) -> _Stamp:
    """Return *path*'s file identity, or an impossible one once it is gone."""
    try:
        metadata = path.stat()
    except OSError:
        return (-1, -1, -1, -1)
    return (
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


class EncryptedFileRoutingCredentialVerifier:
    """Verify issued routing credentials without holding issuance authority.

    A lookup decrypts at most the bundles its keyed digest selects, normally
    one, and a token that selects none decrypts nothing (#2207); see
    :class:`_RoutingIndex`.
    """

    def __init__(self, state_directory: Path, *, master_key_file: Path) -> None:
        """Bind the encrypted bundle directory and its mounted decryption key."""
        self._state_directory = state_directory.resolve()
        _require_owner_only_directory(self._state_directory)
        master_key = _routing_master_key(master_key_file)
        self._cipher = AESGCM(master_key)
        lookup_key = hmac.new(master_key, _LOOKUP_KEY_LABEL, hashlib.sha256).digest()
        self._index = _RoutingIndex(self._state_directory, self._cipher, lookup_key)

    async def verify_credential(self, credential: str) -> RoutingPrincipal | None:
        """Return the one exact owner bound to *credential*, or fail closed."""
        return await asyncio.to_thread(self._verify_credential, credential)

    async def principal_for_consumer(
        self, consumer_identity: str
    ) -> RoutingPrincipal | None:
        """Return the one live owner of *consumer_identity*'s vault, or fail closed.

        The edge's route for an agent's OAuth access token (#1963): the token
        has already been verified, and its ``sub`` is the consumer identity
        this store issued the allocation for. Same scan, same refusals — a
        revoked or unreadable bundle matches no one, and two owners for one
        consumer answer ``None`` — so the agent route can never reach a vault
        the static credential route could not.

        Args:
            consumer_identity: A verified token's subject.

        Returns:
            The owning principal, with its replay state.
        """
        return await asyncio.to_thread(self._principal_for_consumer, consumer_identity)

    async def principal_for_resource(
        self,
        resource_url: str,
        *,
        authorization_server: str,
        consumer_identity: str,
    ) -> RoutingPrincipal | None:
        """Return the owner whose record names *resource_url* (#2003, R3-1).

        The edge's route for a per-allocation agent token: the token was
        verified for exactly *resource_url* by *authorization_server*. The
        record whose stored ``mcp_oauth`` names both is the allocation, and its
        consumer must be the token's ``sub``. Same scan and refusals as the
        other two lookups, so this route reaches no vault they could not.

        Args:
            resource_url: The per-allocation resource the request path names.
            authorization_server: The issuer the token was verified against.
            consumer_identity: The verified token's subject.

        Returns:
            The owning principal, or ``None`` unless all three agree.
        """
        return await asyncio.to_thread(
            self._principal_for_resource,
            resource_url,
            authorization_server,
            consumer_identity,
        )

    def shared_audience_activations(self, shared: McpOAuthSettings) -> tuple[str, ...]:
        """List every live activation not yet on its own resource (#2004).

        The edge refuses ``--refuse-shared-mcp-audience`` while this is
        non-empty.

        Args:
            shared: The edge's shared resource and issuer.

        Returns:
            The activation ids, sorted.

        Raises:
            ValueError: When any record is unreadable.
        """
        return _shared_audience_activations(self._state_directory, self._cipher, shared)

    def _principal_for_resource(
        self, resource_url: str, authorization_server: str, consumer_identity: str
    ) -> RoutingPrincipal | None:
        """Find the one record naming *resource_url*, by its lookup digest.

        Only a per-allocation resource selects a record: the shared edge
        resource is many records' at once and so names no owner here.
        """
        if not is_allocation_mcp_path(urlsplit(resource_url).path):
            return None
        owner = self._unique_owner(
            "resource",
            _resource_key(resource_url, authorization_server),
            lambda document: (
                document.mcp_oauth is not None
                and document.mcp_oauth.resource_url == resource_url
                and document.mcp_oauth.authorization_server == authorization_server
            ),
        )
        if owner is None or owner.consumer_identity != consumer_identity:
            return None
        return owner

    def _principal_for_consumer(
        self, consumer_identity: str
    ) -> RoutingPrincipal | None:
        """Find the one bundle issued to *consumer_identity*, by its digest."""
        return self._unique_owner(
            "consumer",
            consumer_identity,
            lambda document: document.consumer_identity == consumer_identity,
        )

    def _verify_credential(self, credential: str) -> RoutingPrincipal | None:
        """Find the bundle *credential* selects, then compare it in full."""
        try:
            presented = credential.encode()
        except UnicodeError:
            return None
        return self._unique_owner(
            "credential",
            credential,
            lambda document: hmac.compare_digest(
                document.consumer_credential.encode(), presented
            ),
        )

    def _unique_owner(
        self, kind: str, value: str, matches: Callable[[_BundleDocument], bool]
    ) -> RoutingPrincipal | None:
        """Return the one owner whose bundle *matches*, decrypting only candidates.

        The index narrows the lookup to the bundles whose *kind* digest equals
        *value*'s; each candidate is then decrypted and tested with *matches*
        exactly as the full scan tested every bundle, so the index can only
        ever remove a bundle from consideration, never vouch for one (#2207).

        Args:
            kind: Which lookup digest selects candidates.
            value: The presented input, digested under the lookup key.
            matches: The predicate one decrypted bundle must satisfy.

        Returns:
            The owner, or ``None`` on no match or a conflicting second match.
            A revoked or unreadable bundle matches nothing (#2198): it fails
            closed for its own vault without refusing every other one.
        """
        presented = self._index.digest(kind, value)
        matched: RoutingPrincipal | None = None
        conflicting = False
        for candidate in self._index.candidates(kind, presented):
            principal = self._verified(candidate, matches)
            if principal is not None:
                conflicting = conflicting or (
                    matched is not None and matched != principal
                )
                matched = principal
        return None if conflicting else matched

    def _verified(
        self, candidate: _Candidate, matches: Callable[[_BundleDocument], bool]
    ) -> RoutingPrincipal | None:
        """Decrypt one candidate bundle and return its owner if it *matches*.

        The tombstone is checked before and again after the read, so a
        revocation landing mid-read still removes the bundle (#2198).
        """
        revoked_path = candidate.path.with_suffix(".revoked")
        if revoked_path.exists():
            _skip(candidate.digest, "revoked")
            return None
        try:
            document = _load_document(self._cipher, candidate.path, candidate.digest)
        except ValueError:
            _skip(candidate.digest, "unreadable")
            return None
        if revoked_path.exists():
            _skip(candidate.digest, "revoked")
            return None
        if not matches(document):
            return None
        return RoutingPrincipal(
            document.requester_identity,
            document.consumer_identity,
            document.replay_state,
        )


def _skip(digest: str, reason: str) -> None:
    """Log one bundle the routing scan passed over, by digest only.

    The scan runs on every routed request, so a damaged bundle would repeat
    its warning on each one. Each ``(digest, reason)`` is a WARNING the first
    time this process meets it and DEBUG after; a new digest or a new reason
    for the same digest warns again (#2283).
    """
    level = logging.WARNING if _first_skip((digest, reason)) else logging.DEBUG
    _LOGGER.log(
        level, "routing scan skipped bundle digest=%s reason=%s", digest, reason
    )


def _skip_stray(name: str) -> None:
    """Log one stray bundle file name without echoing it, once per process.

    The name is only the dedupe key: a stray file is caller-placed input, so
    it never reaches the log, but a second stray file still warns (#2283).
    """
    level = logging.WARNING if _first_skip((name, "name")) else logging.DEBUG
    _LOGGER.log(level, "routing scan skipped bundle reason=name")


def _first_skip(key: tuple[str, str]) -> bool:
    """Record *key* as warned; return whether this process had not before."""
    with _SKIPS_LOCK:
        if key in _SKIPS_WARNED:
            return False
        _SKIPS_WARNED.add(key)
        return True


def _shared_audience_activations(
    state_directory: Path, cipher: AESGCM, shared: McpOAuthSettings
) -> tuple[str, ...]:
    """Return every live record not scoped to its own resource under *shared*.

    A record holding the shared resource, or none at all (legacy), is listed;
    so is one naming another edge or issuer, which no roll clears.  A revoked
    record is no allocation and is skipped.  Anything unreadable fails closed.

    Args:
        state_directory: The encrypted record directory.
        cipher: Its decryption key.
        shared: The configured shared edge settings.

    Returns:
        The listed activation ids, sorted.

    Raises:
        ValueError: On a stray file name or an unreadable record.
    """
    pending: list[str] = []
    for bundle_path in sorted(state_directory.glob("*.bundle")):
        digest = bundle_path.stem
        if _BUNDLE_NAME_RE.fullmatch(digest) is None:
            raise ValueError("runtime secret state is invalid")
        if bundle_path.with_suffix(".revoked").exists():
            continue
        document = _load_document(cipher, bundle_path, digest)
        held = document.mcp_oauth
        if held is None or held.shared_edge() != shared:
            pending.append(document.activation_id)
    return tuple(sorted(pending))


def _private_key_matches_certificate(
    private_key: CertificateIssuerPrivateKeyTypes,
    certificate: x509.Certificate,
) -> bool:
    """Compare public encodings without exposing either key in diagnostics."""
    private_public = private_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    certificate_public = certificate.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_public == certificate_public


def _require_owner_only_directory(path: Path) -> None:
    try:
        metadata = path.stat()
    except OSError as exc:
        raise ValueError("secret state directory is unreadable") from exc
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_mode & 0o077:
        raise ValueError("secret state directory must be owner-only")


def _exclusive_write(path: Path, value: bytes) -> None:
    """Create one owner-only file atomically and durably."""
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        os.close(descriptor)
        with suppress(FileNotFoundError):
            temporary.unlink()
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _replace_durably(path: Path, value: bytes) -> None:
    """Atomically replace one existing owner-only file, durably."""
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        with suppress(FileNotFoundError):
            temporary.unlink()
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _load_document(cipher: AESGCM, path: Path, digest: str) -> _BundleDocument:
    """Authenticate and decode one encrypted bundle without exposing plaintext."""
    encrypted = read_owner_only_file(path)
    if len(encrypted) <= _NONCE_BYTES:
        raise ValueError("runtime secret state is invalid")
    nonce, ciphertext = encrypted[:_NONCE_BYTES], encrypted[_NONCE_BYTES:]
    try:
        plaintext = cipher.decrypt(nonce, ciphertext, _aad(digest))
    except (InvalidTag, ValueError):
        raise ValueError("runtime secret state is invalid") from None
    return _BundleDocument.decode(plaintext)


def _validate_consumer_identity(value: str) -> str:
    return _validate_identity(value, field="consumer identity")


def _validate_identity(value: str, *, field: str) -> str:
    normalized = value.strip()
    if _SAFE_IDENTITY_RE.fullmatch(normalized) is None:
        raise ValueError(f"{field} is invalid for the registry")
    return normalized


def _activation_digest(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("activation id must not be blank")
    return hashlib.sha256(normalized.encode()).hexdigest()[:_ALLOCATION_DIGEST_LENGTH]


def _aad(activation_digest: str) -> bytes:
    return f"creek-runtime-v2\0{activation_digest}".encode()


def _legacy_replay_state(activation_id: str, credential: str) -> str:
    """Derive stable opaque replay state for a pre-replay encrypted bundle."""
    digest = hmac.digest(
        credential.encode(),
        b"creek-fly-replay-v1\0" + activation_id.encode(),
        "sha384",
    )
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _unb64(value: object) -> bytes:
    if not isinstance(value, str):
        raise ValueError("runtime secret field is invalid")
    return base64.b64decode(value, validate=True)


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)
