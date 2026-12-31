"""The vault's ``04-Praxis`` pages, listed and read through a tier ceiling (#2183).

One admission rule for every surface that hands a praxis page to a caller:
``creek.praxis.read`` (:mod:`creek_mcp.tools.praxis_read`) and ``GET
/v1/praxis`` (:mod:`creek_mcp.httpapi.praxis`, #2184) both adapt this module
and neither re-implements it.

**What a page must be to be served.** A ``.md`` file directly inside
``04-Praxis/Daily``, ``04-Praxis/Seasonal`` or ``04-Praxis/Situational``, not a
symlink, inside the real vault, at most :data:`MAX_PAGE_BYTES` long, whose
front matter parses, is ``type: praxis``, carries a non-blank ``id`` and a
``praxis_type``/``status`` on the model vocabulary, and lists the fragments it
was derived from (:func:`creek_mcp.compiled_pages.praxis_page_from_meta`, the
one praxis-page parser). Anything else is opaque and withheld.

**Admission: the page's own stamp and its whole provenance.** A page is
admitted only when its own ``privacy_tier`` stamp, read fail-closed
(:func:`creek.generate.state_tiers.stamped_content_tier`: missing or unknown
ranks intimate), **and** every ``derived_from`` fragment, resolved on disk and
read fail-closed (:func:`creek_mcp.compiled_pages.provenance_admitted`), sit
within the caller's ceiling. That is :func:`admit_praxis_page`, the one gate.
A page that fails it is indistinguishable from a page that does not exist.

**Derivation is reported, never inferred upward.** ``potential`` is ``model``
only when the page carries the writer's exact ``derived_by: model`` stamp
(:data:`creek.classify.praxis_writer.PRAXIS_DERIVED_BY_MODEL`); an unstamped
page (written before #2183, or by hand) and any other value is ``keyword``.
``cadence`` is ``model`` only on top of that stamp, and only while the page
still sits in the folder the model's type files it under: a page the owner
moved, or retyped off the model's vocabulary, no longer has the model's
cadence.

**What comes back.** The page's own fields and body, and each source's id and
title. Never a tier, never provenance beyond the admitted ids and titles. A page
from before #2549, whose body is only a sentence made from its own header, is
read as it would be written today: its source's first words, and a link
(:mod:`creek_mcp.praxis_words`). The file is never touched.

**What it costs.** Only the pages' own source fragments are looked up, never the
whole index, so a listing's cost follows its pages (adepthood#4209).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final

import frontmatter

from creek.classify.llm.parsing import MODEL_PRAXIS_TYPES
from creek.classify.praxis_writer import PRAXIS_DERIVED_BY_MODEL
from creek.generate.state_tiers import stamped_content_tier
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS
from creek.vault.writer import PRAXIS_DERIVED_BY_KEY, praxis_subfolder
from creek_mcp.api.models import PRAXIS_MAX_LISTED, PraxisDerivationSource
from creek_mcp.compiled_pages import (
    bounded_excerpt,
    page_excerpt,
    praxis_page_from_meta,
    provenance_admitted,
    sources_corpus,
)
from creek_mcp.praxis_words import says_nothing, words_of_sources
from creek_mcp.tier_ceiling import tier_allowed

if TYPE_CHECKING:
    from collections.abc import Mapping

    from creek_mcp.compiled_pages import CompiledCorpus
    from creek_mcp.tier_ceiling import TierCeiling

PRAXIS_ROOT: Final[str] = "04-Praxis"
"""The vault folder praxis pages live in."""

CADENCES: Final[tuple[str, ...]] = ("Daily", "Seasonal", "Situational")
"""The served subfolders, in listing order."""

MAX_LISTED: Final[int] = PRAXIS_MAX_LISTED
"""Most pages one listing returns: the published wire bound."""

MAX_PAGE_BYTES: Final[int] = 200_000
"""Largest page file read at all; a bigger one is opaque."""

MAX_PATH_CHARS: Final[int] = 512
"""Longest vault-relative path accepted."""

DERIVED_MODEL: Final[str] = PraxisDerivationSource.MODEL.value
"""Derivation value: the model made this judgment."""

DERIVED_KEYWORD: Final[str] = PraxisDerivationSource.KEYWORD.value
"""Derivation value: anything not provably the model's."""


@dataclass(frozen=True)
class PraxisSource:
    """One admitted source fragment of a page.

    Attributes:
        id: The fragment id.
        title: The fragment's title.
        origin_key: The fragment's recorded ``source.origin_key``, or
            ``None``. Never served: ``/v1`` reads it to tell whether the
            source is the caller's own journal entry (#2184).
    """

    id: str
    title: str
    origin_key: str | None = None


@dataclass(frozen=True)
class PraxisDerivation:
    """How a page's two judgments were made.

    Attributes:
        potential: ``model`` or ``keyword``: who judged the source a practice.
        cadence: ``model`` or ``keyword``: who chose its folder.
    """

    potential: str
    cadence: str

    @property
    def keyword(self) -> bool:
        """Whether either judgment is not provably the model's."""
        return DERIVED_KEYWORD in {self.potential, self.cadence}


@dataclass(frozen=True)
class AdmittedPraxis:
    """One praxis page the caller's ceiling admits.

    Attributes:
        path: Vault-relative POSIX path.
        praxis_id: The page's frontmatter ``id``.
        cadence: Its folder: ``Daily``, ``Seasonal`` or ``Situational``.
        praxis_type: Its ``praxis_type``.
        status: Its lifecycle ``status``.
        title: Its title.
        excerpt: Its opening prose, bounded.
        sources: Its source fragments, in ``derived_from`` order.
        derivation: How it was derived.
        body: The page body without frontmatter.
    """

    path: str
    praxis_id: str
    cadence: str
    praxis_type: str
    status: str
    title: str
    excerpt: str
    sources: tuple[PraxisSource, ...]
    derivation: PraxisDerivation
    body: str


@dataclass(frozen=True)
class PageFile:
    """A confined page file and its raw text.

    Attributes:
        path: Vault-relative POSIX path.
        cadence: The cadence folder it sits directly in.
        text: The whole file.
    """

    path: str
    cadence: str
    text: str


def well_formed_path(path: str) -> bool:
    """Return whether *path* names a page file directly in a cadence folder.

    Args:
        path: A caller-supplied vault-relative path.

    Returns:
        ``True`` for a short, relative, POSIX
        ``04-Praxis/{Daily|Seasonal|Situational}/<name>.md`` with no ``..``,
        no backslash and no leading-dot name.
    """
    if not path or len(path) > MAX_PATH_CHARS or "\\" in path:
        return False
    pure = PurePosixPath(path)
    return (
        not pure.is_absolute()
        and len(pure.parts) == 3
        and pure.parts[0] == PRAXIS_ROOT
        and pure.parts[1] in CADENCES
        and pure.suffix == ".md"
        and ".." not in pure.parts
        and not pure.name.startswith(".")
    )


def list_admitted(vault_path: Path, ceiling: TierCeiling) -> list[AdmittedPraxis]:
    """Return every admitted page, by cadence then title, at most :data:`MAX_LISTED`.

    Args:
        vault_path: Vault root.
        ceiling: The caller's ceiling.

    Returns:
        The admitted pages; anything not admitted is silently omitted.
    """
    files = [
        page for cadence in CADENCES for page in _cadence_files(vault_path, cadence)
    ]
    if not files:
        return []
    admitted = _admitted(vault_path, files, ceiling)
    admitted.sort(
        key=lambda page: (CADENCES.index(page.cadence), page.title, page.path)
    )
    return _worded(vault_path, admitted[:MAX_LISTED])


def read_admitted_path(
    vault_path: Path, path: str, ceiling: TierCeiling
) -> AdmittedPraxis | None:
    """Return the admitted page at *path*, or ``None``.

    Args:
        vault_path: Vault root.
        path: A path :func:`well_formed_path` accepts.
        ceiling: The caller's ceiling.

    Returns:
        The page, or ``None`` when it is missing, symlinked, opaque or above
        the ceiling — one answer for all four, so a path is no oracle.
    """
    if not well_formed_path(path):
        return None
    _root, cadence, name = PurePosixPath(path).parts
    file = _confined(vault_path, cadence, name)
    if file is None:
        return None
    return _only(_worded(vault_path, _admitted(vault_path, [file], ceiling)))


def read_admitted_id(
    vault_path: Path, praxis_id: str, ceiling: TierCeiling
) -> AdmittedPraxis | None:
    """Return the admitted page whose frontmatter ``id`` is *praxis_id*, or ``None``.

    Args:
        vault_path: Vault root.
        praxis_id: A page id, e.g. ``praxis-<fragment id>``.
        ceiling: The caller's ceiling.

    Returns:
        The page, or ``None`` when no confined page carries the id, when two
        do (an ambiguous id authorizes neither), or when the one that does is
        opaque or above the ceiling.
    """
    matches = [
        file
        for cadence in CADENCES
        for file in _cadence_files(vault_path, cadence)
        if _page_id(file.text) == praxis_id
    ]
    if len(matches) != 1:
        return None
    return _only(_worded(vault_path, _admitted(vault_path, matches, ceiling)))


def _only(pages: list[AdmittedPraxis]) -> AdmittedPraxis | None:
    """Return the one page of *pages*, or ``None`` when it was not admitted."""
    return pages[0] if pages else None


def _admitted(
    vault_path: Path, files: list[PageFile], ceiling: TierCeiling
) -> list[AdmittedPraxis]:
    """Return the pages of *files* the ceiling admits, looking up only their sources."""
    sources = {source for file in files for source in _sources_of(file)}
    corpus = sources_corpus(vault_path, sources)
    pages = (admit_praxis_page(file, corpus, ceiling) for file in files)
    return [page for page in pages if page is not None]


def _sources_of(file: PageFile) -> tuple[str, ...]:
    """Return the fragment ids a page file says it was derived from, or none."""
    try:
        meta = frontmatter.loads(file.text).metadata
    except FRONTMATTER_LOAD_ERRORS:
        return ()
    page = praxis_page_from_meta(meta, "")
    return () if page is None else page.derived_from


def _worded(vault_path: Path, pages: list[AdmittedPraxis]) -> list[AdmittedPraxis]:
    """Return *pages*, each older one that says nothing read in its source's words."""
    silent = {page.sources[0].id for page in pages if says_nothing(page.body)}
    words = words_of_sources(vault_path, silent)
    return [
        replace(
            page,
            body=words[page.sources[0].id].strip(),
            excerpt=bounded_excerpt(words[page.sources[0].id]),
        )
        if says_nothing(page.body) and page.sources[0].id in words
        else page
        for page in pages
    ]


def admit_praxis_page(
    file: PageFile, corpus: CompiledCorpus, ceiling: TierCeiling
) -> AdmittedPraxis | None:
    """Admit one page file, or return ``None``: the one praxis-page gate.

    Args:
        file: A confined page file.
        corpus: The unfiltered corpus walk (tiers and titles by id).
        ceiling: The caller's ceiling.

    Returns:
        The page when its own stamp and every source fragment are admitted
        under *ceiling* and the page is well-formed; ``None`` otherwise.
    """
    if not tier_allowed(stamped_content_tier(file.text), ceiling):
        return None
    try:
        post = frontmatter.loads(file.text)
    except FRONTMATTER_LOAD_ERRORS:
        return None
    meta = post.metadata
    page = praxis_page_from_meta(meta, page_excerpt(file.text))
    praxis_id = meta.get("id")
    if page is None or not isinstance(praxis_id, str) or not praxis_id.strip():
        return None
    if not provenance_admitted(page.derived_from, corpus, ceiling):
        return None
    return AdmittedPraxis(
        path=file.path,
        praxis_id=praxis_id.strip(),
        cadence=file.cadence,
        praxis_type=page.praxis_type,
        status=page.status,
        title=page.title,
        excerpt=page.excerpt,
        sources=tuple(
            PraxisSource(
                id=source,
                title=corpus.title_by_id.get(source, ""),
                origin_key=corpus.origin_by_id.get(source),
            )
            for source in page.derived_from
        ),
        derivation=_derivation(meta, file.cadence, page.praxis_type),
        body=post.content.strip(),
    )


def _derivation(
    meta: Mapping[str, object], cadence: str, praxis_type: str
) -> PraxisDerivation:
    """Report how a page was derived, never claiming more than its stamp proves.

    Args:
        meta: The page's front matter.
        cadence: The folder it sits in.
        praxis_type: Its ``praxis_type``.

    Returns:
        ``model`` for the verdict only on the writer's exact stamp, and for the
        cadence only when the page also still sits where the model's type
        files it.
    """
    stamped = meta.get(PRAXIS_DERIVED_BY_KEY) == PRAXIS_DERIVED_BY_MODEL
    model_cadence = (
        stamped
        and praxis_type in MODEL_PRAXIS_TYPES
        and praxis_subfolder(praxis_type) == cadence
    )
    return PraxisDerivation(
        potential=DERIVED_MODEL if stamped else DERIVED_KEYWORD,
        cadence=DERIVED_MODEL if model_cadence else DERIVED_KEYWORD,
    )


def _page_id(text: str) -> str | None:
    """Return a page's stripped frontmatter ``id``, or ``None``."""
    try:
        value = frontmatter.loads(text).metadata.get("id")
    except FRONTMATTER_LOAD_ERRORS:
        return None
    return value.strip() if isinstance(value, str) else None


def _folder(vault_path: Path, cadence: str) -> Path:
    """Return a cadence folder as it sits under the resolved vault root."""
    return vault_path.resolve() / PRAXIS_ROOT / cadence


def _cadence_files(vault_path: Path, cadence: str) -> list[PageFile]:
    """Return every confined page file directly in one cadence folder."""
    folder = _folder(vault_path, cadence)
    if folder.is_symlink() or not folder.is_dir():
        return []
    names = sorted(
        entry.name
        for entry in folder.iterdir()
        if entry.suffix == ".md" and not entry.name.startswith(".")
    )
    files = (_confined(vault_path, cadence, name) for name in names)
    return [file for file in files if file is not None]


def _confined(vault_path: Path, cadence: str, name: str) -> PageFile | None:
    """Return the real page file *name* in *cadence*'s folder, or ``None``.

    ``None`` covers a missing file, a symlinked file, a symlinked folder
    (the file's resolved parent must be the folder as it sits under the
    resolved vault root), a file over :data:`MAX_PAGE_BYTES` and one that is
    not UTF-8.
    """
    folder = _folder(vault_path, cadence)
    target = folder / name
    if target.is_symlink() or not target.is_file():
        return None
    if target.resolve().parent != folder:
        return None
    if target.stat().st_size > MAX_PAGE_BYTES:
        return None
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return PageFile(path=f"{PRAXIS_ROOT}/{cadence}/{name}", cadence=cadence, text=text)
