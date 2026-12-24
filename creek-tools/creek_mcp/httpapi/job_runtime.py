"""The in-process half of the durable job machinery: who is running what (#1966).

:mod:`creek_mcp.httpapi.jobs` is the durable half — records on disk that
outlive a process. This is the half that must *not* outlive one: the worker id
stamped on every record this process accepts, the detached tasks it is
executing, and the one-active-job-per-consumer admission rule of #1605.

It was five loose attributes on the ``/v1`` app's ``state`` until the MCP
server needed the same rule for ``creek.draft`` and ``creek.author``. Lifting
them into one object is what lets both surfaces share them rather than each
growing a copy: the ``/v1`` app builds one, and an MCP server mounted in the
same process can be handed that same instance, so a consumer running an
expensive pass through one surface is refused a second through the other.

**Loop confinement.** Every collection here is read and written on the event
loop only — admission runs under :attr:`JobRuntime.admission_lock`, and the
release callback is a task done-callback, which the loop runs. Detached worker
threads never touch them, so correctness does not lean on cross-thread ``set``
operations being atomic.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterator, Sequence


def _new_worker_id() -> str:
    """Return a fresh, process-unique worker id."""
    return uuid4().hex


@dataclass(eq=False)
class JobRuntime:
    """One process's job-execution state, shared by every surface it serves.

    Attributes:
        worker_id: Stamped on each record this process accepts. A record whose
            worker id is not this one belongs to a process that has since
            died, which is how a restart is recognised (#1605).
        admission_lock: Serialises admission so the busy check and the
            registration it guards cannot interleave.
        tasks: The detached tasks still executing. Held so they are not
            garbage-collected mid-run.
        active_job_ids: Every job id this process is executing.
        active_job_by_consumer: The one job each consumer is running.
        vault_pass_by_consumer: The subset of those jobs that are whole-vault
            pipeline passes, by consumer, so a synchronous pass can run after
            its own consumer's job rather than racing it (#2132).
        agent_pass_running: Whether a networked MCP caller's ``creek.classify``
            or ``creek.link`` is running, held by :meth:`only_vault_pass`
            (#1606).
        resume_pending: ``True`` from the moment the app starts until the
            start-up resume (#2203) has re-queued what a dead worker left.
            While it is set, a status read reports such a job ``queued``
            rather than recording it lost.
        resume_task: The start-up resume, once scheduled, so a caller can
            wait for it; ``None`` until the app starts.
        finished: How many tracked tasks have ended in this process. A
            managed vault's idle watchdog (#2204) compares it between checks,
            so a job that starts and ends between two of them still restarts
            the idle window.
        upload_drain: The one task ingesting staged uploads (#2129), while it
            runs. One for the whole process, never one per upload: each
            upload waiting on the content lock in its own thread would fill
            the pool every request's write shares.
        upload_generation: Raised each time an upload is staged, so a drain
            that found nothing left can tell whether one arrived meanwhile.
        staged_job_ids: The held upload jobs whose item is known to have
            reached the store. The drain settles any of them whose item an
            erasure has since removed; a job still being staged is not in it,
            so its not-yet-written item is never mistaken for a removed one.
    """

    worker_id: str = field(default_factory=_new_worker_id)
    admission_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    active_job_ids: set[str] = field(default_factory=set)
    active_job_by_consumer: dict[str, str] = field(default_factory=dict)
    vault_pass_by_consumer: dict[str, asyncio.Task[Any]] = field(default_factory=dict)
    agent_pass_running: bool = False
    resume_pending: bool = False
    resume_task: asyncio.Task[None] | None = None
    finished: int = 0
    upload_drain: asyncio.Task[None] | None = None
    upload_generation: int = 0
    staged_job_ids: set[str] = field(default_factory=set)

    @property
    def quiescent(self) -> bool:
        """Whether nothing is running, queued or waiting to resume here (#2204).

        Returns:
            ``True`` only when no task is held, no job id is active and the
            start-up resume has settled.
        """
        return not (self.tasks or self.active_job_ids or self.resume_pending)

    def busy(self, consumer: str) -> bool:
        """Return whether *consumer* already has a job running here.

        Args:
            consumer: The caller's identity.

        Returns:
            ``True`` when a second long call must be refused.
        """
        return consumer in self.active_job_by_consumer

    @contextmanager
    def only_vault_pass(self) -> Iterator[bool]:
        """Hold the one slot a networked MCP caller's whole-vault pass runs in.

        Vault-wide, not per consumer: two agents may not each start one, and
        neither may start one beside a ``/v1`` pass job of this process. The
        check and the claim have no ``await`` between them, so on the event
        loop they cannot interleave with another call's. ``/v1`` admission does
        not read the slot and is unchanged.

        Yields:
            ``True`` when the caller holds the slot, which is freed however the
            block ends; ``False`` when a pass is already running.
        """
        if self.agent_pass_running or self.vault_pass_by_consumer:
            yield False
            return
        self.agent_pass_running = True
        try:
            yield True
        finally:
            self.agent_pass_running = False

    def track(
        self,
        consumer: str,
        job_id: str,
        task: asyncio.Task[Any],
        *,
        vault_pass: bool = False,
    ) -> None:
        """Register *task* as *consumer*'s active job until it finishes.

        Call under :attr:`admission_lock`, after :meth:`busy` said no.

        Args:
            consumer: The caller the job is bound to.
            job_id: The durable record's id.
            task: The task executing the job.
            vault_pass: Whether the job is a whole-vault pipeline pass, which
                :meth:`settle_vault_pass` lets a synchronous pass wait for.
        """
        self.track_in_order(consumer, (job_id,), task, vault_pass=vault_pass)

    def track_in_order(
        self,
        consumer: str,
        job_ids: Sequence[str],
        task: asyncio.Task[Any],
        *,
        vault_pass: bool = False,
    ) -> None:
        """Register *task*, which runs *job_ids* one after another, for *consumer*.

        The start-up resume (#2203) hands one consumer's unfinished jobs to a
        single task, in the order they were admitted, so the consumer still
        has one active pass. Every id counts as executed here until the task
        ends, so a status read reports a job waiting its turn ``queued``.
        Call under :attr:`admission_lock`, after :meth:`busy` said no.

        Args:
            consumer: The caller the jobs are bound to.
            job_ids: The durable records' ids, first to run first; not empty.
            task: The task executing them.
            vault_pass: Whether the jobs are whole-vault pipeline passes.
        """
        self.tasks.add(task)
        self.active_job_ids.update(job_ids)
        self.active_job_by_consumer[consumer] = job_ids[0]
        if vault_pass:
            self.vault_pass_by_consumer[consumer] = task
        task.add_done_callback(
            partial(self._release, consumer=consumer, job_ids=tuple(job_ids))
        )

    def hold_staged_upload(self, job_id: str) -> None:
        """Count *job_id* as executed here, before it is staged (#2129).

        Outside the one-active-job rule, on purpose: a consumer importing a
        folder stages many uploads while a pass runs, and refusing the second
        would put back the ``503`` staging exists to remove.

        Args:
            job_id: The staged upload's job id.
        """
        self.active_job_ids.add(job_id)

    def note_staged_upload(self, job_id: str) -> None:
        """Record that held *job_id*'s item is now in the store.

        Args:
            job_id: The staged upload's job id, already held.
        """
        self.staged_job_ids.add(job_id)

    def release_staged_upload(self, job_id: str) -> None:
        """Forget *job_id*: its upload was not staged, or has finished.

        Args:
            job_id: The staged upload's job id.
        """
        self.active_job_ids.discard(job_id)
        self.staged_job_ids.discard(job_id)

    def ensure_upload_drain(
        self, start: Callable[[], Coroutine[Any, Any, None]]
    ) -> None:
        """Note a newly staged upload and start the drain unless it is running.

        Raising :attr:`upload_generation` first is what keeps a drain that is
        about to stop from stranding the new upload: it re-reads the store when
        the generation moved. A drain that has already returned is ``done``
        here, since nothing runs between its last check and its return.

        Args:
            start: Builds the drain's coroutine, called only if one is started.
        """
        self.upload_generation += 1
        if self.upload_drain is not None and not self.upload_drain.done():
            return
        task = asyncio.create_task(start())
        self.upload_drain = task
        self.tasks.add(task)
        task.add_done_callback(self._forget_upload_drain)

    def _forget_upload_drain(self, task: asyncio.Task[Any]) -> None:
        """Forget a finished drain, retrieving its exception as `_release` does."""
        if not task.cancelled():
            task.exception()
        self.tasks.discard(task)
        self.finished += 1
        if self.upload_drain is task:
            self.upload_drain = None

    async def settle_vault_pass(self, consumer: str, timeout: float) -> None:
        """Wait, at most *timeout* seconds, for *consumer*'s own vault-pass job.

        Without this a synchronous pass sent after a detached one raced it for
        the vault content lock, so which ran first — and whether the consumer's
        next long request met the one-active-job refusal — was decided by
        thread scheduling (#2132). Waiting first makes a consumer's passes run
        in the order it sent them. The wait never cancels the job, and on
        timeout the caller proceeds exactly as it did before: the content lock
        still bounds it.

        Determinism: :meth:`_release` was registered on the task before this
        wait's own callback, and the loop runs a task's callbacks in order, so
        once the job is done its admission slot is already free when this
        returns.

        Args:
            consumer: The caller about to run a synchronous pass.
            timeout: The longest wait, in seconds.
        """
        task = self.vault_pass_by_consumer.get(consumer)
        if task is None:
            return
        await asyncio.wait({task}, timeout=timeout)

    def _release(
        self, task: asyncio.Task[Any], *, consumer: str, job_ids: tuple[str, ...]
    ) -> None:
        """Forget a finished task and free its consumer's admission slot.

        A detached task's outcome has already been recorded on disk by the
        worker, and nobody awaits it, so its exception is retrieved here —
        otherwise the loop would log "exception was never retrieved" for a
        failure that is already reported as the job's ``failed`` state.
        """
        if not task.cancelled():
            task.exception()
        self.tasks.discard(task)
        self.finished += 1
        self.active_job_ids.difference_update(job_ids)
        if self.active_job_by_consumer.get(consumer) == job_ids[0]:
            del self.active_job_by_consumer[consumer]
        if self.vault_pass_by_consumer.get(consumer) is task:
            del self.vault_pass_by_consumer[consumer]
