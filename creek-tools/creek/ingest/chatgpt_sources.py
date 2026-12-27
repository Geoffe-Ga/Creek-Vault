"""The sources that a ChatGPT answer cites, found by their ids (#2522).

A citation holds ids such as ``turn0search1``. An export spells the same id in
three fields, ``turn_index``, ``ref_type`` and ``ref_index``, on each source it
lists for the message. Not every export repeats the citation itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Iterator

NOT_FOUND: Final = "source not found in the export"
"""What a note says where a citation points at nothing the export lists."""


@dataclass(frozen=True)
class Sources:
    """What stands for a message's citations.

    Attributes:
        together: The Markdown for a whole citation, by all the ids it holds.
        alone: The links to what one id points at.
    """

    together: dict[frozenset[str], str] = field(default_factory=dict)
    alone: dict[str, str] = field(default_factory=dict)

    def cited(self, ids: list[str]) -> str:
        """Return the Markdown for a citation.

        Args:
            ids: The ids it holds.

        Returns:
            The export's own words where one entry covers the same ids, or a
            link to each source that has one. An id without any is said to be
            missing, once.
        """
        whole = self.together.get(frozenset(ids))
        if whole:
            return whole
        links = dict.fromkeys(self.alone.get(one, NOT_FOUND) for one in ids)
        return f"({', '.join(sorted(links, key=NOT_FOUND.__eq__))})"

    def missing(self, ids: list[str]) -> int:
        """Count the ids in a citation that the export lists no source for."""
        if frozenset(ids) in self.together:
            return 0
        return sum(one not in self.alone for one in ids)


def sources_of(metadata: object) -> Sources:
    """Return the sources that a message's ``metadata`` lists.

    Args:
        metadata: The message's ``metadata``, of any shape.

    Returns:
        Its sources by id. Empty when it lists none.
    """
    found = Sources()
    references = [*_dicts_in(metadata, "content_references")]
    for reference in references:
        for item in _items_of(reference):
            _keep(found.alone, _ids_of(item), _link_to(item))
    for group in _dicts_in(metadata, "search_result_groups"):
        for entry in _dicts_in(group, "entries"):
            _keep(found.alone, _ids_of(entry), _link_to(entry))
    for reference in references:
        _add_whole(found, reference)
    return found


def _add_whole(found: Sources, reference: dict[str, Any]) -> None:
    """Keep what one reference says for all of its ids together."""
    items = _items_of(reference)
    ids = [*_ids_of(reference), *(one for item in items for one in _ids_of(item))]
    said = reference.get("alt")
    words = said.strip() if isinstance(said, str) else ""
    if ids and words:
        found.together.setdefault(frozenset(ids), words)
    links = words.removeprefix("(").removesuffix(")") if words.startswith("([") else ""
    _keep(found.alone, ids, links or ", ".join(filter(None, map(_link_to, items))))


def _items_of(reference: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the pages that a reference lists."""
    return [
        *_dicts_in(reference, "items"),
        *_dicts_in(reference, "fallback_items"),
    ]


def _keep(links: dict[str, str], ids: list[str], link: str) -> None:
    """Keep *link* for each of *ids* that has none yet."""
    for one in ids if link else []:
        links.setdefault(one, link)


def _link_to(page: dict[str, Any]) -> str:
    """Return a Markdown link to *page*, or nothing when it has no address."""
    title, url = page.get("title"), page.get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return ""
    name = " ".join(title.split()) if isinstance(title, str) else ""
    name = name.replace("[", "(").replace("]", ")")
    return f"[{name}]({url})" if name else f"<{url}>"


def _ids_of(source: dict[str, Any]) -> list[str]:
    """Return a source's ids, spelled the way a citation spells them."""
    listed = [*_dicts_in(source, "refs")]
    if isinstance(source.get("ref_id"), dict):
        listed.append(source["ref_id"])
    parts = ("turn_index", "ref_type", "ref_index")
    return [
        "turn" + "".join(str(one[part]) for part in parts)
        for one in listed
        if all(part in one for part in parts)
    ]


def _dicts_in(holder: object, name: str) -> Iterator[dict[str, Any]]:
    """Yield the dictionaries in the list that *holder* keeps under *name*."""
    listed = holder.get(name) if isinstance(holder, dict) else None
    for one in listed if isinstance(listed, list) else []:
        if isinstance(one, dict):
            yield one


__all__ = ["NOT_FOUND", "Sources", "sources_of"]
