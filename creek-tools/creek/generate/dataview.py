"""What a page says about the Obsidian plugin its lists need.

A Dataview block is a live list where that plugin is on, and a few lines of code
where it isn't. Obsidian doesn't come with it, so a page that holds one says so.
"""

from __future__ import annotations

from typing import Final

DATAVIEW_NOTE: Final[str] = (
    "> The lists on this page need Obsidian's free Dataview plugin. Turn it on "
    "under Settings, Community plugins, Browse."
)
"""A line for the top of every page with a ``dataview`` block."""

__all__ = ["DATAVIEW_NOTE"]
