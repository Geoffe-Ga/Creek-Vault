"""The ``derived_by`` provenance stamp on notes a model wrote (#2163).

Epic #2155 replaced every keyword and heuristic stand-in for a judgment with
a model. The owner-triggered reset (:mod:`creek.vault.stand_in_reset`) has to
tell a note the model wrote from one a deleted stand-in wrote, and it never
guesses: a note it cannot place is listed, not removed. Writers whose output
looked the same before and after the switch therefore stamp what they write
with ``derived_by: model``. The ``04-Praxis`` writer has stamped the same key
since #2183 (:data:`creek.vault.writer.PRAXIS_DERIVED_BY_KEY`).
"""

from __future__ import annotations

from typing import Final

DERIVED_BY_KEY: Final[str] = "derived_by"
"""Frontmatter key naming what derived a generated note."""

DERIVED_BY_MODEL: Final[str] = "model"
"""The ``derived_by`` value on a note whose judgment was a model's."""
