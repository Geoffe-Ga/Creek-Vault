"""What looks like a secret to a pattern and holds none (#2518).

Two patterns are loose on purpose: any ``sk-`` with twenty characters after it,
and anything assigned to a name like ``API_KEY``. Both also find ordinary words.
What is let through here is only what cannot be a value somebody pasted. A
digit or a capital in a key, a literal, or anything more than the reference
itself, and it is still masked.
"""

from __future__ import annotations

import re
from typing import Final

_KEY_OF_PLAIN_WORDS: Final[re.Pattern[str]] = re.compile(
    r"sk[-_](?!(?:live|test|ant|proj|admin|svcacct)[-_])[a-z]{1,16}"
    r"(?:[-_]+[a-z]{1,16})+[-_]*"
)
"""Lowercase words, as in ``risk_management_strategy_overview``.

A key's random part has digits, capitals or a longer run of letters. What starts
the way a real key does is never let through.
"""

_NO_VALUE: Final[re.Pattern[str]] = re.compile(
    r"""
    (?:none|null|nil|undefined|true|false)?         # nothing at all
    | \$\{[a-z_]\w*\} | \$\([a-z]* | \$?\{\{(?:[a-z_.]+\}\})?   # ${X}, $(cmd, {{X}}
    | (?-i:\$[A-Z][A-Z_]{2,}\d? | %[A-Z][A-Z_]{2,}%)     # $NAME, %NAME%
    | \{[a-z_.]+\}                                       # {name} in a template
    | (?:\w+\.)*(?:environ|getenv|env)(?:\.get)?         # os.environ["NAME"]
      (?:\.[a-z_]+ | [\[(]\\?["']?[a-z_]+\\?["']?[\])]?)
    | (?:your|insert|replace|enter|paste)(?:[-_][a-z]+)+ # your-api-key
    | <[a-z][a-z_-]*>?                                   # <your-key>
    | (?:[a-z]{2,4}[-_])*(?:x{3,}|\*{3,}|\.{3}|…)        # sk-...
    """,
    re.IGNORECASE | re.VERBOSE,
)
"""A reference to a value kept elsewhere, a placeholder for one, or none."""

_QUOTES: Final = "\"'`\\"
_AFTER_A_VALUE: Final = _QUOTES + ",;)"

_COUNT: Final[re.Pattern[str]] = re.compile(r"\d[\d_,]*")
_NAMES_ONLY: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_]+(?:\.[A-Za-z_]+)*")
_WORD_EDGE: Final[re.Pattern[str]] = re.compile(r"\.|(?<=[a-z])(?=[A-Z])")


def is_plain_words(key: str) -> bool:
    """Report whether an ``api_key`` match is ordinary words (#2518).

    Args:
        key: What the pattern matched, from its ``sk`` on.

    Returns:
        ``True`` for lowercase words joined by hyphens or underscores.
    """
    return _KEY_OF_PLAIN_WORDS.fullmatch(key) is not None


def assigns_no_secret(assignment: str) -> bool:
    """Report whether an ``env_secret`` match assigns nothing secret (#2518).

    Args:
        assignment: What the pattern matched, like ``API_KEY=$API_KEY``.

    Returns:
        ``True`` when the value is a reference, a placeholder, a count of
        tokens, or missing.
    """
    name, _, assigned = assignment.partition("=")
    # A second "=" makes it a comparison, judged by what stands on its right.
    assigned = assigned.lstrip("= \t\r\n")
    value = assigned.strip(_AFTER_A_VALUE)
    if _NO_VALUE.fullmatch(value) or _NO_VALUE.fullmatch(assigned):
        return True
    name = name.strip().lower()
    if name.endswith("tokens") and _COUNT.fullmatch(value):
        return True
    return assigned[:1] not in _QUOTES and _is_the_same_name(name, value)


def _is_the_same_name(name: str, value: str) -> bool:
    """Report whether *value* is a variable called what it is assigned to.

    Args:
        name: The name on the left, in lower case.
        value: What is on the right, unquoted.

    Returns:
        ``True`` for ``api_key=api_key``, ``token=self.token`` and
        ``api_key=openaiApiKey``.
    """
    if _NAMES_ONLY.fullmatch(value) is None:
        return False
    words = _WORD_EDGE.sub("_", value).lower()
    return words == name or words.endswith(f"_{name}")


__all__ = ["assigns_no_secret", "is_plain_words"]
