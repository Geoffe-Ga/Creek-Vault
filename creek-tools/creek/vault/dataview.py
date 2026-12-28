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


def notes_naming_this_page(field: str) -> str:
    """Return a section listing the notes whose *field* links the page it is on.

    A live list rather than a written one: a group gains and loses notes
    without its page being rewritten, and an erased note leaves nothing here.

    Args:
        field: The fragment's frontmatter key, ``threads`` or ``eddies``.

    Returns:
        The heading, the plugin's name and the query.
    """
    return (
        f"## Notes\n\n{DATAVIEW_NOTE}\n\n```dataview\n"
        "LIST\n"
        f'WHERE type = "fragment" AND contains({field}, this.file.link)\n'
        "SORT created ASC\n```\n"
    )


__all__ = ["DATAVIEW_NOTE", "notes_naming_this_page"]
