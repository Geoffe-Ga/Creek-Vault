"""Property-based tests for ``creek.redact.redactor.Redactor``.

Redaction must be idempotent: applying it twice yields the same output
as once, so a marker the redactor emitted is never itself rewritten on a
later pass. Hypothesis fuzzes inputs that mix arbitrary text with
recognisable secrets to exercise these contracts on the patch logic.

Since #945 idempotence is enforced across the ``min_confidence`` range it
claims, not only at the ``0.6`` default. It used to hold at ``0.6`` by a
0.016-bit accident of pattern-name entropy and to fail outright at
``0.0``, where ``[REDACTED:email_password_combo]`` was rewritten into
``[REDACTED:[REDACTED:high_entropy_string]]`` on every further pass. It
now holds because a marker's own candidate run is exempt from candidacy.

Precondition, stated because a degenerate operator template can void it:
the guarantee covers a ``replacement_template`` whose ``{name}`` is
delimited on both sides by a character outside ``[A-Za-z0-9+/=_-]`` (the
default ``[REDACTED:{name}]`` is). Without a delimiter the spliced marker
can end up flush against neighbouring token characters, forming a NEW,
longer run that is correctly *not* exempt — fail-closed, but not a fixed
point.
"""

from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from creek.config import RedactionConfig
from creek.redact.redactor import Redactor, _merge_spans, _Span
from creek.redact.scanner import (
    HIGH_ENTROPY_PATTERN_NAME,
    entropy_threshold,
    has_high_entropy_region,
    iter_unmarked_candidates,
)

_PROFILE = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# A private-key shape, not a real key. Assembled on purpose: the
# `detect-private-key` hook is a bare byte scan with no allowlist pragma, so a
# contiguous header literal makes this file uncommittable (#1791). Do not
# "simplify" the join away.
_PEM_KIND = "RSA PRIVATE KEY"
_PEM_SHAPED_SAMPLE = f"-----BEGIN {_PEM_KIND}-----xxx-----END {_PEM_KIND}-----"

# Synthetic secrets are deliberately well-known examples so they appear
# in no real configuration and can be safely committed to source control.
# Each line carries `# pragma: allowlist secret` so detect-secrets does
# not flag them — these are pattern-shape literals, not real credentials.
_SECRET_SAMPLES = st.sampled_from(
    [
        "AKIAIOSFODNN7EXAMPLE",  # pragma: allowlist secret  AWS test example
        "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAACAQDexample==",  # pragma: allowlist secret
        _PEM_SHAPED_SAMPLE,
        "user@example.com",
        "555-12-3456",
        "4111111111111111",  # pragma: allowlist secret  card test PAN
        # pragma: allowlist secret  (email:password shape, not a credential)
        # The #945 killer, and the reason this suite missed the bug for so
        # long. It is the only built-in pattern whose NAME is 20 characters,
        # so its marker is the only one the default template renders with a
        # candidate run — and idempotence is violated on the *second* pass,
        # not the first: `once` is a clean marker and `twice` used to be
        # `[REDACTED:[REDACTED:high_entropy_string]]`. Feeding an
        # already-redacted marker in as input would NOT catch it, because
        # the corruption is itself a fixed point after one rewrite.
        "user@example.com:example-not-a-password",
    ]
)

_TEXT_NOISE = st.text(
    alphabet=st.characters(blacklist_categories=["Cs"]),
    max_size=200,
)


_IDEMPOTENCE_CONFIDENCES = (0.0, 0.6)
"""The default, and the 2.5 floor where every gate is most permissive."""


def _make_redactor(min_confidence: float = 0.6) -> Redactor:
    """Construct a Redactor with default patterns and a fixed salt.

    Args:
        min_confidence: Entropy sensitivity to build the config with;
            defaults to the ``RedactionConfig`` default so existing
            callers are unchanged.

    Returns:
        A redactor over the built-in patterns at that confidence.
    """
    return Redactor(
        RedactionConfig(min_confidence=min_confidence),
        salt=b"property-test-salt",
    )


@_PROFILE
@given(
    prefix=_TEXT_NOISE,
    secret=_SECRET_SAMPLES,
    suffix=_TEXT_NOISE,
    min_confidence=st.sampled_from(_IDEMPOTENCE_CONFIDENCES),
)
def test_redaction_is_idempotent(
    prefix: str, secret: str, suffix: str, min_confidence: float
) -> None:
    """Applying redaction twice produces the same output as once.

    Fuzzed at the 2.5 floor as well as the default since #945: below the
    old crossover the redactor rewrote its own markers, so the property
    held only over the range this test happened to sample.
    """
    redactor = _make_redactor(min_confidence)
    content = f"{prefix}{secret}{suffix}"
    once = redactor.redact_content(content)
    twice = redactor.redact_content(once)
    assert once == twice


@_PROFILE
@given(noise=_TEXT_NOISE)
def test_redaction_preserves_non_sensitive_text(noise: str) -> None:
    """Text whose patterns did not fire passes through verbatim.

    Hypothesis can generate strings that happen to match a built-in
    pattern (e.g. an email-shaped substring); the test partitions on
    whether a redaction marker actually appeared:
      - No marker  → redacted output must equal the input exactly.
      - Has marker → at most a handful of substitutions, bounded by
        a length tied to the *number of markers actually present*
        rather than the input length, so a pathological 4x-expansion
        regression cannot pass.
    """
    redactor = _make_redactor()
    redacted = redactor.redact_content(noise)

    if "[REDACTED:" not in redacted:
        # Guard against the canonical regression: the redactor mutates
        # text that should be inert. Equality is the right contract
        # here — there is no mechanism by which Redactor.redact_content
        # would legitimately rewrite a non-matching string.
        assert redacted == noise
        return

    # When markers DID fire, each one replaces a single matched span
    # with a bounded marker like "[REDACTED:email]" (≤ 64 chars in
    # current patterns). The total expansion is therefore at most
    # `marker_count * 64` characters — *not* a multiple of the input
    # length — so a regression that ballooned each substitution to
    # several KB would fail this assertion.
    marker_count = redacted.count("[REDACTED:")
    assert len(redacted) <= len(noise) + marker_count * 64


@_PROFILE
@given(prefix=_TEXT_NOISE, secret=_SECRET_SAMPLES, suffix=_TEXT_NOISE)
def test_redacted_marker_is_present_when_secret_matches(
    prefix: str, secret: str, suffix: str
) -> None:
    """A known secret bounded by delimiters is always fully redacted (#435).

    The secret is whitespace-delimited from the noise so adjacency cannot
    *fuse* with and invalidate its pattern token. (A word char glued straight
    onto an email TLD — ``user@example.com0`` — is genuinely not an email and
    is correctly left intact; that boundary decision is pinned by the
    deterministic tests below. Gating ``secret not in redacted`` on the mere
    presence of *any* ``[REDACTED:`` marker — which can come from unrelated
    high-entropy noise in the prefix — was the bug behind #435.)
    """
    redactor = _make_redactor()
    # Gate on whether the secret matches a pattern as a clean, delimited token
    # (some samples — e.g. a low-entropy ssh-rsa body — match no built-in
    # pattern). This is the precise precondition the #435 bug lacked: it gated
    # on *any* marker appearing, which could come from unrelated prefix noise.
    if secret in redactor.redact_content(f" {secret} "):
        return
    content = f"{prefix} {secret} {suffix}"
    redacted = redactor.redact_content(content)
    # A matching secret, delimited from the noise, is removed whole — no
    # fragment of the matched secret survives.
    assert secret not in redacted


def test_digit_glued_email_is_left_intact_but_bounded_email_is_redacted() -> None:
    """The #435 boundary decision: a word char glued to the TLD is not an email.

    ``user@example.com0`` is not a valid email (``.com0`` is not a TLD), so
    redacting ``user@example.com`` out of it is *not* attempted — doing so
    would leave fragments for inputs like ``user@example.community``. A
    properly bounded email is redacted whole. So a redaction marker that
    appears alongside such a glued string does not mean a leak occurred.
    """
    redactor = _make_redactor()
    # Glued to a digit → not an email → correctly left intact.
    assert redactor.redact_content("user@example.com0") == "user@example.com0"
    # Bounded → redacted whole.
    bounded = redactor.redact_content("contact user@example.com today")
    assert "user@example.com" not in bounded
    assert "[REDACTED:email]" in bounded


def test_high_entropy_email_local_part_redacted_whole_no_fragment() -> None:
    """An email with a high-entropy local part is redacted as one whole email.

    The ``email`` match and the high-entropy candidate (the local part)
    are both collected against the *original* content and unioned, so the
    whole address is replaced and no high-entropy fragment of it is left
    behind — the failure mode #435's title warned about. The union is
    labelled ``email`` because both patterns are severity "medium" and
    the tie-break picks the widest contributing span (#909).

    Equality on the full string is deliberate: substring checks cannot
    tell "redacted whole" from "redacted with a surviving remainder".
    """
    redactor = _make_redactor()
    out = redactor.redact_content("key aB3xY7zQ9mK2pL5nR8vT4wd@example.com end")
    assert out == "key [REDACTED:email] end"


@_PROFILE
@given(prefix=_TEXT_NOISE, suffix=_TEXT_NOISE)
def test_redaction_with_dryrun_or_disabled_unsupported(
    prefix: str, suffix: str
) -> None:
    """``redact_content`` always replaces — dry-run is the caller's
    responsibility (it never silently no-ops).
    """
    redactor = _make_redactor()
    content = f"{prefix}user@example.com{suffix}"
    redacted = redactor.redact_content(content)
    if "user@example.com" in redacted:
        # Email pattern didn't fire — must be allowlisted somewhere.
        # Either way, redact_content must not have raised.
        return
    assert "[REDACTED:" in redacted


def test_redaction_known_aws_key_smoke() -> None:
    """Concrete regression case: a documented AWS test key is redacted."""
    redactor = _make_redactor()
    content = "key=AKIAIOSFODNN7EXAMPLE in config"
    redacted = redactor.redact_content(content)
    assert "AKIAIOSFODNN7EXAMPLE" not in redacted, (
        "Built-in patterns should redact AWS access keys"
    )


@pytest.mark.parametrize("min_confidence", _IDEMPOTENCE_CONFIDENCES)
@pytest.mark.parametrize(
    "secret",
    [
        "foo@bar.com",
        "555-12-3456",
        # pragma: allowlist secret  (email:password shape, not a credential)
        "foo@bar.com:example-not-a-password",
    ],
)
def test_redaction_idempotency_concrete(secret: str, min_confidence: float) -> None:
    """Concrete idempotency guard separate from Hypothesis.

    Parametrised over ``min_confidence`` since #945 for the same reason
    as the fuzzed sibling: idempotence must hold across the configurable
    range, not only at the default the fixtures happened to use.
    """
    redactor = _make_redactor(min_confidence)
    once = redactor.redact_content(f"prefix {secret} suffix")
    twice = redactor.redact_content(once)
    assert once == twice


class _LoopingRedactor(Redactor):
    """The redactor as it was before #946: every span against every run.

    Kept as the oracle for the faster form. It sweeps the text once per
    question and compares every pair, so it is slow and easy to read. The
    pattern matching, merging and splicing are shared, because #946 did not
    touch them.
    """

    def _runs(self, content: str) -> list[tuple[int, int]]:
        """Sweep *content* for the runs a span may be widened onto.

        Args:
            content: The text to sweep.

        Returns:
            Half-open offsets of every run the allowlist does not name.
        """
        allowlist = self.config.false_positive_allowlist
        return [
            candidate.span()
            for candidate in iter_unmarked_candidates(
                content, marker_runs=self._marker_runs
            )
            if candidate.group() not in allowlist
        ]

    def _entropy_spans(self, content: str, start_order: int) -> list[_Span]:
        """Return a span for every run that reads as random.

        Args:
            content: The text to sweep.
            start_order: The order to number the spans from.

        Returns:
            One span per random-looking run.
        """
        threshold = entropy_threshold(self.config.min_confidence)
        hot = [
            (start, end)
            for start, end in self._runs(content)
            if has_high_entropy_region(content[start:end], threshold)
        ]
        return [
            _Span(start, end, HIGH_ENTROPY_PATTERN_NAME, start_order + index)
            for index, (start, end) in enumerate(hot)
        ]

    def _splice_widened(self, content: str, spans: list[_Span]) -> str:
        """Widen each span by comparing it with every run, then splice.

        Args:
            content: The text the spans index into.
            spans: The matches to widen.

        Returns:
            The redacted text.
        """
        widened = []
        for span in spans:
            start, end = span.start, span.end
            for run_start, run_end in self._runs(content):
                if run_start < span.start < run_end:
                    start = run_start
                if run_start < span.end < run_end:
                    end = run_end
            widened.append(_Span(start, end, span.pattern_name, span.order))
        return self._splice_markers(content, _merge_spans(widened))

    def redact_content(
        self, content: str, pattern_types: list[str] | None = None
    ) -> str:
        """Redact every pattern the slow way.

        Args:
            content: The text to redact.
            pattern_types: Must be ``None``; narrowing is not under test.

        Returns:
            The redacted text.
        """
        assert pattern_types is None
        spans = self._collect_spans(content, self._patterns)
        spans += self._entropy_spans(content, len(spans))
        return self._splice_widened(content, spans)

    def redact_tokens(self, content: str, pattern_types: list[str]) -> str:
        """Redact the named patterns the slow way.

        Args:
            content: The text to redact.
            pattern_types: The pattern names to apply.

        Returns:
            The redacted text.
        """
        chosen = {k: v for k, v in self._patterns.items() if k in pattern_types}
        return self._splice_widened(content, self._collect_spans(content, chosen))

    def kinds_in(self, content: str) -> set[str]:
        """Name every pattern that matches, the slow way.

        Args:
            content: The text to scan.

        Returns:
            Pattern names.
        """
        spans = self._collect_spans(content, self._patterns)
        unexplained = [
            run
            for run in self._entropy_spans(content, len(spans))
            if not any(s.start < run.end and run.start < s.end for s in spans)
        ]
        return {span.pattern_name for span in (*spans, *unexplained)}


_PARITY_PIECES = (
    "AKIAIOSFODNN7EXAMPLE",  # pragma: allowlist secret  AWS test example
    "aB3xK9mQ7zR2vN5tL8wY",  # pragma: allowlist secret  random, no pattern
    "order-555-123-4567-confirmation",
    "path/123-45-6789/more",
    "550e8400-e29b-41d4-a716-446655440000",
    "user@example.com",
    "[REDACTED:email_password_combo]",
    "z" * 14,
    "note",
    "10.0.0.1",
)
"""Matches, runs with no match, a marker, filler and plain words."""

_PARITY_TEXT = st.lists(
    st.tuples(
        st.sampled_from(_PARITY_PIECES),
        st.sampled_from(["", "-", "_", "/", "+", "=", " ", ".", "\n"]),
    ),
    max_size=12,
).map(lambda pairs: "".join(piece + joiner for piece, joiner in pairs))
"""Pieces glued by the characters that extend a run, and by some that end one."""


@_PROFILE
@given(
    content=_PARITY_TEXT,
    allowlist=st.lists(st.sampled_from(_PARITY_PIECES), max_size=3),
    min_confidence=st.sampled_from([0.0, 0.6, 1.0]),
)
def test_output_matches_the_pairwise_redactor(
    content: str, allowlist: list[str], min_confidence: float
) -> None:
    """#946 changed the cost and no byte of the output.

    The custom patterns add the two shapes a built-in never has: a match of
    zero width inside a run, and a match that stops partway through one.
    """
    config = RedactionConfig(
        min_confidence=min_confidence,
        false_positive_allowlist=allowlist,
        custom_patterns={"empty": r"(?=zzzz)", "partial": r"nfirm"},
    )
    fast = Redactor(config, salt=b"property-test-salt")
    slow = _LoopingRedactor(config, salt=b"property-test-salt")
    chosen = ["phone_number", "ssn", "api_key", "empty", "partial"]

    assert fast.redact_content(content) == slow.redact_content(content)
    assert fast.redact_tokens(content, chosen) == slow.redact_tokens(content, chosen)
    assert fast.kinds_in(content) == slow.kinds_in(content)
