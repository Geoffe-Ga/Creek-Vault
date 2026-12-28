"""What looks like a secret to a pattern and holds none (#2518).

Four patterns are loose on purpose: any ``sk-`` with twenty characters after it,
and anything given to a name like ``API_KEY``, ``"token"`` or ``password``. They
also find ordinary words. What is let through here is only what cannot be a
value somebody pasted. A digit or a capital in a key, a literal, or anything
more than the reference itself, and it is still masked.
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

_WORDS = r"(?:[A-Za-z_]+\.)*[A-Za-z_]+"
_AS_BYTES = r"""(?:\.(?:en|de)code\((?:\\?["'](?:ascii|utf-?8)\\?["'])?\)+)*"""
_QUOTE = r"""\\?["']"""

_CODE: Final[re.Pattern[str]] = re.compile(
    rf"""
    [(\[]?(?:\w+\.)*[A-Za-z_]\w*\(          # a call: f(  f(x)  a.b({{  [f(
      (?: [({{\[]*
        | {_WORDS}(?:=[A-Za-z_]+)?{_AS_BYTES}
        | {_QUOTE}[A-Z]?[a-z]{{1,12}}       # the first word of a sentence
      )[)\]]*{_AS_BYTES}
    | [(\[]{_WORDS}[)\]]?                   # [name  (name)
    | \{{{_QUOTE}[A-Za-z_-]{{1,20}}{_QUOTE}:  # {{"Name": and its value after it
    """,
    re.VERBOSE,
)
"""A call, or a list, or a mapping, that names no value itself (#2525).

It only counts with a space on each side of the ``=``. A settings file leaves
none there, and a password may hold a bracket.
"""

_JOINED_NAMES: Final[re.Pattern[str]] = re.compile(
    rf"""
    f{_QUOTE}(?:\{{[a-z_.]+\}}[:/.-]?)+{_QUOTE}             # f"{{id}}:{{key}}"
    | [a-z_.]+(?:\+{_QUOTE}[:/.-]{_QUOTE}\+[a-z_.]+)+     # id+':'+key
    """,
    re.VERBOSE | re.IGNORECASE,
)
_VERSION: Final[re.Pattern[str]] = re.compile(r"=\d+(?:\.\d+)+")
_ONE_MARK: Final[re.Pattern[str]] = re.compile(r"[^\w\s\x21-\x7e]")
"""One symbol outside ASCII, like the copy sign a web page puts after code."""

_GIT_ADDRESS: Final[re.Pattern[str]] = re.compile(
    r"git@[\w.-]+:(?:[\w.~-]+/)+[\w.~-]+", re.IGNORECASE
)
"""Where a repository is, for the user that every git host calls ``git`` (#2535)."""

_ABOUT_A_PASSWORD: Final[re.Pattern[str]] = re.compile(
    r"str(?:ing)?|text|password|required|optional|hidden|invalid", re.IGNORECASE
)
"""What a form or a schema says of a password's field."""

_STARRED: Final[re.Pattern[str]] = re.compile(r":?\*+|[(\[{]")
_SOMEWHERE_ELSE: Final[re.Pattern[str]] = re.compile(
    r"\$?\{|\$[A-Z][A-Z_\d]*\Z|%[A-Z][A-Z_\d]*%\Z|<|.*://"
    r"|(?:[a-z]+[-_./])+(?:[a-z]+|\d{1,4})\Z"
)
"""A reference, an address, or lowercase words with joints, numbered or not."""

_FEWEST_SIGNS: Final = 10
"""How many different characters a random value of twenty or more has at least."""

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
        tokens, code that holds no value (#2525), or missing.
    """
    name, _, assigned = assignment.partition("=")
    if _is_code(name, assigned):
        return True
    # A second "=" makes it a comparison, judged by what stands on its right.
    assigned = assigned.lstrip("= \t\r\n")
    value = assigned.strip(_AFTER_A_VALUE)
    if _NO_VALUE.fullmatch(value) or _NO_VALUE.fullmatch(assigned):
        return True
    name = name.strip().lower()
    if name.endswith("tokens") and _COUNT.fullmatch(value):
        return True
    return assigned[:1] not in _QUOTES and _is_the_same_name(name, value)


def _is_code(name: str, assigned: str) -> bool:
    """Report whether the right side is code that names no value itself.

    Args:
        name: What stands left of the ``=``, with any space before it.
        assigned: What stands right of it, with any space after it.

    Returns:
        ``True`` for a pinned version, a lone symbol, names joined together,
        and, with a space on each side of the ``=``, a call or a list.
    """
    value = assigned.strip()
    spaced = name[-1:].isspace() and assigned[:1].isspace()
    shapes = [_VERSION, _ONE_MARK, _JOINED_NAMES, *([_CODE] if spaced else [])]
    return any(shape.fullmatch(value.rstrip(",;")) for shape in shapes)


def is_no_password(assignment: str) -> bool:
    """Report whether a ``password`` match holds no password (#2525).

    Args:
        assignment: What the pattern matched, like ``password: ""``.

    Returns:
        ``True`` when the value is missing, a reference, a placeholder, only
        asterisks, or one opening bracket.
    """
    assigned = re.split(r"[=:]", assignment, maxsplit=1)[-1]
    value = assigned.lstrip("= \t\r\n").strip(_AFTER_A_VALUE)
    return any(shape.fullmatch(value) for shape in (_NO_VALUE, _STARRED))


def describes_a_password(value: str) -> bool:
    """Report whether a ``named_password`` match is no password itself (#2528).

    Args:
        value: What stands in quotes after the name.

    Returns:
        ``True`` for a reference, a placeholder, only asterisks, or a word that
        a form or a schema has there, like ``"password": "string"``.
    """
    shapes = (_NO_VALUE, _STARRED, _ABOUT_A_PASSWORD)
    return any(shape.fullmatch(value) for shape in shapes)


def is_a_git_address(pair: str) -> bool:
    """Report whether an ``email_password_combo`` match says where code is (#2535).

    Args:
        pair: What the pattern matched, like ``git@example.com:name/repo.git``.

    Returns:
        ``True`` for the user ``git``, a host, and a path of two names or more.
    """
    return _GIT_ADDRESS.fullmatch(pair.rstrip(_AFTER_A_VALUE + ">.")) is not None


def looks_random(value: str) -> bool:
    """Report whether a ``named_secret`` match holds a random value (#2524).

    Args:
        value: What stands in quotes after the name.

    Returns:
        ``True`` for letters and digits mixed. ``False`` for a reference, an
        address, a placeholder, or words with joints between them.
    """
    return (
        re.search(r"\d", value) is not None
        and re.search(r"[A-Za-z]", value) is not None
        and len(set(value)) >= _FEWEST_SIGNS
        and _SOMEWHERE_ELSE.match(value) is None
    )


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


__all__ = [
    "assigns_no_secret",
    "describes_a_password",
    "is_a_git_address",
    "is_no_password",
    "is_plain_words",
    "looks_random",
]
