"""Merge policy for the model's praxis-potential verdict (#877, #2158).

:attr:`creek.models.Fragment.praxis_potential` is a judgment, and since #2158
the model is its only producer: the classification prompt's ``praxis`` section
(:data:`creek.classify.llm.prompts.CLASSIFICATION_PROMPT`), parsed by
:func:`creek.classify.llm.parsing._apply_praxis`. With no model the axis stays
at its default, ``none``, which is the absence of a verdict rather than a
keyword guess. Until #2158 a regex signal table here stamped ``explicit`` on
any body with a task checkbox or two first-person commitments, on every
classify pass and on ``creek process``, model or no model; epic #2155 removed
it ("I'd rather fail than pass on keywords and rules").

What is left is the one rule every writer of the axis keeps:

* :func:`escalate` merges two verdicts and never lowers one.

**Never lower a verdict.** A re-classify (or a model answering ``latent`` for a
fragment the operator marked ``explicit``) cannot quietly undo a judgment
already on record, so a pass is idempotent. ``latent`` is weaker than
``explicit`` too, so guarding against ``none`` alone would not be enough.

No vault, no I/O, no LLM: everything here is a pure function of two verdicts.
"""

from __future__ import annotations

from typing import Final

from creek.models import PraxisPotential

PRAXIS_POTENTIAL_KEY: Final[str] = "praxis_potential"
"""Frontmatter key carrying a fragment's :class:`~creek.models.PraxisPotential`."""


_RANK: Final[dict[PraxisPotential, int]] = {
    PraxisPotential.NONE: 0,
    PraxisPotential.LATENT: 1,
    PraxisPotential.EXPLICIT: 2,
}
"""Strength ordering for :func:`escalate` — higher wins a merge.

Deliberately a separate table from
:data:`creek.classify.privacy_pass._ESCALATION_RANK`, not a shared
"pick the bigger enum" helper: that one ranks a different enum on a
different question ("which of two candidate privacy labels is the
stronger claim?") and carries an ``unclassified`` sentinel that has to
sort *below* every real tier. ``PraxisPotential`` has no such sentinel —
``none`` is both the model's "no practice here" and the floor an unjudged
fragment sits at, and nothing ranks below it — so folding the two together
would mean explaining away a rank that does not exist here.
"""


def escalate(
    current: PraxisPotential,
    candidate: PraxisPotential,
) -> PraxisPotential:
    """Return the stronger of *current* and *candidate*.

    The merge is symmetric in its arguments by construction (each rank
    maps to exactly one verdict, so equal ranks mean equal verdicts).
    That matters: an asymmetric merge would let the *caller's* argument
    order decide whether an ``explicit`` fragment gets demoted back to
    ``none`` — the one direction this function exists to make impossible.

    Args:
        current: The verdict already recorded on the fragment.
        candidate: The verdict just derived.

    Returns:
        Whichever verdict ranks higher on ``none < latent < explicit``.
    """
    if _RANK[candidate] > _RANK[current]:
        return candidate
    return current
