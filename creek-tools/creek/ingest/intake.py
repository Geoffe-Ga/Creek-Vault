"""What every incoming fragment gets before it is written: a tier and a scan.

Three write paths take an assembled fragment to the vault: ``run_ingest``
(``creek ingest``, ``creek sync``, Drive, ``creek.upload``, ``creek.journal``),
``creek process``, and Discord capture. Each passes it through
:func:`take_in` first, so no source is a way round either rule.

**The tier.** What the owner brings in is ``personal`` unless they mark it. A
mark is a declared tier for the whole import, or ``privacy_tier`` in a file's
own front matter; when both speak, the more private one holds.

**The scan.** The text is checked for secrets and personal details. Anything
that is dangerous whoever reads it (a key, a password, a card or Social
Security number) is masked in the note. The rest (an email address, a phone
number, an IP address, a random-looking string) is ordinary in a person's own
writing, so it is only named in the note's front matter. Neither touches the
file that was imported.
"""

from __future__ import annotations

import re
import secrets
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from creek.models import PrivacyTier
from creek.redact.patterns import PATTERN_METADATA
from creek.redact.redactor import Redactor
from creek.redact.scanner import HIGH_ENTROPY_PATTERN_NAME
from creek.vault.tier_reading import DEFAULT_TIER

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from creek.config import RedactionConfig
    from creek.ingest.base import IngestedFragment

FLAG_ONLY: Final[frozenset[str]] = frozenset(
    {"email", "phone_number", "ipv4", "ipv6", HIGH_ENTROPY_PATTERN_NAME},
)
"""Findings that are named and left in place.

A phone number in a journal is the owner's, and a long slug reads as random to
the entropy detector. Masking either would damage writing nobody asked to
change.
"""

MASKED: Final[frozenset[str]] = frozenset(PATTERN_METADATA) - FLAG_ONLY
"""Findings that are replaced. A pattern added later is masked by default."""

MASKED_KEY: Final[str] = "masked"
"""Front matter key listing what kinds of secret were masked in the note."""

FLAGGED_KEY: Final[str] = "contains"
"""Front matter key listing what kinds of personal detail the note holds."""


def findings_of(extra: Mapping[str, object] | None) -> dict[str, object]:
    """Return what a note's scan found, with ``None`` for a list it no longer has.

    Args:
        extra: The front matter :func:`take_in` settled for the note.

    Returns:
        Both scan keys, for an update to write over an edited note's old ones.
    """
    return {key: (extra or {}).get(key) for key in (MASKED_KEY, FLAGGED_KEY)}


_PRIVATE_KEY_BLOCK: Final[re.Pattern[str]] = re.compile(
    r"(?P<header>-----BEGIN[A-Z ]*PRIVATE KEY-----)"
    r"(?:\s*(?:[A-Za-z0-9+/=]{16,}|[A-Za-z-]+: [^\n]*))*"
    r"(?:\s*[A-Za-z0-9+/=]+)?"
    r"(?:\s*-----END[A-Z ]*PRIVATE KEY-----)?",
)
"""A PEM private key, header to footer.

The shared ``private_key`` pattern matches the header line alone and leaves the
key itself to the entropy detector, whose findings are only flagged here.
"""

_TOKEN_SHAPED: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Za-z]*[0-9])(?=[0-9]*[A-Za-z])[A-Za-z0-9]{16,}",
)
"""An unbroken run of letters and digits, as a key or an id is written.

The entropy detector also reads a link's words, a file path or a dated file
name as random. Naming those on most notes would teach the owner to ignore the
list, so a random-looking string is only reported beside a run of this shape.
"""


_ORDINARY_ADDRESS: Final[re.Pattern[str]] = re.compile(
    r"https?://(?![^\s<>()]*[?&#;][\w-]*"
    r"(?:token|key|secret|sig|auth|pass|pwd|code|credential|session)[\w-]*=)"
    r"[^\s<>()]+",
    re.IGNORECASE,
)
"""A web address with nothing in it named like a secret (#2500).

The address of a document, a song or a map carries an id that looks random. On
a blog that is most notes, so such an address is not read for random strings.
"""


def settle_tier(own: PrivacyTier, declared: PrivacyTier | None) -> PrivacyTier:
    """Return the tier an incoming fragment is filed at.

    Args:
        own: The tier its source declared, or ``unclassified`` for none.
        declared: The tier the whole import was declared at, or ``None``.

    Returns:
        The more private of the two, or ``personal`` when neither
        speaks.
    """
    # Deferred import: creek.classify pulls heavy deps; keep import light.
    from creek.classify.privacy_pass import escalate

    settled = escalate(own, declared or PrivacyTier.UNCLASSIFIED)
    return DEFAULT_TIER if settled is PrivacyTier.UNCLASSIFIED else settled


class SecretScan:
    """Mask the secrets and name the personal details in a piece of text.

    Honours the vault's ``redaction`` settings: ``enabled: false`` turns the
    scan off, ``dry_run: true`` names what would be masked and masks nothing,
    and the allowlist and custom patterns apply. A custom pattern is masked.
    """

    def __init__(self, config: RedactionConfig) -> None:
        """Build the scan.

        Args:
            config: The vault's redaction settings.
        """
        self._config = config
        self._redactor = Redactor(config, secrets.token_bytes(16))
        self._masked = MASKED | set(config.custom_patterns)

    @classmethod
    def for_vault(cls, vault_path: Path) -> SecretScan:
        """Build the scan from the settings *vault_path* holds.

        Args:
            vault_path: The vault root.

        Returns:
            The scan. A config that will not load gives the default settings:
            a typo in an unrelated block must not switch the scan off.
        """
        from creek.config import (
            CONFIG_LOAD_FAILURES,
            RedactionConfig,
            load_vault_config,
        )

        try:
            return cls(load_vault_config(vault_path).redaction)
        except CONFIG_LOAD_FAILURES:
            return cls(RedactionConfig())

    def scan(self, text: str) -> tuple[str, set[str], set[str]]:
        """Scan *text*.

        Args:
            text: The text.

        Returns:
            The text to store, the kinds of secret masked in it, and the kinds
            of personal detail left in it.
        """
        if not self._config.enabled:
            return text, set(), set()
        whole_keys = _PRIVATE_KEY_BLOCK.sub(r"\g<header>", text)
        found = self._kinds_in(text)
        masked, flagged = found & self._masked, found - self._masked
        if self._config.dry_run:
            return text, set(), found
        if not masked:
            return text, masked, flagged
        stored = self._redactor.redact_tokens(whole_keys, sorted(masked))
        return stored, masked, self._kinds_in(stored) - self._masked

    def _kinds_in(self, text: str) -> set[str]:
        """Return the kinds of finding in *text* worth telling the owner about."""
        kinds = self._redactor.kinds_in(text)
        if HIGH_ENTROPY_PATTERN_NAME in kinds and not self._holds_a_token(text):
            kinds.discard(HIGH_ENTROPY_PATTERN_NAME)
        return kinds

    def _holds_a_token(self, text: str) -> bool:
        """Report whether a random string stands outside *text*'s addresses."""
        rest = _ORDINARY_ADDRESS.sub(" ", text)
        return _TOKEN_SHAPED.search(
            rest
        ) is not None and HIGH_ENTROPY_PATTERN_NAME in self._redactor.kinds_in(rest)


@dataclass
class IntakeTally:
    """What a run's scan found, counted by note. Holds no note's words."""

    masked: Counter[str] = field(default_factory=Counter)
    flagged: Counter[str] = field(default_factory=Counter)

    def add(self, item: IngestedFragment) -> None:
        """Count one written fragment."""
        self.masked.update(item.extra_frontmatter.get(MASKED_KEY, ()))
        self.flagged.update(item.extra_frontmatter.get(FLAGGED_KEY, ()))

    def advisories(self) -> list[str]:
        """Return the run's findings as sentences, safe to send to any caller."""
        said = (
            (
                "Masked in the notes written (the imported files are unchanged)",
                self.masked,
            ),
            ("Found and left in the notes written", self.flagged),
        )
        return [f"{lead}: {_listed(counts)}." for lead, counts in said if counts]


def _listed(counts: Counter[str]) -> str:
    """Render ``{"email": 2}`` as ``email in 2 note(s)``."""
    return ", ".join(
        f"{name.replace('_', ' ')} in {count} note(s)"
        for name, count in sorted(counts.items())
    )


def take_in(
    item: IngestedFragment,
    scan: SecretScan,
    declared: PrivacyTier | None = None,
) -> IngestedFragment:
    """Settle an incoming fragment's tier and scan its text.

    Runs after the fragment's id was derived, so masking never changes which
    source a fragment is taken for.

    Args:
        item: The assembled fragment. Not mutated.
        scan: The vault's scan.
        declared: The tier the whole import was declared at, if any.

    Returns:
        The fragment to write.
    """
    body, masked, flagged = scan.scan(item.body)
    title, masked_title, flagged_title = scan.scan(item.fragment.title)
    extra = item.extra_frontmatter.copy()
    if kinds := masked | masked_title:
        extra[MASKED_KEY] = sorted(kinds)
    if kinds := flagged | flagged_title:
        extra[FLAGGED_KEY] = sorted(kinds)
    tier = settle_tier(PrivacyTier(item.fragment.privacy_tier), declared)
    fragment = item.fragment.model_copy(update={"title": title, "privacy_tier": tier})
    # Scanned too: the note it is looked for among was scanned when it was filed.
    earlier = item.earlier and item.earlier.model_copy(
        update={"body": scan.scan(item.earlier.body)[0]}
    )
    return item.model_copy(
        update={
            "fragment": fragment,
            "body": body,
            "extra_frontmatter": extra,
            "earlier": earlier,
        }
    )
