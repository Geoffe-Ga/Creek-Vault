"""Name a vault fragment by the caller's own journal id, when it is theirs.

Shared by every ``/v1`` answer that points at a fragment the caller may have
written itself (``GET /v1/praxis``, ``POST /v1/reflections``), so there is one
rule for whose entry a fragment is: the fragment's recorded
``source.origin_key`` must name a journal entry staged in this caller's own
namespace, and that staged entry's ``source_id`` must re-derive exactly that
path. Anything else is not theirs. One small staged file is read per question.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

import frontmatter

from creek.vault.reader import FRONTMATTER_LOAD_ERRORS
from creek_mcp.api.models import addressable_journal_id
from creek_mcp.tools.journal import journal_staged_path

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.requests import Request

    from creek_mcp.httpapi.context import RequestContext

_PROBE_ID: Final[str] = "probe"
"""Any addressable id: only the inbox folder of its staged path is used."""


@dataclass(frozen=True)
class OwnJournal:
    """Where this caller's own journal entries are staged.

    Attributes:
        vault: The vault root.
        consumer: The authenticated consumer.
        allow_legacy: Whether the unscoped pre-0.16 inbox is also this
            caller's: true only with one configured consumer, the
            ``journal_fragment_ids`` rule (#2182).
    """

    vault: Path
    consumer: str
    allow_legacy: bool

    def external_id(self, origin_key: str | None) -> str | None:
        """Return the caller's ``external_id`` for a source's origin, or ``None``.

        Args:
            origin_key: The source fragment's recorded ``source.origin_key``.

        Returns:
            The staged entry's ``source_id`` when the origin is a journal entry
            in this caller's namespace and that id re-derives the exact path.
        """
        if not origin_key:
            return None
        staged = self._contained(origin_key)
        if staged is None:
            return None
        candidate = _staged_source_id(staged)
        if candidate is None:
            return None
        for scope in self._scopes():
            if (
                journal_staged_path(self.vault, candidate, consumer_scope=scope)
                == staged
            ):
                return candidate
        return None

    def _scopes(self) -> tuple[str | None, ...]:
        """The inbox scopes that are this caller's: its own, and the legacy one."""
        return (self.consumer, None) if self.allow_legacy else (self.consumer,)

    def _contained(self, origin_key: str) -> Path | None:
        """Return the staged file ``origin_key`` names, only if it is safe to read.

        ``source.origin_key`` is vault content that anyone who can write a note
        controls, so it is untrusted path input (as in the purge engine's
        ``_resolve_pointer_in_vault``). It is followed only when, as text, it
        names a plain file directly inside one of this caller's own inbox
        folders, and when that file still resolves inside the vault, so a
        symlinked inbox cannot lead out of it. Anything else -- an absolute
        path, a ``..`` segment, any other vault note -- is refused before the
        filesystem is touched.
        """
        relative = PurePosixPath(origin_key)
        if relative.is_absolute() or ".." in relative.parts:
            return None
        staged = self.vault / relative
        inboxes = {
            journal_staged_path(self.vault, _PROBE_ID, consumer_scope=scope).parent
            for scope in self._scopes()
        }
        if staged.parent not in inboxes:
            return None
        try:
            resolved = staged.resolve()
            root = self.vault.resolve()
        except (OSError, ValueError):
            return None
        return staged if resolved.is_relative_to(root) else None


def _staged_source_id(staged: Path) -> str | None:
    """Return a staged journal entry's ``source_id``, or ``None``."""
    if staged.is_symlink() or not staged.is_file():
        return None
    try:
        text = staged.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        value = frontmatter.loads(text).get("source_id")
    except FRONTMATTER_LOAD_ERRORS:
        return None
    return value if isinstance(value, str) and addressable_journal_id(value) else None


def own_journal(request: Request, vault: Path, context: RequestContext) -> OwnJournal:
    """Return the caller's journal namespace on *vault*.

    Args:
        request: The request in flight, naming the configured consumers.
        vault: The resolved vault root.
        context: The request's context, naming the authenticated consumer.

    Returns:
        The namespace.
    """
    return OwnJournal(
        vault=vault,
        consumer=context.consumer,
        allow_legacy=len(request.app.state.consumer_ids) == 1,
    )
