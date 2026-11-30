"""The merge policy for the model's praxis-potential verdict (#877, #2158).

Since #2158 the model is the only producer of ``praxis_potential``; the
regex signal table (``detect``) and its stamping pass (``apply_praxis``) were
deleted with epic #2155, and their tests with them: they pinned only how a
keyword heuristic scored bodies, behaviour that no longer exists. What stays
is :func:`escalate`, the rule every merge of the model's answer goes through:
a verdict is never lowered.

No vault, no I/O, no LLM: every case here is a direct call.
"""

from __future__ import annotations

import pytest

from creek.classify.praxis_pass import PRAXIS_POTENTIAL_KEY, escalate
from creek.models import Fragment, PraxisPotential


def test_the_signal_table_is_gone() -> None:
    """No keyword stand-in for the model's judgment is left in the module."""
    import creek.classify.praxis_pass as module

    for name in ("detect", "apply_praxis", "_PRAXIS_SIGNALS", "_EXPLICIT_AT"):
        assert not hasattr(module, name), name


def test_praxis_potential_key_names_a_real_fragment_field() -> None:
    """The exported key must match the field the writers serialise.

    Every consumer reads ``praxis_potential`` off frontmatter. A typo'd
    constant would stamp a *new* key and leave the real field at its
    default, reproducing the #877 bug while looking fixed.
    """
    assert PRAXIS_POTENTIAL_KEY == "praxis_potential"
    assert PRAXIS_POTENTIAL_KEY in Fragment.model_fields


class TestEscalate:
    """``escalate`` returns the higher of two verdicts — the full matrix."""

    @pytest.mark.parametrize(
        ("current", "candidate", "expected"),
        [
            (PraxisPotential.NONE, PraxisPotential.NONE, PraxisPotential.NONE),
            (PraxisPotential.NONE, PraxisPotential.LATENT, PraxisPotential.LATENT),
            (PraxisPotential.NONE, PraxisPotential.EXPLICIT, PraxisPotential.EXPLICIT),
            (PraxisPotential.LATENT, PraxisPotential.NONE, PraxisPotential.LATENT),
            (PraxisPotential.LATENT, PraxisPotential.LATENT, PraxisPotential.LATENT),
            (
                PraxisPotential.LATENT,
                PraxisPotential.EXPLICIT,
                PraxisPotential.EXPLICIT,
            ),
            (PraxisPotential.EXPLICIT, PraxisPotential.NONE, PraxisPotential.EXPLICIT),
            (
                PraxisPotential.EXPLICIT,
                PraxisPotential.LATENT,
                PraxisPotential.EXPLICIT,
            ),
            (
                PraxisPotential.EXPLICIT,
                PraxisPotential.EXPLICIT,
                PraxisPotential.EXPLICIT,
            ),
        ],
    )
    def test_escalate_matrix(
        self,
        current: PraxisPotential,
        candidate: PraxisPotential,
        expected: PraxisPotential,
    ) -> None:
        """none < latent < explicit; the winner is always the higher side."""
        assert escalate(current, candidate) is expected

    def test_escalate_is_symmetric_in_its_arguments(self) -> None:
        """Argument order cannot decide whether a verdict is lowered.

        A non-symmetric merge would let the caller's argument order
        silently demote an ``explicit`` fragment back to ``none`` — the
        one direction :func:`escalate` exists to make impossible.
        """
        ladder = (
            PraxisPotential.NONE,
            PraxisPotential.LATENT,
            PraxisPotential.EXPLICIT,
        )
        for left in ladder:
            for right in ladder:
                assert escalate(left, right) is escalate(right, left)
