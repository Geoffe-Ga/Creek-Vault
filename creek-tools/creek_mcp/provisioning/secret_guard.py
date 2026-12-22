"""Make a secret-bearing dataclass refuse to be serialized (#1919).

``field(repr=False)`` hides a secret from ``repr`` and from nothing else:
``dataclasses.asdict`` and ``dataclasses.astuple`` copy every field into a
plain container, and ``pickle`` writes every slot, so any of them would hand
over a vendor key or a private key in clear.  A dataclass that carries a
secret therefore ends with one inert field::

    serialization_guard: SerializationGuard = field(
        default=SERIALIZATION_GUARD, init=False, repr=False, compare=False
    )

``asdict`` and ``astuple`` deep-copy every value they do not recognize, and
``copy.deepcopy`` and ``pickle`` both reduce it, so the guard's one refusal
stops all four, however deeply the dataclass is nested.  It is not an
``__init__`` parameter and takes no part in comparison, so construction,
equality and ``dataclasses.replace`` are unchanged.
"""

from __future__ import annotations

from typing import Final, NoReturn

_REFUSAL: Final[str] = "a secret-bearing record is never serialized"


class SerializationGuard:
    """An inert field value that refuses every copy into another form."""

    __slots__ = ()

    def __reduce__(self) -> NoReturn:
        """Refuse to be deep-copied or pickled, naming no field and no value.

        Raises:
            TypeError: Always.
        """
        raise TypeError(_REFUSAL)


SERIALIZATION_GUARD: Final[SerializationGuard] = SerializationGuard()
"""The one shared guard every secret-bearing dataclass ends with."""
