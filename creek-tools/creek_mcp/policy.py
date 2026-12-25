"""Transport-neutral admission + consumer-identity policy (#1073, #1964).

Three questions have to be answered the same way for every caller, whichever
transport carried the call:

1. *May this caller request this tier ceiling?* — :func:`admitted_ceiling`;
2. *Whose identity is this call audited under?* — :func:`effective_consumer`;
3. *May this caller reach this tool at all?* — :func:`admitted_tool`, decided
   on the caller's :class:`Grant` set (#1964). A remote consumer holds a grant
   set, ``tools/list`` shows only what that set admits, and a call outside it
   is refused before dispatch with one constant reason.

Until #1073 both answers lived inside :mod:`creek_mcp.server`, keyed off the
MCP SDK's request-scoped ``get_access_token()`` and reachable only from
``_BoundedFastMCP.call_tool``. "Remote" therefore meant *carries an MCP access
token* — a fact about one transport's middleware rather than about the network.
The ``/v1`` HTTP application API of epic #1071 (see
``docs/decisions/2026-07-31-adepthood-http-application-api.md``) carries no MCP
access token and stands up no MCP request context at all, so under that
definition every ``/v1`` caller would have read as *local*: the cap that keeps
intimate content off the network would silently not have applied, ``intimate``
and ``all`` would have been admitted over HTTP, and the call would have been
audited as the local operator instead of as the network consumer that made it.

Moving the decision here is the fix, but the load-bearing half is what the move
*removes*. ``is_remote`` is now a plain bool the adapter asserts, never
something policy sniffs out of a transport it happens to be able to reach —
and this module imports no MCP SDK and no web framework, so there is nothing
here to sniff even by accident. ``tests/test_mcp_policy.py`` AST-pins that
import list, and constructs its remote callers as one dataclass with no
transport in scope.

**Who calls this.** Adapters, and only adapters — the code that already knows
which transport it is. :meth:`creek_mcp.server._BoundedFastMCP.call_tool`
today; the ``/v1`` handlers per the ADR. Each supplies its own transport's
answers to *who is the caller* and *is this remote*, and renders the verdict in
its own vocabulary: MCP returns the
:func:`creek_mcp.tier_ceiling.refusal_response` payload, ``/v1`` answers ``422
invalid_request``. ``/v1`` additionally expresses the same boundary
*structurally*, through :class:`creek_mcp.api.models.WireTierCeiling`'s two
members — ``intimate`` is not constructible on that wire at all. That is
deliberate belt-and-braces rather than duplication: this module is the shared
reasoning the two surfaces agree on, not a runtime check ``/v1`` could forget
to call.

**What this module deliberately does not do.**

- *It emits no audit records.* Emission stays at the ~24 call sites in
  ``creek_mcp/tools/*.py``, which receive ``consumer=`` top-down from the
  adapter. Handing policy a vault path and file I/O would destroy the property
  that makes it testable with no context at all, and would stand up a second
  emission site free to diverge from the first.
- *It opens no file and reads no fragment.* It ranks nothing on disk; it
  decides on the two values it is handed. So it is not a fourth privacy-tier
  reader (#1079).
- *It never interpolates caller or vault data into a refusal* (#1090). A
  refusal that varies with its input is an existence-and-rank oracle: a remote
  consumer that can tell two refusals apart can read back what it was refused,
  and eventually what tier a piece of content actually is.
  :data:`REMOTE_CEILING_REFUSAL_REASON` is therefore one module constant shared
  by every refused input, whatever the input was. The one interpolation it
  contains is ``TierCeiling.PERSONAL.value`` — a static constant naming the
  *rule*, resolved once at import, never a value a caller supplied.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, TypeAlias

from creek_mcp.tier_ceiling import TierCeiling

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


class Transport(StrEnum):
    """The channel a Creek MCP server was started on, named once (#1583).

    This is a *process-lifetime* fact chosen by the operator at start-up —
    ``creek-tools-mcp --transport`` — and it is deliberately not the same thing
    as :attr:`CallerIdentity.is_remote`, which is a *per-call* fact an adapter
    asserts about one request. The two agree in practice; they are separate
    because their lifetimes are, and conflating them is how a value cached at
    build time comes to describe a caller who arrived later.

    It lives in this module because this module already owns the one sentence
    that depends on it — :data:`REMOTE_ADMITTED_CEILINGS`, what a caller on the
    far side of a network may request. Writing the transport names down a
    second time (an argparse ``choices`` tuple here, a module constant in the
    handshake there) is exactly how ``creek.handshake`` came to tell a
    streamable-HTTP consumer it was talking over ``stdio``. The argument
    parser's choices, the server it builds, and the handshake it answers with
    all read these members now.
    """

    STDIO = "stdio"
    NETWORK = "network"

    @property
    def is_remote(self) -> bool:
        """Whether a caller reaching a server on this transport crossed a network.

        Note what this is *not*: it is not a way for policy to sniff a caller's
        remoteness out of ambient state. The transport is handed in by the
        adapter that was started on it, the same way ``is_remote`` is handed to
        :class:`CallerIdentity` — this property only spells out which of the two
        published transports is the networked one, so no caller has to
        rediscover it by string comparison.

        Returns:
            ``True`` for :attr:`NETWORK`, ``False`` for :attr:`STDIO`.
        """
        return self is Transport.NETWORK


REMOTE_ADMITTED_CEILINGS: Final[frozenset[TierCeiling]] = frozenset(
    {TierCeiling.OPEN, TierCeiling.PERSONAL}
)
"""The tier ceilings a remote (network) caller may request.

``INTIMATE`` and ``ALL`` are excluded so intimate content can never be reached
over the network — the load-bearing boundary of #759, and the reason
:class:`creek_mcp.api.models.WireTierCeiling` has exactly these two members.
No setting widens this for a remote caller. A local caller is held to the same
set unless the owner started the server with ``--allow-intimate``; see
:func:`admitted_ceiling`.
"""

REMOTE_CEILING_REFUSAL_REASON: Final[str] = (
    "remote consumers may not request a ceiling above "
    f"'{TierCeiling.PERSONAL.value}'; intimate content is not "
    "reachable over the network"
)
"""The single reason every refused remote request is given.

One constant, not a template. It describes the rule and names no fragment, no
path, no count and no requested value, so a remote consumer learns nothing from
a refusal beyond the published rule it already had (#1090). Interpolating the
caller's input here — even "for debugging" — is what turns the refusal into a
channel, so the tests pin the wording against a hard-coded literal and pin that
it carries no ``{``, ``}`` or ``%``.
"""

LOCAL_CEILING_REFUSAL_REASON: Final[str] = (
    "this server may not be asked for a ceiling above "
    f"'{TierCeiling.PERSONAL.value}'; the vault's owner has not allowed "
    "intimate content for connected assistants"
)
"""The single reason a local caller is refused a ceiling above the cap.

A constant on the #1090 rule, like :data:`REMOTE_CEILING_REFUSAL_REASON`. It
says whose decision this is and does not name the setting that changes it: the
reader is usually an AI assistant, some of which can edit the very file that
starts this server, and a refusal should send it back to the owner rather than
hand it the way round. The setting is documented for the owner in
``docs/mcp.md``.
"""


def offered_ceilings(
    transport: Transport, *, allow_intimate: bool = False
) -> tuple[TierCeiling, ...]:
    """The tier ceilings a caller on *transport* may actually request.

    The negotiation half of :data:`REMOTE_ADMITTED_CEILINGS`, and its only
    other reader. ``admitted_ceiling`` refuses an over-ceiling request once it
    has been made; this answers the same question *before* the caller makes
    one, so ``creek.handshake`` can publish the menu the caller will actually
    be served rather than the four-member enum. Advertising ``intimate`` and
    ``all`` to a network consumer that :func:`admitted_ceiling` refuses before
    dispatch is not a courtesy — it is the contract describing a door that is
    bolted shut.

    Returned in :class:`~creek_mcp.tier_ceiling.TierCeiling` declaration order
    (most restrictive first), not in set order, so the published list is stable
    across processes.

    Args:
        transport: The channel the server was started on.
        allow_intimate: Whether the owner started a local server with
            ``--allow-intimate``. Ignored on the network, where nothing widens
            the cap.

    Returns:
        The requestable ceilings, least- to most-permissive: every member for a
        local ``stdio`` server whose owner allowed intimate content, and
        :data:`REMOTE_ADMITTED_CEILINGS` for every other server.
    """
    uncapped = allow_intimate and not transport.is_remote
    admitted = frozenset(TierCeiling) if uncapped else REMOTE_ADMITTED_CEILINGS
    return tuple(ceiling for ceiling in TierCeiling if ceiling in admitted)


class Grant(StrEnum):
    """One of the four things a remote consumer may be granted (#1964).

    Four grants rather than one scope per tool, on purpose: an OAuth client
    such as Claude's connector UI requests whatever ``scopes_supported``
    lists, and a person reads four words on a consent screen far more
    readily than twenty. The ``vault:`` prefix is what makes each value read
    correctly there. The values *are* the OAuth scope names — C2's JWT
    ``scope`` claim and a static token's grant suffix spell them identically,
    which is what lets :func:`granted_by_scopes` be the one seam for both.

    Which tools each grant reaches is :data:`TOOL_GRANTS`; nothing else.
    """

    READ = "vault:read"
    DESK = "vault:desk"
    JOURNAL = "vault:journal"
    PIPELINE = "vault:pipeline"


class Ungated(Enum):
    """The marker for a remote consumer configured with no grant set at all.

    A single-member enum rather than ``None`` so it can never be confused with
    the *empty* grant set, which means the opposite: empty refuses every tool,
    ungated refuses none. It exists for one population only — static
    ``CREEK_MCP_CONSUMER_TOKENS`` consumers configured before #1964 with no
    grant suffix — so that existing deployments keep exactly the reach they
    had, and startup names each of them as ungated so the operator can see
    what is still open (:func:`creek_mcp.remote_auth.announce_ungated_consumers`).
    """

    UNGATED = "ungated"


UNGATED: Final = Ungated.UNGATED
"""The one :class:`Ungated` value, spelled once."""

GrantSet: TypeAlias = "frozenset[Grant] | Ungated"
"""What a caller holds: an explicit grant set, or :data:`UNGATED`."""

UNGATED_SCOPE: Final[str] = "creek:ungated"
"""The scope a static verifier stamps on an ungated consumer's token.

A positive marker, never inferred from absence: a token carrying *no* grant
scope holds no grants and is refused for every tool, so a credential minted by
a verifier that knows nothing of grants — C2's JWTs included — fails closed.
Only :class:`creek_mcp.remote_auth.ConsumerTokenVerifier` mints this, and it is
deliberately not one of the :class:`Grant` values, so it never appears in an
OAuth ``scopes_supported`` list. An OAuth resource server must not honour it
from a token it did not mint itself.
"""

DEFAULT_GRANTS: Final[frozenset[Grant]] = frozenset({Grant.READ, Grant.DESK})
"""The profile a newly connected agent is offered: read, draft and reflect.

Not journaling, and not the corpus passes — a drafting assistant should not be
able to run hours of re-classify / re-link / compile over a person's vault.
"""

TOOL_GRANTS: Final[Mapping[str, Grant]] = MappingProxyType(
    {
        "creek.handshake": Grant.READ,
        "creek.state.read": Grant.READ,
        "creek.wheel": Grant.READ,
        "creek.mine": Grant.READ,
        "creek.classify.entry": Grant.READ,
        "creek.lint": Grant.READ,
        # #2183: reads 04-Praxis pages; the ceiling gates content, so READ
        # like creek.state.read.
        "creek.praxis.read": Grant.READ,
        "creek.draft": Grant.DESK,
        "creek.author": Grant.DESK,
        "creek.revoice": Grant.DESK,
        "creek.mission": Grant.DESK,
        # Hands back what the desk verbs above saved; DESK like them.
        "creek.drafts.read": Grant.DESK,
        "creek.reflect": Grant.DESK,
        "creek.save": Grant.DESK,
        # #1966: the handle reader for the two desk verbs above. Only a
        # creek.draft / creek.author call can mint a handle, and handles are
        # bound to the consumer that minted them, so a caller without DESK
        # could never hold one to read; READ would advertise a tool that can
        # only ever refuse.
        "creek.jobs.read": Grant.DESK,
        "creek.journal": Grant.JOURNAL,
        "creek.upload": Grant.JOURNAL,
        "creek.classify": Grant.PIPELINE,
        "creek.link": Grant.PIPELINE,
        "creek.compile": Grant.PIPELINE,
        "creek.report": Grant.PIPELINE,
        "creek.skills.refresh": Grant.PIPELINE,
        "creek.ingest": Grant.PIPELINE,
        "creek.redact.scan": Grant.PIPELINE,
        "creek.state.render": Grant.PIPELINE,
    }
)
"""The grant every registered non-purge MCP tool requires (#1964).

Exactly one grant per tool, so a profile is a partition and never an overlap.
``creek.wheel`` is read-only and cheap, so it sits in ``vault:read``;
``creek.state.render`` is a full corpus walk, so it sits in ``vault:pipeline``
with the other corpus passes.

**The ``creek.purge.*`` tools are in no profile.** A gated remote identity
therefore never reaches them, whatever it holds; the elevated token
(``CREEK_MCP_ELEVATED_TOKEN``) remains their only gate for every caller that
can reach them at all — local stdio, and an :data:`UNGATED` static consumer.

Read-only (a :class:`types.MappingProxyType`), so no caller holding a reference
can widen it at runtime. ``tests/test_mcp_tool_grants.py`` pins that every
registered non-purge tool appears here, and that
:data:`creek_mcp.read_gate.TOOL_POSTURES`' grant column agrees with it.
"""

_GRANT_VALUES: Final[frozenset[str]] = frozenset(grant.value for grant in Grant)
"""Every :class:`Grant` value, for an exact, non-raising membership test."""

TOOL_NOT_GRANTED_REASON: Final[str] = (
    "this credential is not granted the requested tool"
)
"""The single reason every out-of-profile call is given (#1964, after #1090).

One constant, not a template. It names no tool, no tool list, no grant held and
no consumer, so a refusal tells a remote caller nothing beyond the published
rule — in particular it cannot be used to tell an *unregistered* tool name from
a registered one the caller was not granted, which would make the refusal an
existence oracle over the tool surface. The tests pin the wording against a
hard-coded literal and pin that it carries no ``{``, ``}`` or ``%``.
"""


def granted_by_scopes(scopes: Iterable[str]) -> GrantSet:
    """Return the grant set a credential's *scopes* confer.

    The one identity -> grants seam. An adapter hands over whatever scopes the
    caller's credential carries — a static token's from
    :class:`creek_mcp.remote_auth.ConsumerTokenVerifier`, an OAuth access
    token's from its ``scope`` claim (C2) — and gets back what policy decides
    on. Matching is exact: a scope that is not a :class:`Grant` value
    (``creek:remote``, ``openid``, ``VAULT:READ``) confers nothing.

    Explicit grants win over :data:`UNGATED_SCOPE`. A credential carrying both
    is read restrictively, never as unrestricted, so a marker that leaked into
    a gated credential cannot widen it.

    Args:
        scopes: The scopes the caller's credential carries.

    Returns:
        The :class:`Grant` members named; else :data:`UNGATED` when the
        credential carries the ungated marker; else the empty set, which
        :func:`admitted_tool` refuses for every tool.
    """
    held = tuple(scopes)
    grants = frozenset(Grant(scope) for scope in held if scope in _GRANT_VALUES)
    if grants:
        return grants
    if UNGATED_SCOPE in held:
        return UNGATED
    return frozenset()


@dataclass(frozen=True, slots=True)
class CallerIdentity:
    """Who is calling, whether they reached us over the network, and their grants.

    ``consumer`` and ``is_remote`` have no default, on purpose.
    ``is_remote: bool = False`` would make a *forgotten* field fail open — a new
    adapter wired up by somebody who never heard of the flag would be treated
    as local and uncapped, which is precisely the #1073 bug reintroduced by
    omission. Requiring both makes "which side of the network is this?" a
    question the adapter has to answer out loud.

    ``grants`` *does* have a default, and the default is what makes that safe:
    the empty set, which :func:`admitted_tool` refuses for every tool on a
    remote identity and ignores on a local one. Forgetting it therefore fails
    closed, never open — and the adapters that only ask the ceiling question
    (``/v1``'s ceiling middleware) need not invent an answer to a question they
    do not ask.

    ``allows_intimate`` defaults to ``False`` for the same reason: an adapter
    that never heard of the setting gets the capped answer.

    Frozen because the answer must not change between the adapter's assertion
    and the decision: a mutable identity is a time-of-check/time-of-use hole
    where a handler could flip ``is_remote`` on the way past.

    Attributes:
        consumer: The identity the caller's credential names — audited as the
            author of the call. ``None`` for a local caller, which has no
            credential and is audited under the process default instead (see
            :func:`effective_consumer`).
        is_remote: Whether the call arrived over the network. Asserted by the
            adapter from its own transport, never inferred here.
        grants: What the caller's credential grants (#1964), normally from
            :func:`granted_by_scopes`. Consulted for remote callers only.
        allows_intimate: Whether the vault's owner opened this local server to
            ceilings above ``personal``. Consulted for local callers only: a
            remote caller stays capped even if an adapter sets it.
    """

    consumer: str | None
    is_remote: bool
    grants: GrantSet = field(default_factory=frozenset)
    allows_intimate: bool = False


@dataclass(frozen=True, slots=True)
class Admission:
    """The call may proceed, at *ceiling*.

    Attributes:
        ceiling: The parsed ceiling the caller is admitted at, or ``None`` for
            "policy imposes no cap" — see :func:`admitted_ceiling` for why
            those are one answer rather than two. :func:`admitted_tool` always
            answers ``None``: whether a tool is reachable says nothing about
            the ceiling it is reached at, which stays the ceiling question's.
    """

    ceiling: TierCeiling | None


@dataclass(frozen=True, slots=True)
class Refusal:
    """The call is refused before dispatch, and this is all the caller is told.

    Attributes:
        reason: :data:`REMOTE_CEILING_REFUSAL_REASON` or
            :data:`LOCAL_CEILING_REFUSAL_REASON` from
            :func:`admitted_ceiling`, or :data:`TOOL_NOT_GRANTED_REASON` from
            :func:`admitted_tool`. Carried as a field rather than looked up by
            the adapter so the second rule needed no adapter branch — and each
            stays a constant, never a message built from the request.
    """

    reason: str


def admitted_tool(identity: CallerIdentity, tool_name: str) -> Admission | Refusal:
    """Decide whether *identity* may reach the tool named *tool_name* (#1964).

    A local (stdio) identity is never restricted here: grants belong to a
    credential, and a local caller has none. The tier cap is a separate
    question, and does apply to it. A remote identity marked :data:`UNGATED` is
    not restricted either — that is a static consumer configured before grants
    existed, and it keeps the reach it had (the elevated token still guards
    purge for it, as before). Every other remote identity is admitted only to a
    tool whose :data:`TOOL_GRANTS` entry it holds, so:

    - a remote identity with no grants is refused for every tool;
    - a ``creek.purge.*`` tool, which is in no profile, is refused for every
      gated identity, whatever it holds;
    - a name that is not a registered tool is refused with the same reason as
      a registered tool the caller was not granted, so the refusal is not an
      existence oracle.

    Args:
        identity: Who is calling, from which side of the network, holding what.
        tool_name: The tool the caller asked for, as it spelled it.

    Returns:
        ``Admission(ceiling=None)`` when the tool is reachable, else a
        :class:`Refusal` carrying :data:`TOOL_NOT_GRANTED_REASON`.
    """
    if not identity.is_remote or isinstance(identity.grants, Ungated):
        return Admission(ceiling=None)
    required = TOOL_GRANTS.get(tool_name)
    if required is not None and required in identity.grants:
        return Admission(ceiling=None)
    return Refusal(reason=TOOL_NOT_GRANTED_REASON)


REMOTE_UNSERVED_TOOLS: Final[frozenset[str]] = frozenset({"creek.ingest"})
"""Profile tools a gated remote agent is granted but never served (#2006).

Owner decision R3-5 keeps ``vault:journal`` and ``vault:pipeline`` advertised
and makes them grantable. Every tool in both profiles serves a remote agent
except ``creek.ingest``: it reads a caller-named *vault* path, so over the
network its ``input path not found`` answer is an existence oracle over every
slugified fragment filename, and a successful run re-ingests content the
agent's ceiling never admitted. A remote agent has no other way to place a
source in the vault than ``creek.upload``, which already ingests what it
stages, so withholding ``creek.ingest`` costs the agent nothing it could use.

The tool stays in ``vault:pipeline`` — moving it would change the grant
partition, which is the owner's call — so it is still *listed* to a granted
agent, and refused at dispatch by :func:`served_remotely`.
:data:`creek_mcp.read_gate.TOOL_POSTURES`' ``served_remotely`` column mirrors
this set, and ``tests/test_mcp_oauth_grant_profiles.py`` pins both.
"""

TOOL_NOT_SERVED_REMOTELY_REASON: Final[str] = (
    "this tool is not served to a remote agent"
)
"""The single reason a granted remote agent is refused a withheld tool (#2006).

A constant naming no path, no tier and no grant, on the #1090 rule; distinct
from :data:`TOOL_NOT_GRANTED_REASON` so the agent (and the person reading its
activity) can tell "you were not granted this" from "this is never served
over the network, whatever you hold".
"""


WHOLE_VAULT_PASS_TOOLS: Final[frozenset[str]] = frozenset(
    {"creek.classify", "creek.link"}
)
"""The tools a network server runs one at a time, between them (#1606).

Each reads and rewrites the whole vault, with no deadline over MCP. The owner
decided on 2026-12-23 that a remote caller may start one, but only one at a
time. A tool outside this set is never refused for a running pass.
"""

VAULT_PASS_RUNNING_REASON: Final[str] = (
    "a whole-vault pass is already running; try again when it has finished"
)
"""The single reason a remote caller is refused a second pass (#1606).

A constant, on the #1090 rule: it does not say which pass is running, who
started it or what it has read.
"""


def served_remotely(identity: CallerIdentity, tool_name: str) -> Admission | Refusal:
    """Decide whether a tool *identity* was granted is served to it (#2006).

    Asked after :func:`admitted_tool` admits the call and before the ceiling
    question. Deliberately not part of :func:`admitted_tool`, which also
    decides ``tools/list``: a withheld tool stays visible in the profile the
    person consented to, and its refusal says why.

    A local identity and an :data:`UNGATED` static consumer are never
    withheld anything — the operator's own stdio and the pre-grant service
    bearer keep the reach they had. Only a gated remote identity, an OAuth
    agent or a scoped static consumer, is refused a tool in
    :data:`REMOTE_UNSERVED_TOOLS`.

    Args:
        identity: Who is calling, from which side of the network, holding what.
        tool_name: The tool the caller asked for, as it spelled it.

    Returns:
        ``Admission(ceiling=None)`` when the tool is served to this caller,
        else a :class:`Refusal` carrying
        :data:`TOOL_NOT_SERVED_REMOTELY_REASON`.
    """
    if not identity.is_remote or isinstance(identity.grants, Ungated):
        return Admission(ceiling=None)
    if tool_name in REMOTE_UNSERVED_TOOLS:
        return Refusal(reason=TOOL_NOT_SERVED_REMOTELY_REASON)
    return Admission(ceiling=None)


def _parse_ceiling(requested: object) -> TierCeiling | None:
    """Return *requested* as a :class:`TierCeiling`, or ``None`` if it is not one.

    Parsing has to happen *before* any membership test against
    :data:`REMOTE_ADMITTED_CEILINGS`: that is a ``frozenset``, and ``[] in
    frozenset()`` raises :class:`TypeError`, so testing the caller's raw value
    directly would let a remote caller turn a refusal into a server fault just
    by passing a list.

    The non-``str`` rejection is what makes that safe, and it is a type
    narrowing rather than a behaviour change: ``TierCeiling(0)`` raised
    :class:`ValueError` before, and an unhashable ``[]`` or ``{}`` never
    reaches a hash here at all. Enum members pass through because
    :class:`~creek_mcp.tier_ceiling.TierCeiling` is a ``StrEnum``, so its
    members are themselves ``str``.

    Args:
        requested: Whatever the caller supplied as a ceiling — a string, an
            enum member, or something that is neither. Deliberately typed
            ``object``: it is unvalidated caller input, and pretending
            otherwise is how a gate ends up trusting its argument.

    Returns:
        The matching member, or ``None`` when *requested* does not name one.
        Matching is exact: wrong case and surrounding whitespace do not name a
        ceiling, and are never repaired into one.
    """
    if not isinstance(requested, str):
        return None
    try:
        return TierCeiling(requested)
    except ValueError:
        return None


def admitted_ceiling(
    identity: CallerIdentity, requested: object
) -> Admission | Refusal:
    """Decide whether *identity* may make this call at *requested*.

    A capped caller may ask only for :data:`REMOTE_ADMITTED_CEILINGS`, and
    **anything else is refused, unrecognised values included**. That
    direction is the whole point — an unparseable ceiling must never be
    quietly coerced to ``open`` and dispatched, because coercion is how a
    typo'd or hostile value ends up admitted at *some* ceiling rather than at
    none.

    **Every remote caller is capped, always. A local caller is capped unless
    the owner started the server with ``--allow-intimate``.** Being on the
    owner's computer does not make a caller the owner: the usual stdio caller
    is an AI assistant such as Claude Desktop or Claude Code, which declares
    its own ceiling and sends what it reads to its own model provider. So a
    local caller could ask for ``intimate`` and carry the answer off the
    machine, past every rule that keeps Intimate writing away from a cloud
    model. The owner can still open a local server deliberately.

    An uncapped local caller's unrecognised value is an
    ``Admission(ceiling=None)`` rather than a :class:`Refusal`: ``None`` states
    "policy imposes no cap, and this value is not policy's to validate".
    Argument *shape* belongs to the adapter's schema layer — FastMCP's pydantic
    coercion of the ``privacy_tier_ceiling: TierCeiling`` parameter — which is
    what raises on it, one layer down. Under the cap the value is refused here
    instead, so the cap never rests on two parsers agreeing.

    Args:
        identity: Who is calling, and from which side of the network.
        requested: The ceiling as the caller spelled it. Unvalidated by
            construction — that is why this takes ``object``.

    Returns:
        An :class:`Admission` naming the parsed member, or a :class:`Refusal`
        carrying the one published reason for that side of the network. The
        parsed member is offered so an adapter *need* not re-parse the raw
        value; the MCP adapter currently does not take it up, because FastMCP's
        own schema layer coerces the argument one step later anyway. For the
        admitted set the two parses cannot disagree — both accept exactly
        ``open`` and ``personal``.
    """
    member = _parse_ceiling(requested)
    uncapped = identity.allows_intimate and not identity.is_remote
    if uncapped or member in REMOTE_ADMITTED_CEILINGS:
        return Admission(ceiling=member)
    if identity.is_remote:
        return Refusal(reason=REMOTE_CEILING_REFUSAL_REASON)
    return Refusal(reason=LOCAL_CEILING_REFUSAL_REASON)


def effective_consumer(identity: CallerIdentity, default: str) -> str:
    """Return the identity this call is audited under.

    A remote call is audited under the consumer its credential names, so the
    audit log can say *which* network consumer acted. A local call keeps the
    process-global default (``CREEK_MCP_CONSUMER``, resolved by the adapter and
    passed in), and keeps it even if an identity carries a consumer: a stale or
    carried-over value winning on the local path would start attributing the
    operator's own stdio calls to a network consumer, which is misattribution
    nobody would notice until it mattered.

    Args:
        identity: Who is calling, and from which side of the network.
        default: The process-global consumer a local call is audited under.

    Returns:
        ``identity.consumer`` when remote; *default* when local.

    Raises:
        ValueError: When a remote identity's consumer is ``None``. This is the
            one row the pre-#1073 code could not represent at all — it read
            ``token.client_id`` off an ``AccessToken``, whose ``client_id`` is
            typed ``str`` — so there is no prior behaviour to preserve here and
            the fail-closed answer is free. It is a hard failure rather than a
            fallback to *default* precisely because the fallback is the
            dangerous answer: it would stamp a network call with the local
            operator's identity, forging the one field the audit trail exists
            to record.

            An **empty** consumer is deliberately *not* rejected, and returns
            ``""`` exactly as before. That row was representable before the
            extraction, so refusing it now would be a behaviour change smuggled
            into a pure move. It is also the wrong place to refuse: this
            function is called inside the tool wrapper at every
            ``consumer=_effective_consumer(...)`` site, so raising here escapes
            into the FastMCP tool surface and skips the audit entry the call
            was going to write — losing the trail for precisely the call whose
            attribution is suspect. :mod:`creek_mcp.auth` records the same
            hazard for the elevated gate. A blank ``client_id`` belongs to the
            verifier boundary, refused before dispatch;
            :func:`creek_mcp.remote_auth.load_consumer_tokens` already drops
            blank consumer names, so only a custom ``token_verifier`` handed to
            :func:`creek_mcp.server.build_server` can produce one. Tightening
            that is #1100.
    """
    if not identity.is_remote:
        return default
    if identity.consumer is None:
        msg = "a remote call must name the consumer its credential identifies"
        raise ValueError(msg)
    return identity.consumer
