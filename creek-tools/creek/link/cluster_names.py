"""Model-named eddies and threads, within the privacy-tier ceiling (#2159).

A cluster's name is a semantic judgment, so only a model makes it (epic
#2155: "I'd rather fail than pass on keywords and rules"). The TF-IDF over
member titles that used to name every eddy and thread is deleted; this module
is what replaced it.

How a cluster is named
----------------------

:class:`ClusterNamer` holds the *routes* this pass may use, each a built
provider plus the ``LLMConfig.provider`` string the privacy gate reads. For
one cluster it picks the route that may see the most members — asking
:func:`~creek.classify.llm.router.refuses_off_device` of **each member's own
tier**, the same chokepoint the embedder and the classifier ask — and sends
that route excerpts of those members only. An INTIMATE member never reaches a
provider that is not intimate-eligible: a cluster with INTIMATE members is
named by the vault's local route when it has one, else from its non-intimate
members alone, else not at all.

A cluster no route may see, or one whose call failed or came back unusable,
gets :func:`placeholder_title` — the structural label from
:func:`creek.link.naming.structural_label` plus its cluster id, unique across
runs — and the :data:`NEEDS_NAME_TAG` tag. Membership is still written: the
clustering is the embedding model's work and stands on its own; only the name
step refused, and the pass reports it as ``names_pending``.

Stability
---------

A page already on disk for the same cluster id keeps its title, and the model
is not asked again: membership is what the id hashes, and a name that moved on
every run would strand the ``[[wiki-links]]`` members already carry. Only a
page still tagged :data:`NEEDS_NAME_TAG` is named again; when a model names
it, the placeholder page is removed so the named one replaces it, and
:func:`rename_member_links` moves the members' links across.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol

import frontmatter

from creek._containment import vault_markdown
from creek.classify.llm.pool_boundary import declared_pool_request
from creek.classify.llm.providers import (
    PROVIDER_CALL_FAILURES,
    RequestKeyRejectedError,
    build_provider,
)
from creek.classify.llm.router import (
    NON_INTIMATE_ROUTE,
    IntimateRoutingError,
    refuses_off_device,
)
from creek.classify.privacy_filter import max_source_tier, tier_sensitivity
from creek.link import naming
from creek.models import PrivacyTier
from creek.vault.links import extract_wikilinks, link_safe_name
from creek.vault.page_digest import DIGEST_KEY, is_untouched
from creek.vault.reader import FRONTMATTER_LOAD_ERRORS
from creek.vault.tier_reading import DEFAULT_TIER

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
    from contextlib import AbstractContextManager
    from pathlib import Path

    from creek.classify.llm.base import LLMProvider
    from creek.classify.llm.pool_boundary import PoolRequestScope
    from creek.config import CreekConfig, LLMConfig
    from creek.models import Fragment

logger = logging.getLogger(__name__)

NEEDS_NAME_TAG: Final[str] = "needs-name"
"""Tag on an eddy or thread page whose title is a structural placeholder.

Written when no model could name the cluster; a later pass with a model
names the page and drops the tag.
"""

NAMING_STAGE: Final[str] = "classification"
"""The routing stage a cluster name is asked of.

Naming is a judgment over vault content, as classification is, so it rides the
route the operator configured (and, on a managed vault, pinned) for reading
that content rather than the writing stage.
"""

MAX_NAMING_MEMBERS: Final[int] = 8
"""Members whose excerpts one naming prompt carries, in chronological order."""

MAX_EXCERPT_CHARS: Final[int] = 600
"""Characters of one member's body a naming prompt carries."""

MAX_NAME_CHARS: Final[int] = 60
"""Longest name kept; a longer answer is cut at a word boundary."""

NAME_MAX_TOKENS: Final[int] = 32
"""Completion ceiling for one naming call: a few words, never prose."""

NAMING_PROMPT: Final[str] = (
    "You name a cluster of notes from one person's private knowledge vault.\n"
    "A linker grouped the {count} notes below into one {kind} because their "
    "meaning is close. Answer with a short name for what they share: two to "
    "six words, title case, no quotes, no trailing punctuation, and nothing "
    "else.\n\n{excerpts}"
)
"""The naming prompt; ``{kind}`` is ``eddy`` or ``thread``."""

_EDDIES_DIR: Final[str] = "03-Eddies"
_THREADS_DIR: Final[str] = "02-Threads"
_DECORATION: Final[str] = "\"'`*_#>-:.!?;, "
"""Quotes, markdown and punctuation a model wraps a name in; stripped."""


@dataclass(frozen=True)
class NamingRoute:
    """One provider a naming pass may call.

    Attributes:
        provider: The built provider.
        provider_name: Its ``LLMConfig.provider`` string, which the privacy
            gate reads to decide which members it may be shown.
    """

    provider: LLMProvider
    provider_name: str

    def admits(self, fragment: Fragment) -> bool:
        """Return whether this route may be shown *fragment*.

        Args:
            fragment: A cluster member.

        Returns:
            ``False`` for a member the chokepoint refuses this provider.
        """
        return self.admits_tier(fragment.privacy_tier)

    def admits_tier(self, tier: object) -> bool:
        """Return whether this route may be shown content of *tier*.

        The tier-only form of :meth:`admits`, for a prompt that carries text
        which is not one fragment, such as a drafted body (#2250).

        Args:
            tier: The content's privacy tier, as a member, its value, or
                anything; a value naming no tier fails closed.

        Returns:
            ``False`` for content the chokepoint refuses this provider.
        """
        return not refuses_off_device(tier, self.provider_name)

    def saying(
        self, tiers: Iterable[PrivacyTier]
    ) -> AbstractContextManager[PoolRequestScope]:
        """Say how private one call's text is, for the block that makes it.

        The shared pool refuses a call that doesn't say (#2644); every other
        provider ignores it. An ``intimate`` tier, one nobody can read, or none
        at all is never said, so the pool would refuse that call as well. Such
        a note is kept out before that, by :meth:`admits`.

        Args:
            tiers: The tier of each note whose words the call carries.

        Returns:
            The block's declaration: the strictest of *tiers*, where a note
            with no level counts as ``personal`` (ADR-0021).
        """
        strictest = max_source_tier(tiers)
        return declared_pool_request(
            DEFAULT_TIER if strictest == PrivacyTier.UNCLASSIFIED else strictest
        )


class _NamedModel(Protocol):
    """An eddy or thread as the naming step sees it."""

    id: str
    title: str
    tags: list[str]


@dataclass
class ClusterNamer:
    """Names clusters with the first route that may see the most members.

    Routes are resolved on first use, not at construction: building a
    provider can probe a local endpoint, and a pass that detects no cluster
    should not pay for that.

    Attributes:
        resolve_routes: Returns the routes this pass may use, in preference
            order. An empty answer means no model is available and every
            name is refused.
        bodies: Reads one member's body by fragment id, ``""`` when there is
            none; called only for the members a prompt shows (#2201), so a
            pass never holds every body at once.
    """

    resolve_routes: Callable[[], tuple[NamingRoute, ...]]
    bodies: Callable[[str], str] = field(default=lambda _fragment_id: "")
    _routes: tuple[NamingRoute, ...] | None = field(
        default=None, init=False, repr=False
    )

    @classmethod
    def of(cls, *routes: NamingRoute) -> ClusterNamer:
        """Return a namer over fixed, already-built *routes*.

        Args:
            *routes: The routes, in preference order.

        Returns:
            The namer.
        """
        return cls(resolve_routes=lambda: routes)

    @property
    def routes(self) -> tuple[NamingRoute, ...]:
        """The routes this pass may use, resolved once."""
        if self._routes is None:
            self._routes = self.resolve_routes()
        return self._routes

    @property
    def available(self) -> bool:
        """Whether any route may be asked at all."""
        return bool(self.routes)

    def with_bodies(self, bodies: Callable[[str], str]) -> ClusterNamer:
        """Return this namer reading member bodies through *bodies*.

        Args:
            bodies: Reader of one member's body by fragment id.

        Returns:
            A namer resolving the same routes, once.
        """
        return ClusterNamer(resolve_routes=lambda: self.routes, bodies=bodies)

    def name(self, members: Sequence[Fragment], *, kind: str) -> str | None:
        """Ask a model for *members*' cluster name, or refuse with ``None``.

        Args:
            members: The cluster's members, chronologically ordered.
            kind: ``"eddy"`` or ``"thread"``, named in the prompt.

        Returns:
            A wiki-link-safe name, or ``None`` when no route may see any
            member, the call failed, or the answer was unusable.

        Raises:
            RequestKeyRejectedError: When the writer's relayed key was
                refused by its vendor; every later call would be too.
        """
        chosen = self._route_for(members)
        if chosen is None:
            return None
        route, admitted = chosen
        shown = admitted[:MAX_NAMING_MEMBERS]
        prompt = self._prompt(shown, kind)
        try:
            with route.saying(member.privacy_tier for member in shown):
                completion = route.provider.complete(prompt, max_tokens=NAME_MAX_TOKENS)
        except RequestKeyRejectedError:
            raise
        except PROVIDER_CALL_FAILURES as exc:
            # The type only: a provider's message can carry a URL or request.
            logger.warning("Naming a %s failed: %s", kind, type(exc).__name__)
            return None
        return parse_name(completion.text)

    def _route_for(
        self, members: Sequence[Fragment]
    ) -> tuple[NamingRoute, list[Fragment]] | None:
        """Pick the route that may see the most members, first one on a tie.

        Args:
            members: The cluster's members.

        Returns:
            The route and the members it may see, or ``None`` when no route
            may see any of them.
        """
        best: tuple[NamingRoute, list[Fragment]] | None = None
        for route in self.routes:
            shown = [member for member in members if route.admits(member)]
            if shown and (best is None or len(shown) > len(best[1])):
                best = (route, shown)
        return best

    def _prompt(self, shown: Sequence[Fragment], kind: str) -> str:
        """Build the naming prompt from the members it shows.

        Args:
            shown: The members, each one the chosen route admits.
            kind: ``"eddy"`` or ``"thread"``.

        Returns:
            The formatted prompt.
        """
        excerpts = []
        for index, member in enumerate(shown, start=1):
            body = " ".join(self.bodies(member.id).split())
            excerpts.append(
                f"Note {index}: {member.title}\n{body[:MAX_EXCERPT_CHARS]}".rstrip()
            )
        return NAMING_PROMPT.format(
            count=len(excerpts), kind=kind, excerpts="\n\n".join(excerpts)
        )


def parse_name(text: str) -> str | None:
    """Return the usable name in a model's answer, or ``None``.

    The first non-empty line, stripped of quotes and markdown decoration,
    made wiki-link safe and cut at a word boundary to
    :data:`MAX_NAME_CHARS`.

    Args:
        text: The completion text.

    Returns:
        The name, or ``None`` for an answer with no usable line.
    """
    line = next((row for row in text.splitlines() if row.strip()), "")
    name = naming.wiki_safe(line.strip(_DECORATION)).strip(_DECORATION)
    if len(name) > MAX_NAME_CHARS:
        name = name[:MAX_NAME_CHARS].rsplit(" ", 1)[0].strip(_DECORATION)
    return name or None


def cluster_namer_from_config(
    config: CreekConfig,
    *,
    admit: Callable[[LLMProvider], bool] | None = None,
    leading: Sequence[NamingRoute] = (),
) -> ClusterNamer:
    """Build the namer a link pass uses from the vault's model routing.

    The routes are :func:`stage_routes` for :data:`NAMING_STAGE`, resolved on
    first use; a vault with no reachable model gets a namer that refuses every
    name.

    Args:
        config: The vault's own configuration.
        admit: An extra test a built provider must pass, or ``None``. The
            MCP surface passes the model pin here.
        leading: Routes to prefer over the configured ones — the writer's
            relayed key on ``/v1``.

    Returns:
        The namer; its routes, possibly none, are resolved on first use.
    """
    return ClusterNamer(
        resolve_routes=lambda: stage_routes(
            config, stage=NAMING_STAGE, admit=admit, leading=leading
        )
    )


def stage_routes(
    config: CreekConfig,
    *,
    stage: str,
    admit: Callable[[LLMProvider], bool] | None = None,
    leading: Sequence[NamingRoute] = (),
) -> tuple[NamingRoute, ...]:
    """Build the routes a judgment over vault content may call for *stage*.

    Two routes are resolved: the one non-intimate content takes, and the one
    INTIMATE content takes (the router redirects gated content to the vault's
    local ``default``, or refuses). A route whose provider cannot be built — a
    cloud key or the consent variable missing, an unknown provider — or
    reports itself unavailable is left out. Cluster naming (#2159) and the
    voice judgment (#2161) both resolve their routes here.

    Args:
        config: The vault's own configuration.
        stage: The routing stage asked, e.g. :data:`NAMING_STAGE`.
        admit: An extra test a built provider must pass, or ``None``.
        leading: Routes to prefer over the configured ones.

    Returns:
        The leading routes, then the usable configured ones; possibly none.
    """
    configs: list[LLMConfig] = [config.model_router.resolve(stage, NON_INTIMATE_ROUTE)]
    try:
        configs.append(config.model_router.resolve(stage, PrivacyTier.INTIMATE))
    except IntimateRoutingError:
        logger.debug("No local %s route for intimate content", stage)
    routes = list(leading)
    distinct = [cfg for i, cfg in enumerate(configs) if cfg not in configs[:i]]
    for cfg in distinct:
        route = _configured_route(cfg, admit)
        if route is not None:
            routes.append(route)
    return tuple(routes)


def _configured_route(
    cfg: LLMConfig, admit: Callable[[LLMProvider], bool] | None
) -> NamingRoute | None:
    """Build one configured route, or ``None`` when it cannot serve.

    Args:
        cfg: The resolved stage config.
        admit: The extra test, or ``None``.

    Returns:
        The route, or ``None``.
    """
    try:
        provider = build_provider(cfg)
    except (RuntimeError, ValueError) as exc:
        logger.info("Model route %s unavailable: %s", cfg.provider, type(exc).__name__)
        return None
    if not provider.available or (admit is not None and not admit(provider)):
        logger.info("Model route %s unavailable", cfg.provider)
        return None
    return NamingRoute(provider=provider, provider_name=cfg.provider)


@dataclass(frozen=True)
class ExistingPage:
    """An eddy or thread page already on disk.

    Attributes:
        path: The page file.
        title: Its ``title``.
        needs_name: Whether it carries :data:`NEEDS_NAME_TAG`.
        generated: Whether it carries the digest the vault writer stamps on
            the pages a link pass writes (#1381).
    """

    path: Path
    title: str
    needs_name: bool
    generated: bool = False

    @property
    def opens(self) -> bool:
        """Whether a link to its title opens it: its file has that name (#2455)."""
        return self.path.stem == self.title

    @property
    def untouched(self) -> bool:
        """Whether it is still exactly what Creek wrote."""
        try:
            return is_untouched(self.path.read_bytes())
        except OSError:
            return False


def existing_pages(vault_path: Path, kind: str) -> dict[str, ExistingPage]:
    """Index the *kind* pages already on disk by their ``id``.

    Args:
        vault_path: Vault root.
        kind: ``"eddy"`` or ``"thread"``.

    Returns:
        Page by id; a page that cannot be read, or carries no ``id`` or
        ``title``, is left out.
    """
    root = vault_path / (_EDDIES_DIR if kind == "eddy" else _THREADS_DIR)
    pages: dict[str, ExistingPage] = {}
    for path in vault_markdown(vault_path, root):
        try:
            post = frontmatter.load(path)
        except FRONTMATTER_LOAD_ERRORS as exc:
            logger.debug(
                "Skipping unreadable %s page %s: %s", kind, path, type(exc).__name__
            )
            continue
        meta = post.metadata
        page_id, title, tags = meta.get("id"), meta.get("title"), meta.get("tags")
        if isinstance(page_id, str) and isinstance(title, str) and title:
            tagged = isinstance(tags, list) and NEEDS_NAME_TAG in tags
            pages[page_id] = ExistingPage(
                path=path,
                title=title,
                needs_name=tagged,
                generated=DIGEST_KEY in meta,
            )
    return pages


@dataclass
class NamingOutcome:
    """What one naming step did.

    Attributes:
        pending: Clusters left on a placeholder, tagged ``needs-name``.
        renamed: Old title to new, by cluster id, for pages a model named this
            pass and pages saved under a name no link opened; their old page
            was removed.
    """

    pending: int = 0
    renamed: dict[str, tuple[str, str]] = field(default_factory=dict)


def name_clusters(
    models: Sequence[_NamedModel],
    members: Mapping[str, Sequence[Fragment]],
    *,
    namer: ClusterNamer | None,
    pages: Mapping[str, ExistingPage],
    kind: str,
    taken: Collection[str] = (),
) -> NamingOutcome:
    """Name each cluster in place, then make every title unique.

    Args:
        models: The detected eddies or threads, each titled with its
            structural placeholder.
        members: Each model's members by its id, chronologically ordered.
        namer: The pass's namer, or ``None`` for no model at all.
        pages: The pages already on disk for this kind, by id.
        kind: ``"eddy"`` or ``"thread"``.
        taken: The titles of the other kind's pages. A link names no folder,
            so a new page can't have one of them.

    Returns:
        The step's :class:`NamingOutcome`.

    Raises:
        RequestKeyRejectedError: From :meth:`ClusterNamer.name`.
    """
    outcome = NamingOutcome()
    for model in models:
        cluster = members.get(model.id, ())
        _name_one(model, cluster, pages.get(model.id), namer, kind, outcome)
    # A page that stays keeps its title, whether or not its cluster is still
    # there; only a page still to be written can give way.
    staying = pages.keys() - outcome.renamed.keys()
    kept = {pages[page_id].title for page_id in staying}
    written = [model for model in models if model.id not in staying]
    titles = naming.disambiguate([m.title for m in written], {*taken, *kept})
    for model, title in zip(written, titles, strict=True):
        model.title = title
        if model.id in outcome.renamed:
            outcome.renamed[model.id] = (outcome.renamed[model.id][0], title)
    return outcome


def _name_one(
    model: _NamedModel,
    cluster: Sequence[Fragment],
    page: ExistingPage | None,
    namer: ClusterNamer | None,
    kind: str,
    outcome: NamingOutcome,
) -> None:
    """Title one cluster: its named page's title, the model's, or a placeholder.

    Args:
        model: The eddy or thread, titled in place.
        cluster: Its members.
        page: Its page already on disk, or ``None``.
        namer: The pass's namer, or ``None``.
        kind: ``"eddy"`` or ``"thread"``.
        outcome: Updated with a pending name or a rename.
    """
    if page is not None and not page.needs_name:
        model.title = page.title
        if not page.opens and page.untouched:
            model.title = link_safe_name(page.title)
            outcome.renamed[model.id] = (page.title, model.title)
        return
    name = None
    if namer is not None and namer.available:
        name = namer.name(cluster, kind=kind)
    if name is None:
        model.title = (
            page.title if page is not None else placeholder_title(cluster, model.id)
        )
        model.tags = [*model.tags, NEEDS_NAME_TAG]
        outcome.pending += 1
        return
    model.title = name
    if page is not None:
        outcome.renamed[model.id] = (page.title, name)


def placeholder_title(members: Sequence[Fragment], cluster_id: str) -> str:
    """Return the title a page no model could name carries.

    The structural label (dominant source and date span) says where and when;
    the cluster id makes it unique across runs, not only within one. Two
    clusters from one channel in one month share a label, and a membership
    change mints a new id while the old page stays behind, so a label alone
    would point two pages' aliases, and their members' links, at one name.

    Args:
        members: The cluster's members.
        cluster_id: Its membership-derived id.

    Returns:
        A wiki-link-safe placeholder, e.g. ``"Studio, Mar 2023 (eddy-1a2b3c4d)"``.
    """
    label = naming.structural_label(members)[:MAX_NAME_CHARS].rstrip(" ,")
    return f"{label} ({cluster_id})"


def drop_placeholder_pages(
    models: Sequence[_NamedModel],
    outcome: NamingOutcome,
    pages: Mapping[str, ExistingPage],
) -> NamingOutcome:
    """Remove the placeholder pages a model named this pass.

    The writer keeps an existing page for an id rather than rewriting it, so
    the placeholder must go before the named page is written. A rename lands
    whole or not at all (#2229): a placeholder that cannot be removed would
    keep its title on disk while the members' links moved to the new name,
    citing a page no file carries. So its cluster goes back on the
    placeholder, tagged :data:`NEEDS_NAME_TAG` and counted pending, and the
    next pass asks again.

    Args:
        models: The named eddies or threads; a cluster whose placeholder
            stays is titled back in place.
        outcome: The naming step's outcome.
        pages: The pages already on disk, by id.

    Returns:
        *outcome* without the renames whose placeholder page stayed.
    """
    stuck: set[str] = set()
    for cluster_id in outcome.renamed:
        try:
            pages[cluster_id].path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "Could not remove placeholder page %s: %s",
                cluster_id,
                type(exc).__name__,
            )
            stuck.add(cluster_id)
    if not stuck:
        return outcome
    for model in models:
        if model.id in stuck:
            model.title = pages[model.id].title
            model.tags = [*model.tags, NEEDS_NAME_TAG]
    renamed = {cid: pair for cid, pair in outcome.renamed.items() if cid not in stuck}
    return NamingOutcome(pending=outcome.pending + len(stuck), renamed=renamed)


def rename_member_links(
    links: Sequence[str], renamed: Mapping[str, tuple[str, str]]
) -> list[str]:
    """Move a member's ``[[placeholder]]`` links to the model's names.

    Args:
        links: A fragment's ``eddies`` or ``threads`` list.
        renamed: :attr:`NamingOutcome.renamed`, for written pages only.

    Returns:
        The list with each renamed placeholder link replaced, deduplicated
        in order.
    """
    moved = {f"[[{old}]]": f"[[{new}]]" for old, new in renamed.values()}
    return list(dict.fromkeys(moved.get(link, link) for link in links))


def replaced_links(
    fragments: Sequence[Fragment],
    pages: Mapping[str, ExistingPage],
    *,
    detected: Sequence[_NamedModel],
    members: Collection[str],
    links_field: str,
) -> dict[str, list[Fragment]]:
    """Return the links a link pass made redundant, with who still holds each.

    A page counts as replaced only when the pass did not detect its cluster
    and every fragment citing it is now in a cluster that has a page. A
    fragment that fell out of all of them keeps its link, and so do the
    others: a title is as private as the most private fragment citing it, and
    taking the link from some would lower that.

    Args:
        fragments: The corpus as the pass loaded it.
        pages: The pages on disk before the pass wrote any, by id.
        detected: Every cluster the pass detected, titled.
        members: The ids of every fragment in a cluster whose page landed.
        links_field: ``"eddies"`` or ``"threads"``.

    Returns:
        Each replaced page's ``[[title]]``, with the fragments citing it from
        the least private to the most.
    """
    replaced = _titles_no_longer_detected(pages, detected)
    citers: dict[str, list[Fragment]] = defaultdict(list)
    for fragment in fragments:
        for entry in getattr(fragment, links_field):
            title = next(iter(extract_wikilinks(entry)), entry).strip()
            if entry != f"[[{title}]]" or fragment.id not in members:
                replaced.discard(title)
            citers[title].append(fragment)
    return {
        f"[[{title}]]": sorted(
            citers[title], key=lambda citer: tier_sensitivity(citer.privacy_tier)
        )
        for title in sorted(replaced)
        if title in citers
    }


def _titles_no_longer_detected(
    pages: Mapping[str, ExistingPage], detected: Sequence[_NamedModel]
) -> set[str]:
    """Return the titles only pages from an earlier link pass carry.

    Args:
        pages: The pages on disk before the pass wrote any, by id.
        detected: Every cluster the pass detected, titled.

    Returns:
        The titles of the pages Creek wrote for clusters it no longer detects,
        less any title a detected cluster or another page also has.
    """
    current = {model.id for model in detected}
    old = {
        page_id
        for page_id, page in pages.items()
        if page.generated and page_id not in current
    }
    kept = {page.title for page_id, page in pages.items() if page_id not in old}
    kept |= {model.title for model in detected}
    return {pages[page_id].title for page_id in old} - kept
