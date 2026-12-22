"""Which route answered one model-backed ``/v1`` request (#1894, ADR-0016 D1.11).

ADR-0016 Decision 1 item 11 requires that every model-backed ``/v1`` answer
names its route. This module is the one place that decides what that name is,
and the one place a route reads it back.

**Why a recorder rather than a return value.** The tools that call a model take
an injected ``llm_factory`` and return prose; the thing that *knows* the route
is :func:`creek_mcp.server._generation_provider`, several frames below the
handler and inside a worker thread. Widening every tool's return shape to carry
a transport fact would put routing detail into the MCP surface as well as the
HTTP one. So the handler mints an :class:`InferenceProvenance`, hands it down
the factory chain it already threads a request key through, and reads it after
the off-loop call returns.

**It records the route, not the outcome.** The source is written when the
provider is resolved, which is the moment the destination is decided. A call
that then fails produces a refusal, and a refusal carries no
``inference_source`` at all — so there is no window in which this records a
destination that was never dialled.

**An unlabelled answer is an honest answer.** ADR-0016's four values name the
routes this contract can stand behind. Three configured routes are none of
them — an operator's own cloud key on a self-hosted vault, the attested
enclave, and a self-hosted pool whose ``CREEK_POOL_VENDOR`` names a vendor no
attestation gate covers (#2040) — so nothing is recorded and the field is
omitted. ``attested`` is a claim that a gate passed, so it is derived from
the gate (:func:`~creek.classify.llm.pool_boundary.attested_pool_vendor`),
never from the vendor's name. The consumer's use
for the field is to notice a route it did not expect, and a guessed label
would defeat exactly that.

**Why the enclave is an omission rather than a fifth value.** The enclave
declares ``is_cloud=False``, which is true of what it is for — attest-then-
mount means no operator cloud key and no readable vendor — and false of where
it goes: ``EnclaveProvider.complete`` dials a remote confidential-compute
endpoint over ``https``. Publishing ``local`` there is the one answer a socket
spy could contradict, and ADR-0016 T15 asks for exactly that correspondence,
so the route is left unlabelled instead. Whether the enclave deserves a
provenance value of its own is a contract question, and a contract question is
answered by a minor that publishes one — not by widening this vocabulary in
passing. The predicate is therefore
:func:`~creek.classify.llm.providers.stage_egresses`, which asks about the
destination, rather than ``provider_is_cloud``, which asks about the consent
gate.

**``local`` is a claim about the resolved destination** (#1934), not about the
provider's name: an Ollama stage earns it only when its ``ollama_url`` is a
loopback address. One pointed at a LAN host crossed the network, so it is a
fourth unlabelled route. The address that decided it is never recorded.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from creek.classify.llm.pool_boundary import (
    attested_pool_vendor,
    pool_attesting_vendor,
)
from creek.classify.llm.providers import stage_egresses
from creek_mcp.api.models import (
    INFERENCE_SOURCE_LOCAL,
    INFERENCE_SOURCE_POOL_CREEK,
    attested_pool_source,
    request_key_source,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from creek.classify.llm.request_key import RequestKey
    from creek.config import LLMConfig

POOL_PROVIDER: str = "pool"
"""The ``LLMConfig.provider`` string the shared inference pool registers as."""


@dataclass
class InferenceProvenance:
    """The route one request's model answer came from, once it is known.

    Mutable and request-scoped: one of these lives for exactly as long as the
    handler that minted it, is written once by the factory that resolves the
    generation stage, and is read once by the renderer. It holds no prompt, no
    response and no destination — only a closed-vocabulary label.

    Attributes:
        source: The published provenance value, or ``None`` when no model was
            called or the route is one this contract does not label.
    """

    source: str | None = None

    def record(self, source: str | None) -> None:
        """Record *source* as this request's route.

        Args:
            source: A published provenance value, or ``None`` to leave the
                answer unlabelled. Recording ``None`` over an earlier value is
                deliberately possible: a factory invoked twice in one request
                must not leave the first call's label standing for the second.
        """
        self.source = source


def stage_inference_source(
    stage: LLMConfig, environ: Mapping[str, str] | None = None
) -> str | None:
    """Return the provenance value for a resolved stage, or ``None``.

    Takes the whole stage rather than its provider name, because a name alone
    cannot say where an Ollama prompt went (#1934).

    Args:
        stage: The resolved stage's configuration.
        environ: Environment to read the attesting vendor from; ``os.environ``
            when omitted.

    Returns:
        ``pool:creek`` for the Creek-run pool, ``pool:attested:<vendor>`` only
        for a vendor an attestation gate covers, ``local`` for a stage whose
        dial never leaves the device, and ``None`` for any other route that
        egresses — a pool vendor nothing attests, an operator's own cloud key,
        the attested enclave, or an Ollama on another machine — because none
        of ADR-0016's four values names it truthfully.
    """
    if stage.provider == POOL_PROVIDER:
        return _pool_inference_source(environ)
    # Asked of the destination, not of the consent gate.
    # ``provider_is_cloud`` means "an operator cloud key, consent-gated",
    # which the attested enclave answers ``False`` to while dialling a remote
    # confidential-compute host — so keying on it published ``local`` about an
    # answer that had left the device, the one claim ADR-0016 T15 has a socket
    # spy to refute (#1894).
    return None if stage_egresses(stage) else INFERENCE_SOURCE_LOCAL


def _pool_inference_source(environ: Mapping[str, str] | None) -> str | None:
    """Return the shared pool's provenance value, or ``None`` (#2040).

    ``attested`` is read from :func:`attested_pool_vendor` — the gate — and
    never from the vendor name, which only says who the operator *meant* to
    dial. A name with no gate behind it publishes nothing: the contract
    already allows an absent field, so the receipt is honest without a new
    wire value. (A managed vault never reaches that branch with an answer;
    the boundary refuses the dial.)

    Args:
        environ: Environment to read; ``os.environ`` when omitted.

    Returns:
        ``pool:creek``, ``pool:attested:<vendor>`` or ``None``.
    """
    if pool_attesting_vendor(environ) is None:
        return INFERENCE_SOURCE_POOL_CREEK
    vendor = attested_pool_vendor(environ)
    return None if vendor is None else attested_pool_source(vendor)


def request_key_inference_source(request_key: RequestKey) -> str | None:
    """Return the provenance value for an answer bought with a writer's key.

    Args:
        request_key: The admitted request-scoped key that answered.

    Returns:
        ``request_key:<vendor>``, or ``None`` when the key's provider is not a
        name this vocabulary can carry.
    """
    return request_key_source(request_key.provider)
