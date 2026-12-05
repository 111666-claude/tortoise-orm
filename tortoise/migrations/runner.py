"""Lifecycle runner for migration plans.

The runner wraps :class:`~tortoise.migrations.executor.MigrationExecutor` with
the operational guarantees called for by the migration planner:

* Every run ends in exactly one observable terminal state:
  :attr:`RunStatus.SUCCESS` (also available as the ``SUCCEEDED`` alias),
  :attr:`RunStatus.FAILED` or :attr:`RunStatus.CANCELLED`, recorded in a
  :class:`TerminalRunRecord` that is retained after the run (in-memory store
  and optional JSONL sink).
* A complete plan is pre-flight validated against the dialect *before* any
  migration executes, so a dialect/cycle failure performs no schema or
  recorder writes and is reported as ``failed`` with the full issue list.
* Cancellation is cooperative at migration-step boundaries (and hard
  ``asyncio`` cancellation is honoured as well); after cancellation no further
  step is started.
* Concurrency across independent connection jobs is bounded by a semaphore;
  permits are always released.  The runner itself opens no database
  connections, owns no caches and spawns no detached background tasks, so
  repeated runs do not accumulate resources.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tortoise.migrations.dialect import profile_for_connection
from tortoise.migrations.exceptions import (
    MigrationCancelledError,
    MigrationPlanValidationError,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tortoise.migrations.executor import MigrationExecutor, MigrationTarget


class RunStatus(str, Enum):
    """Terminal (and transient) status of a migration run."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_STATUSES


# Compatibility alias for callers that prefer the past-tense spelling.
RunStatus.SUCCEEDED = RunStatus.SUCCESS  # type: ignore[attr-defined]


TERMINAL_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.SUCCESS, RunStatus.FAILED, RunStatus.CANCELLED}
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class TerminalRunRecord:
    """Verifiable, retained record of a run's lifecycle outcome."""

    run_id: str
    status: RunStatus
    started_at: str
    finished_at: str | None = None
    dialect: str | None = None
    total_steps: int = 0
    completed_steps: int = 0
    current_step: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    issues: list[dict[str, Any]] = field(default_factory=list)
    cancelled: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        return self.status.is_terminal

    def finish(
        self,
        status: RunStatus,
        *,
        error: BaseException | None = None,
        issues: list[dict[str, Any]] | None = None,
    ) -> None:
        self.status = status
        self.finished_at = _now_iso()
        if error is not None:
            self.error_type = type(error).__name__
            self.error_message = str(error)
        if issues is not None:
            self.issues = issues
        if status is RunStatus.CANCELLED:
            self.cancelled = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status.value,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "dialect": self.dialect,
            "total_steps": self.total_steps,
            "completed_steps": self.completed_steps,
            "current_step": self.current_step,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "issues": self.issues,
            "cancelled": self.cancelled,
            "extra": self.extra,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TerminalRunRecord:
        return cls(
            run_id=data["run_id"],
            status=RunStatus(data["status"]),
            started_at=data["started_at"],
            finished_at=data.get("finished_at"),
            dialect=data.get("dialect"),
            total_steps=data.get("total_steps", 0),
            completed_steps=data.get("completed_steps", 0),
            current_step=data.get("current_step"),
            error_type=data.get("error_type"),
            error_message=data.get("error_message"),
            issues=list(data.get("issues", [])),
            cancelled=data.get("cancelled", False),
            extra=dict(data.get("extra", {})),
        )


class TerminalRecordStore:
    """Retention sink for terminal run records.

    The default store keeps records in memory for the lifetime of the runner.
    Pass ``path`` to also append each terminal record as a JSONL line (the file
    is only written when explicitly requested).
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self._records: list[TerminalRunRecord] = []
        self._by_id: dict[str, TerminalRunRecord] = {}
        self._path = Path(path) if path is not None else None

    def add(self, record: TerminalRunRecord) -> None:
        self._records.append(record)
        self._by_id[record.run_id] = record

    def record_terminal(self, record: TerminalRunRecord) -> None:
        if self._path is not None:
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record.to_dict(), sort_keys=True) + "\n")
                handle.flush()

    def all(self) -> list[TerminalRunRecord]:
        return list(self._records)

    def terminal(self) -> list[TerminalRunRecord]:
        return [record for record in self._records if record.is_terminal]

    def get(self, run_id: str) -> TerminalRunRecord | None:
        return self._by_id.get(run_id)

    def clear(self) -> None:
        self._records.clear()
        self._by_id.clear()


@dataclass(frozen=True)
class MigrationRunResult:
    """Outcome of a single :meth:`MigrationRunner.run`."""

    record: TerminalRunRecord

    @property
    def status(self) -> RunStatus:
        return self.record.status

    @property
    def succeeded(self) -> bool:
        return self.status is RunStatus.SUCCESS

    @property
    def failed(self) -> bool:
        return self.status is RunStatus.FAILED

    @property
    def cancelled(self) -> bool:
        return self.status is RunStatus.CANCELLED

    def to_dict(self) -> dict[str, Any]:
        return self.record.to_dict()


@dataclass(frozen=True)
class MigrationJob:
    """One executor-scoped migration job for :meth:`MigrationRunner.run_many`."""

    executor: MigrationExecutor
    targets: Sequence[MigrationTarget] | None = None
    direction: str = "both"
    fake: bool = False
    dry_run: bool = False
    run_id: str | None = None


# Alias for callers that name the status enum after the run lifecycle.
MigrationRunStatus = RunStatus


class MigrationRunner:
    """Run migration plans with a deterministic terminal state and cancellation.

    The runner is reusable and stateless across runs apart from its retained
    :class:`TerminalRecordStore` and the shared cancellation event.  It does not
    own the database connection — pass a configured
    :class:`~tortoise.migrations.executor.MigrationExecutor` (whose connection
    lifecycle follows the existing Tortoise shutdown semantics).
    """

    def __init__(
        self,
        *,
        max_concurrency: int = 1,
        store: TerminalRecordStore | None = None,
    ) -> None:
        if not isinstance(max_concurrency, int) or max_concurrency < 1:
            raise ValueError("max_concurrency must be a positive integer")
        self.max_concurrency = max_concurrency
        self.store = store or TerminalRecordStore()
        self._cancel_event = asyncio.Event()
        self._semaphore: asyncio.Semaphore | None = None
        self._closed = False

    # -- cancellation -------------------------------------------------------

    @property
    def cancel_event(self) -> asyncio.Event:
        return self._cancel_event

    def request_cancel(self) -> None:
        """Request cancellation of the current/next run at a step boundary."""
        self._cancel_event.set()

    # Backwards-friendly alias.
    cancel = request_cancel

    def reset_cancel(self) -> None:
        """Clear a previous cancellation request so the runner can be reused."""
        self._cancel_event.clear()

    def _get_semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_concurrency)
        return self._semaphore

    # -- lifecycle ----------------------------------------------------------

    async def run(
        self,
        executor: MigrationExecutor,
        targets: Sequence[MigrationTarget] | None = None,
        *,
        direction: str = "both",
        fake: bool = False,
        dry_run: bool = False,
        cancel_event: asyncio.Event | None = None,
        run_id: str | None = None,
    ) -> MigrationRunResult:
        """Plan, pre-flight validate and execute one executor's migrations.

        Returns a :class:`MigrationRunResult` whose ``status`` is one of
        ``success``/``failed``/``cancelled`` (the ``SUCCEEDED`` enum alias
        points at ``SUCCESS``).  Expected planning and execution errors are
        captured into the terminal record rather than raised; hard
        ``asyncio.CancelledError`` is recorded as cancelled and re-raised so
        task-level cancellation behaves normally.
        """
        if self._closed:
            raise RuntimeError("MigrationRunner has been closed")

        event = cancel_event if cancel_event is not None else self._cancel_event
        run_id = run_id or uuid.uuid4().hex
        profile = profile_for_connection(getattr(executor, "connection", None))
        record = TerminalRunRecord(
            run_id=run_id,
            status=RunStatus.RUNNING,
            started_at=_now_iso(),
            dialect=profile.name,
        )
        self.store.add(record)

        def progress(event_name: str, app_label: str, name: str) -> None:
            key = f"{app_label}.{name}"
            if event_name.endswith("start"):
                record.current_step = key
            elif event_name.endswith("done"):
                record.completed_steps += 1
                record.current_step = key
            if event.is_set():
                raise MigrationCancelledError(f"Migration run {run_id} cancelled at {key}")

        try:
            steps = await executor.plan(targets)
            record.total_steps = len(steps)
            # Atomic dialect/cycle pre-flight: raises before any DDL or recorder
            # write happens inside executor.migrate.
            await executor.preflight_plan(steps)

            if event.is_set():
                raise MigrationCancelledError(f"Migration run {run_id} cancelled before execution")

            await executor.migrate(
                targets,
                fake=fake,
                dry_run=dry_run,
                direction=direction,
                progress=progress,
                cancel_check=event.is_set,
            )
        except MigrationPlanValidationError as exc:
            record.finish(
                RunStatus.FAILED,
                error=exc,
                issues=[
                    issue.to_dict() if hasattr(issue, "to_dict") else dict(issue)
                    for issue in exc.issues
                ],
            )
            self.store.record_terminal(record)
            return MigrationRunResult(record)
        except MigrationCancelledError as exc:
            record.finish(RunStatus.CANCELLED, error=exc)
            self.store.record_terminal(record)
            return MigrationRunResult(record)
        except asyncio.CancelledError as exc:
            record.finish(RunStatus.CANCELLED, error=MigrationCancelledError(str(exc)))
            self.store.record_terminal(record)
            raise
        except Exception as exc:  # terminal state must be retained
            record.finish(RunStatus.FAILED, error=exc)
            self.store.record_terminal(record)
            return MigrationRunResult(record)

        record.completed_steps = record.total_steps if not fake else record.completed_steps
        record.current_step = None
        record.finish(RunStatus.SUCCESS)
        self.store.record_terminal(record)
        return MigrationRunResult(record)

    async def run_many(
        self,
        jobs: Sequence[MigrationJob],
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> list[MigrationRunResult]:
        """Run multiple executor jobs with concurrency bounded by
        ``max_concurrency``.

        All jobs are awaited (no detached tasks).  A cancellation request is
        observed at step boundaries by every job sharing the event.
        """
        semaphore = self._get_semaphore()
        shared_event = cancel_event if cancel_event is not None else self._cancel_event

        async def _run_job(job: MigrationJob) -> MigrationRunResult:
            async with semaphore:
                return await self.run(
                    job.executor,
                    job.targets,
                    direction=job.direction,
                    fake=job.fake,
                    dry_run=job.dry_run,
                    cancel_event=shared_event,
                    run_id=job.run_id,
                )

        return list(await asyncio.gather(*(_run_job(job) for job in jobs)))

    @property
    def last_result(self) -> MigrationRunResult | None:
        records = self.store.all()
        if not records:
            return None
        return MigrationRunResult(records[-1])

    async def aclose(self) -> None:
        """Mark the runner closed.

        The runner owns no connections or tasks; this only prevents further
        runs and releases the (per-runner) semaphore reference.  Terminal
        records remain available in :attr:`store`.
        """
        self._closed = True
        self._semaphore = None

    async def __aenter__(self) -> MigrationRunner:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()
