"""Compiled regex patterns for detecting sensitive data.

Each pattern is keyed by a human-readable name and compiled with
:func:`re.compile` for efficient repeated use.  The patterns are
intentionally conservative — they cover the most common formats
and are designed to be extended via :pyattr:`RedactionConfig.custom_patterns`.

Pattern metadata (severity, description, false-positive notes) is available
in :data:`PATTERN_METADATA` for reporting and documentation.
"""

import re
from dataclasses import dataclass
from typing import Final

_VALID_SEVERITIES: frozenset[str] = frozenset({"critical", "high", "medium", "low"})


@dataclass(frozen=True)
class PatternInfo:
    """Metadata for a redaction pattern.

    Attributes:
        pattern: The compiled regex pattern.
        description: Human-readable description of what the pattern detects.
        severity: Risk level — ``critical``, ``high``, ``medium``, or ``low``.
        false_positive_notes: Notes about common false positives.
    """

    pattern: re.Pattern[str]
    description: str
    severity: str
    false_positive_notes: str

    def __post_init__(self) -> None:
        """Validate severity is one of the allowed values.

        Raises:
            ValueError: If severity is not in ``_VALID_SEVERITIES``.
        """
        if self.severity not in _VALID_SEVERITIES:
            msg = (
                f"Invalid severity {self.severity!r}; "
                f"must be one of {sorted(_VALID_SEVERITIES)}"
            )
            raise ValueError(msg)


HIGH_ENTROPY_MIN_RUN: int = 20
"""Shortest base64url-ish run the generic secret detector considers at all.

Single source of truth for two things that must never drift apart:

* the repetition floor of the ``high_entropy_string`` candidate regex
  below, which interpolates this constant rather than repeating the number;
* the width of the sub-run window
  :func:`creek.redact.scanner.has_high_entropy_region` slides across a
  candidate run (Issue #942).

They are the same number by design. The invariant it buys: a substring the
detector would flag standing alone must not become undetectable merely by
being concatenated to a low-entropy neighbour. A window narrower than the
candidate floor would flag fragments too short to be candidates; a wider
one would leave the shortest candidates unmeasurable.
"""


_SECRET_GROUP: Final = "only_this_is_secret"


def secret_span(match: re.Match[str]) -> tuple[int, int]:
    """Return where the secret stands in what a pattern found.

    Args:
        match: A match of any pattern.

    Returns:
        The start and end of the part that the pattern sets apart, so that the
        name of a JSON field stays and the file still parses. The whole match
        for a pattern that sets none apart.
    """
    if _SECRET_GROUP in match.re.groupindex:
        return match.span(_SECRET_GROUP)
    return match.span()


PATTERN_METADATA: dict[str, PatternInfo] = {
    "api_key": PatternInfo(
        pattern=re.compile(
            r"(?:" r"AKIA[0-9A-Z]{16}" r"|" r"sk[-_][a-zA-Z0-9_-]{20,}" r")",
        ),
        description="API keys: AWS access key IDs (AKIA...) and sk-style tokens.",
        severity="critical",
        false_positive_notes="Short sk- prefixed strings in non-code contexts.",
    ),
    "password": PatternInfo(
        pattern=re.compile(
            r"(?i)(?:password|passwd)(?:\s*=\s*|[^\S\n]*:[^\S\n]*)\S+",
        ),
        description="Passwords written as `password = ...` or `password: ...`.",
        severity="critical",
        false_positive_notes=("Documentation examples with placeholder passwords."),
    ),
    "ssn": PatternInfo(
        pattern=re.compile(
            r"\b\d{3}-\d{2}-\d{4}\b",
        ),
        description="US Social Security Numbers in XXX-XX-XXXX format.",
        severity="critical",
        false_positive_notes=(
            "Date-like strings or version numbers with similar format."
        ),
    ),
    "email": PatternInfo(
        pattern=re.compile(
            r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b",
        ),
        description="Email addresses.",
        severity="medium",
        false_positive_notes=("Decorative @ symbols or scoped package names."),
    ),
    "credit_card": PatternInfo(
        pattern=re.compile(
            r"\b(?:"
            r"4\d{3}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4}"
            r"|"
            r"5[1-5]\d{2}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4}"
            r"|"
            r"3[47]\d{2}[-\s]?\d{6}[-\s]?\d{5}"
            r"|"
            r"6(?:011|5\d{2}|4[4-9]\d)[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4}"
            r")\b",
        ),
        description=("Credit card numbers: Visa, Mastercard, Amex, Discover."),
        severity="critical",
        false_positive_notes=("Random 16-digit numbers; test card numbers (4111...)."),
    ),
    "email_password_combo": PatternInfo(
        pattern=re.compile(
            r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}:[^\s]+",
        ),
        description="Email:password credential pairs (leaked format).",
        severity="critical",
        false_positive_notes=("URLs with @ and : in authority section."),
    ),
    "aws_secret_key": PatternInfo(
        pattern=re.compile(
            r"(?i)"
            r"(?:aws_secret_access_key|aws_secret)"
            r"\s*=\s*[A-Za-z0-9/+=]{40}",
        ),
        description="AWS secret access keys in config assignments.",
        severity="critical",
        false_positive_notes=("Base64-encoded strings of exactly 40 characters."),
    ),
    "private_key": PatternInfo(
        pattern=re.compile(
            r"-----BEGIN\s+"
            r"(?:RSA\s+|EC\s+|DSA\s+|OPENSSH\s+)?"
            r"PRIVATE\s+KEY-----",
        ),
        description="PEM private key header lines.",
        severity="critical",
        false_positive_notes=("Documentation or examples showing key formats."),
    ),
    "bearer_token": PatternInfo(
        pattern=re.compile(
            r"(?i)Bearer\s+[A-Za-z0-9\-._~+/]{8,}=*",
        ),
        description="Bearer tokens in Authorization headers.",
        severity="high",
        false_positive_notes=(
            "The word 'Bearer' in documentation without a real token."
        ),
    ),
    "env_secret": PatternInfo(
        pattern=re.compile(
            r"(?i)"
            r"(?:export\s+)?"
            r"(?:SECRET|TOKEN|API_KEY|PRIVATE_KEY|ACCESS_KEY)"
            r"[A-Z_]*\s*=\s*[^\s]+",
        ),
        description="Environment variable secrets (export KEY=value).",
        severity="high",
        false_positive_notes=(
            "Shell scripts setting non-secret env vars with similar names."
        ),
    ),
    "named_secret": PatternInfo(
        pattern=re.compile(
            r"(?i)(?:\\?[\"']|(?<![\w-]))"
            r"(?!(?:next|prev|page|sync|continuation|cancel)[\w-]*token)"
            r"[\w-]{0,40}?"
            r"(?:token|secret|api[_-]?key|private[_-]?key|access[_-]?key)"
            r"(?:\\?[\"'])?\s*:\s*\\?[\"']"
            rf"(?P<{_SECRET_GROUP}>[^\s\"'\\]{{20,}})\\?[\"']",
        ),
        description='Secrets written as `"token": "value"`, as in JSON (#2524).',
        severity="critical",
        false_positive_notes="Random ids kept under a name that says token.",
    ),
    "named_password": PatternInfo(
        pattern=re.compile(
            r"(?i)(?:password|passwd|passphrase)\\?[\"']\s*:\s*\\?[\"']"
            rf"(?P<{_SECRET_GROUP}>[^\s\"'\\]+)\\?[\"']",
        ),
        description='Passwords written as `"password": "value"`, as in JSON (#2528).',
        severity="critical",
        false_positive_notes="A form's label or a schema's type of one word.",
    ),
    "slack_token": PatternInfo(
        pattern=re.compile(
            r"xox[bpsa]-[0-9a-zA-Z\-]{10,}",
        ),
        description="Slack API tokens (xoxb-, xoxp-, xoxs-, xoxa-).",
        severity="critical",
        false_positive_notes="Rare; format is distinctive.",
    ),
    "phone_number": PatternInfo(
        pattern=re.compile(
            r"(?<!\d)"
            r"(?:"
            r"\(\d{3}\)\s?\d{3}[-.\s]\d{4}"
            r"|"
            r"\d{3}[-.\s]\d{3}[-.\s]\d{4}"
            r")"
            r"(?!\d)",
        ),
        description="US phone numbers in common formats.",
        severity="medium",
        false_positive_notes=("SSN-like patterns; random digit sequences."),
    ),
    "github_token": PatternInfo(
        pattern=re.compile(
            r"gh[pousr]_[A-Za-z0-9_]{36,}",
        ),
        description="GitHub personal access tokens and app tokens.",
        severity="critical",
        false_positive_notes="Rare; prefix format is distinctive.",
    ),
    "jwt": PatternInfo(
        pattern=re.compile(
            r"eyJ[A-Za-z0-9_-]{10,}" r"\.eyJ[A-Za-z0-9_-]{10,}" r"\.[A-Za-z0-9_-]{10,}",
        ),
        description="JSON Web Tokens (three base64url-encoded segments).",
        severity="high",
        false_positive_notes="Long base64-encoded strings with dots.",
    ),
    "discord_bot_token": PatternInfo(
        pattern=re.compile(
            r"(?<![A-Za-z0-9_-])[MN][A-Za-z0-9_-]{23,38}"
            r"\.[A-Za-z0-9_-]{6,7}"
            r"\.[A-Za-z0-9_-]{27,40}(?![A-Za-z0-9_-])",
        ),
        description="Discord bot tokens (three dot-separated base64url segments).",
        severity="critical",
        false_positive_notes=(
            "Other dotted base64url-ish triplets; the JWT pattern overlaps "
            "but uses an `eyJ` prefix instead of `M`/`N`."
        ),
    ),
    "github_pat": PatternInfo(
        pattern=re.compile(
            r"\bgithub_pat_[A-Za-z0-9_]{59,}\b",
        ),
        description="GitHub fine-grained personal access tokens (github_pat_...).",
        severity="critical",
        false_positive_notes=(
            "Documentation strings literally writing `github_pat_...` — use "
            "`false_positive_allowlist` to suppress those."
        ),
    ),
    "stripe_key": PatternInfo(
        pattern=re.compile(
            r"\b[srpk]k_(?:live|test)_[A-Za-z0-9]{24,}\b",
        ),
        description="Stripe API keys (sk_live/sk_test/pk_live/pk_test/rk_*).",
        severity="critical",
        false_positive_notes=(
            "The api_key pattern also reaches the `sk_live_` and `sk_test_` "
            "prefixes; `pk_` and `rk_` keys match stripe_key alone. Where "
            "both match, the two spans are identical and are unioned into "
            "one region (#832). Both are `critical` and the widths tie, so "
            "the label falls to PATTERN_METADATA declaration order and the "
            "single marker written is [REDACTED:api_key]."
        ),
    ),
    "anthropic_key": PatternInfo(
        pattern=re.compile(
            r"\bsk-ant-[A-Za-z0-9_-]{20,}\b",
        ),
        description="Anthropic API keys (explicit sk-ant- prefix).",
        severity="critical",
        false_positive_notes=(
            "Already covered by the generic api_key pattern but the explicit "
            "entry surfaces clearer telemetry in the report. On `--apply` "
            "the two identical spans merge and the single marker written is "
            "[REDACTED:api_key]."
        ),
    ),
    "openai_project_key": PatternInfo(
        pattern=re.compile(
            r"\bsk-proj-[A-Za-z0-9_-]{20,}\b",
        ),
        description="OpenAI project-scoped API keys (sk-proj- prefix).",
        severity="critical",
        false_positive_notes=(
            "Like anthropic_key, partially overlaps with the generic api_key "
            "pattern; the explicit entry distinguishes provider in reports. "
            "On `--apply` the two identical spans merge and the single "
            "marker written is [REDACTED:api_key]."
        ),
    ),
    "ipv4": PatternInfo(
        pattern=re.compile(
            r"(?<![\w.])"
            r"(?:25[0-5]|2[0-4]\d|1\d{2}|[1-9]?\d)"
            r"(?:\.(?:25[0-5]|2[0-4]\d|1\d{2}|[1-9]?\d)){3}"
            r"(?![\w.])",
        ),
        description="IPv4 addresses with octet-range validation (0-255).",
        severity="medium",
        false_positive_notes=(
            "Version numbers like `1.2.3.4` will match; allowlist private "
            "ranges (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16) per project."
        ),
    ),
    "high_entropy_string": PatternInfo(
        pattern=re.compile(rf"[A-Za-z0-9+/=_\-]{{{HIGH_ENTROPY_MIN_RUN},}}"),
        description=(
            f"Generic high-entropy substrings (≥{HIGH_ENTROPY_MIN_RUN} "
            "base64url-ish chars) against the configured "
            "RedactionConfig.min_confidence threshold. A run is flagged "
            "when the whole run clears that threshold OR when any "
            f"contiguous {HIGH_ENTROPY_MIN_RUN}-character window of it "
            "does, so a secret cannot be hidden by gluing predictable "
            "filler alongside it (Issue #942)."
        ),
        severity="medium",
        false_positive_notes=(
            "Long random-looking identifiers, hashes, and content-addressed "
            "filenames will match. The sub-run window also flags a "
            "mostly-predictable run that contains one dense "
            f"{HIGH_ENTROPY_MIN_RUN}-character stretch. Tune via "
            "RedactionConfig.min_confidence (raising it narrows both gates) "
            "or add the whole run to false_positive_allowlist, which "
            "is checked before either gate."
        ),
    ),
    "ipv6": PatternInfo(
        pattern=re.compile(
            r"(?<![:\w.])(?:"
            r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
            r"|(?:[0-9A-Fa-f]{1,4}:){1,7}:"
            r"|(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}"
            r"|(?:[0-9A-Fa-f]{1,4}:){1,5}(?::[0-9A-Fa-f]{1,4}){1,2}"
            r"|(?:[0-9A-Fa-f]{1,4}:){1,4}(?::[0-9A-Fa-f]{1,4}){1,3}"
            r"|(?:[0-9A-Fa-f]{1,4}:){1,3}(?::[0-9A-Fa-f]{1,4}){1,4}"
            r"|(?:[0-9A-Fa-f]{1,4}:){1,2}(?::[0-9A-Fa-f]{1,4}){1,5}"
            r"|[0-9A-Fa-f]{1,4}:(?::[0-9A-Fa-f]{1,4}){1,6}"
            r"|::(?:[0-9A-Fa-f]{1,4}:){0,5}[0-9A-Fa-f]{1,4}"
            r"|::(?:[fF]{4}(?::0{1,4})?:)?"
            r"(?:(?:25[0-5]|(?:2[0-4]|1?\d)?\d)\.){3}"
            r"(?:25[0-5]|(?:2[0-4]|1?\d)?\d)"
            r")(?![:\w.])",
        ),
        description="IPv6 addresses (full, shortened, and IPv4-mapped forms).",
        severity="medium",
        false_positive_notes=(
            "Loopback (`::1`) and link-local (`fe80::`) addresses match by "
            "design; allowlist them when scanning code or documentation."
        ),
    ),
}

_DETECTOR_ONLY_PATTERNS: frozenset[str] = frozenset({"high_entropy_string"})
"""Pattern names whose matching is implemented by a non-regex detector.

These entries live in :data:`PATTERN_METADATA` (so reports can look up
severity and descriptions) but are excluded from
:data:`REDACTION_PATTERNS` so the standard regex scan does not double-fire.
"""

REDACTION_PATTERNS: dict[str, re.Pattern[str]] = {
    name: info.pattern
    for name, info in PATTERN_METADATA.items()
    if name not in _DETECTOR_ONLY_PATTERNS
}
"""Flat mapping of pattern name to compiled regex, for backward compatibility."""
