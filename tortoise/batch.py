"""
Transactional bulk write operations.

Unlike :meth:`Model.bulk_create` / :meth:`Model.bulk_update`, which publish
per-row ``post_save`` signals while earlier rows may already be committed, the
:func:`bulk_save` entry point in this module:

* runs the whole operation inside one transaction (or a savepoint when called
  inside an existing transaction), so a failed row never leaves committed
  siblings behind;
* collects every success and failure instead of raising on the first error;
* suppresses the regular per-row ``pre_save`` / ``post_save`` signals and
  dispatches a single ``pre_bulk_save`` / ``post_bulk_save`` summary signal,
  the completion signal only being published after the commit succeeded;
* reports failures with a stable :class:`RowLocator` (input index + primary key
  when available) and restores the uncommitted instances;
* streams the input in bounded chunks and refuses over-limit inputs without
  materialising them;
* supports idempotent retries and cancellation through an optional
  idempotency key handled by a swappable :class:`BatchStore`.

The pre-existing ``save()``, ``QuerySet.update()``, ``bulk_create()`` and
``bulk_update()`` APIs are unchanged.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from tortoise.exceptions import (
    BaseORMException,
    ParamsError,
    TransactionManagementError,
    UnSupportedError,
)
from tortoise.signals import Signals
from tortoise.transactions import in_transaction

if TYPE_CHECKING:
    from tortoise.backends.base.client import BaseDBAsyncClient
    from tortoise.models import Model

#: When ``bulk_save`` is called without an explicit ``max_rows``, inputs larger
#: than this are rejected instead of being buffered in memory.
DEFAULT_MAX_ROWS = 10_000

#: Number of completed batch results kept by the default in-memory
#: :class:`BatchStore` before the oldest entries are evicted.
DEFAULT_STORE_LIMIT = 1000

#: Set while a ``bulk_save`` operation is running. Per-row save listeners check
#: it to stay silent; batch-level listeners are dispatched explicitly instead.
_bulk_save_active: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "tortoise_bulk_save_active", default=False
)


class BatchStatus(str, Enum):
    """Lifecycle status of a bulk operation (or a single row within it).

    The string values are stable so results can be serialized across the
    upgrade window and compared by callers that don't import the enum.
    """

    #: The row/operation was written and its transaction committed.
    SUCCESS = "success"
    #: The row write failed; its savepoint (and the whole operation on
    #: cancellation) was rolled back, nothing was committed.
    FAILED = "failed"
    #: The operation was cancelled before its transaction committed.
    CANCELLED = "cancelled"
    #: The same idempotency key was submitted again; the stored result of the
    #: first submission is returned unchanged.
    DUPLICATE = "duplicate"


class BatchError(BaseORMException):
    """Base class for errors raised by the bulk operation API."""


class BatchSizeError(BatchError):
    """Raised when an input stream exceeds the configured row limit.

    The stream is abandoned without being materialised, keeping memory bounded.
    """


@dataclass(frozen=True)
class RowLocator:
    """Stable pointer to a row inside a bulk operation.

    ``index`` is always available (the zero-based position in the submitted
    iterable). ``pk`` is ``None`` until the instance has a primary key value,
    which makes locators useful both before and after persistence. Both fields
    are plain JSON-serialisable values.
    """

    index: int
    pk: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "pk": self.pk}


@dataclass(frozen=True)
class BatchRow:
    """Outcome of a single row inside a :class:`BatchResult`."""

    locator: RowLocator
    status: BatchStatus
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is BatchStatus.SUCCESS

    def to_dict(self) -> dict[str, Any]:
        return {
            "locator": self.locator.to_dict(),
            "status": self.status.value,
            "error": self.error,
        }


@dataclass(frozen=True)
class BatchResult:
    """Summary returned by :func:`bulk_save`.

    Truthiness reports the overall outcome directly, so callers don't need to
    know about the internal transaction/savepoint steps::

        result = await Model.bulk_save_rows(rows, idempotency_key="req-1")
        if result:
            ...  # every row committed
        else:
            for row in result.failed_rows:
                fix(row.locator)
    """

    model: str
    status: BatchStatus
    total: int
    rows: tuple[BatchRow, ...] = ()
    idempotency_key: str | None = None

    def __bool__(self) -> bool:
        return self.status is BatchStatus.SUCCESS and not self.failed_rows

    @property
    def succeeded(self) -> tuple[BatchRow, ...]:
        return tuple(row for row in self.rows if row.status is BatchStatus.SUCCESS)

    @property
    def failed_rows(self) -> tuple[BatchRow, ...]:
        return tuple(row for row in self.rows if row.status is BatchStatus.FAILED)

    @property
    def cancelled_rows(self) -> tuple[BatchRow, ...]:
        return tuple(row for row in self.rows if row.status is BatchStatus.CANCELLED)

    @property
    def success_count(self) -> int:
        return len(self.succeeded)

    @property
    def failure_count(self) -> int:
        return len(self.failed_rows)

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable representation, stable across process restarts."""
        return {
            "model": self.model,
            "status": self.status.value,
            "total": self.total,
            "idempotency_key": self.idempotency_key,
            "rows": [row.to_dict() for row in self.rows],
        }


@dataclass
class BatchOperation:
    """The live description handed to ``pre_bulk_save`` listeners.

    Listeners may set :attr:`cancel` to ``True`` to abort the operation before
    any row is written; the transaction is then rolled back and a cancelled
    :class:`BatchResult` is returned.
    """

    model: type[Model]
    objects: tuple[Model, ...]
    idempotency_key: str | None
    batch_size: int | None
    max_rows: int
    cancel: bool = False
    reason: str | None = None


@runtime_checkable
class BatchStore(Protocol):
    """Storage for idempotent bulk-operation results.

    Implementations only need to provide an async getter and setter keyed by
    the idempotency key. Returning ``None`` from ``get`` means the key was
    never seen (or its entry expired); the operation then runs normally.
    """

    async def aget(self, key: str) -> BatchResult | None: ...

    async def aset(self, key: str, result: BatchResult) -> None: ...


class InMemoryBatchStore:
    """Process-local :class:`BatchStore` bounded by an LRU eviction policy.

    This default keeps memory bounded regardless of how many idempotency keys
    are submitted. For cross-process idempotency (multiple workers, restarts
    during the upgrade window) provide a custom store backed by Redis or a
    database table implementing the same two coroutines.
    """

    def __init__(self, limit: int = DEFAULT_STORE_LIMIT) -> None:
        if limit <= 0:
            raise ParamsError("InMemoryBatchStore limit must be a positive integer")
        self._limit = limit
        self._data: OrderedDict[str, BatchResult] = OrderedDict()
        self._lock = asyncio.Lock()

    async def aget(self, key: str) -> BatchResult | None:
        async with self._lock:
            result = self._data.get(key)
            if result is not None:
                self._data.move_to_end(key)
            return result

    async def aset(self, key: str, result: BatchResult) -> None:
        async with self._lock:
            self._data[key] = result
            self._data.move_to_end(key)
            while len(self._data) > self._limit:
                self._data.popitem(last=False)

    def clear(self) -> None:
        """Drop every stored result (mainly useful in tests)."""
        self._data.clear()


#: Process-wide default store, used when ``bulk_save`` gets an idempotency key
#: without an explicit ``store``.
default_store = InMemoryBatchStore()


def make_idempotency_key(prefix: str, *parts: Any) -> str:
    """Build a stable idempotency key from arbitrary JSON-serialisable parts."""
    payload = json.dumps(parts, default=str, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{prefix}:{digest}" if prefix else digest


def is_bulk_save_active() -> bool:
    """Return ``True`` while per-row signals are suppressed for a bulk op."""
    return _bulk_save_active.get()


async def _dispatch_batch_signal(model: type[Model], signal: Signals, *args: Any) -> None:
    listeners = model._listeners.get(signal, {}).get(model, [])
    await asyncio.gather(*(listener(model, *args) for listener in listeners))


async def _materialize(objects: Iterable[Model], max_rows: int) -> tuple[list[Model], bool]:
    """Buffer the input up to ``max_rows``, rejecting over-limit streams.

    Returns the buffered instances and whether the limit was exceeded. The
    check happens while streaming so a huge generator is never fully loaded
    into memory.
    """
    buffered: list[Model] = []
    for index, instance in enumerate(objects):
        if index >= max_rows:
            return buffered, True
        buffered.append(instance)
    return buffered, False


def _locator(instance: Model, index: int) -> RowLocator:
    pk = instance.pk
    return RowLocator(index=index, pk=pk if pk is not None else None)


def _restore_uncommitted(instance: Model) -> None:
    """Undo the in-memory state a rolled-back ``save()`` may have set."""
    object.__setattr__(instance, "_saved_in_db", False)


async def _write_one(
    instance: Model,
    index: int,
    db: BaseDBAsyncClient,
) -> BatchRow:
    """Write a single row in its own savepoint and classify the outcome.

    Ordinary row failures (constraint violations, validation errors, ...) are
    reverted by the savepoint and returned as :attr:`BatchStatus.FAILED`. A
    :class:`TransactionManagementError` means the surrounding transaction
    itself is unusable, so it is re-raised to force the outer rollback instead
    of pretending the remaining rows could still succeed.
    """
    locator = _locator(instance, index)
    try:
        async with in_transaction(connection_name=db.connection_name):
            # The nested context is a savepoint: only this row is undone on
            # failure, the surrounding bulk transaction stays usable.
            await instance.save(using_db=db)
    except TransactionManagementError:
        raise
    except Exception as exc:  # every ordinary failure becomes a result row
        _restore_uncommitted(instance)
        return BatchRow(locator=locator, status=BatchStatus.FAILED, error=str(exc) or repr(exc))
    return BatchRow(locator=locator, status=BatchStatus.SUCCESS)


def _cancelled_result(
    model: type[Model],
    total: int,
    rows: Iterable[BatchRow],
    idempotency_key: str | None,
) -> BatchResult:
    return BatchResult(
        model=model._meta.full_name,
        status=BatchStatus.CANCELLED,
        total=total,
        rows=tuple(rows),
        idempotency_key=idempotency_key,
    )


async def bulk_save(
    model: type[Model],
    objects: Iterable[Model],
    *,
    batch_size: int | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    idempotency_key: str | None = None,
    store: BatchStore | None = None,
    using_db: BaseDBAsyncClient | None = None,
    cancel: bool = False,
) -> BatchResult:
    """Create or update many instances inside one transaction.

    Each instance is written with the regular :meth:`Model.save` semantics
    (insert when it has no persisted row, update otherwise) but:

    * the whole call runs in one transaction — failed rows are reverted via
      savepoints and nothing is visible to other sessions until the commit;
    * per-row ``pre_save``/``post_save`` signals are suppressed and replaced
      by a single ``pre_bulk_save`` / ``post_bulk_save`` pair, with the
      completion signal only firing after a successful commit;
    * failures are collected into :class:`BatchRow` entries carrying a stable
      :class:`RowLocator` instead of aborting the call;
    * a duplicate submission carrying the same ``idempotency_key`` returns the
      stored result of the first one without writing anything again;
    * ``cancel=True`` (or a ``pre_bulk_save`` listener cancelling the
      operation) rolls everything back and returns a
      :attr:`BatchStatus.CANCELLED` result.

    :param model: The model class the instances belong to.
    :param objects: Instances to create or update. Streamed in bounded chunks;
        iterables longer than ``max_rows`` raise :class:`BatchSizeError`
        without being fully materialised.
    :param batch_size: Optional chunk size used while streaming the input.
        Purely a memory/throughput knob — every chunk still shares the one
        transaction.
    :param max_rows: Hard upper bound on accepted rows. Defaults to
        :data:`DEFAULT_MAX_ROWS`.
    :param idempotency_key: When provided, repeat submissions short-circuit to
        the stored :class:`BatchResult` instead of re-executing the writes.
    :param store: Custom :class:`BatchStore` for idempotency records; defaults
        to a process-local bounded LRU store.
    :param using_db: Specific DB connection to use instead of the model's
        write connection.
    :param cancel: Request cancellation before any row is written. Useful when
        cancelling a previously scheduled submission through the same entry
        point.
    :raises BatchSizeError: If more than ``max_rows`` instances are supplied.
    :raises ParamsError: For invalid arguments.
    :raises UnSupportedError: If the chosen backend has no transactions.
    """
    if max_rows <= 0:
        raise ParamsError("max_rows must be a positive integer")
    if batch_size is not None and batch_size <= 0:
        raise ParamsError("batch_size must be a positive integer or None")
    if not isinstance(objects, Iterable):
        raise ParamsError("bulk_save objects must be an iterable of model instances")

    db = using_db or model._choose_db(True)
    if not db.capabilities.supports_transactions:
        raise UnSupportedError(
            f"Backend '{db.capabilities.dialect}' does not support transactions, "
            "bulk_save requires transactional semantics"
        )

    if idempotency_key is not None:
        active_store = store or default_store
        existing = await active_store.aget(idempotency_key)
        if existing is not None:
            return BatchResult(
                model=existing.model,
                status=BatchStatus.DUPLICATE,
                total=existing.total,
                rows=existing.rows,
                idempotency_key=idempotency_key,
            )
    else:
        active_store = None

    buffered, overflowed = await _materialize(objects, max_rows)
    if overflowed:
        raise BatchSizeError(
            f"bulk_save received more than {max_rows} rows; raise max_rows explicitly "
            "or split the input into smaller batches"
        )

    total = len(buffered)
    tuple_objects = tuple(buffered)
    operation = BatchOperation(
        model=model,
        objects=tuple_objects,
        idempotency_key=idempotency_key,
        batch_size=batch_size,
        max_rows=max_rows,
        cancel=cancel,
    )

    if cancel:
        operation.reason = "cancelled by caller before execution"

    token = _bulk_save_active.set(True)
    try:
        if not cancel:
            await _dispatch_batch_signal(model, Signals.pre_bulk_save, operation)

        if operation.cancel:
            # No rows may have been written yet; still open a transaction so
            # the "nothing committed" guarantee is backed by the backend.
            async with in_transaction(connection_name=db.connection_name):
                pass
            result = _cancelled_result(
                model,
                total,
                (
                    BatchRow(
                        locator=_locator(instance, index),
                        status=BatchStatus.CANCELLED,
                        error=operation.reason,
                    )
                    for index, instance in enumerate(tuple_objects)
                ),
                idempotency_key,
            )
            if active_store is not None:
                await active_store.aset(idempotency_key, result)  # type: ignore[arg-type]
            return result

        row_results: list[BatchRow] = []
        async with in_transaction(connection_name=db.connection_name) as connection:
            index = 0
            for chunk in _chunks(tuple_objects, batch_size):
                for instance in chunk:
                    row_results.append(await _write_one(instance, index, connection))
                    index += 1

        result = BatchResult(
            model=model._meta.full_name,
            status=BatchStatus.SUCCESS
            if all(row.ok for row in row_results)
            else BatchStatus.FAILED,
            total=total,
            rows=tuple(row_results),
            idempotency_key=idempotency_key,
        )
        # Completion signal only after the outer transaction actually
        # committed; an exception here propagates and skips the store write.
        await _dispatch_batch_signal(model, Signals.post_bulk_save, result)
    finally:
        _bulk_save_active.reset(token)

    if active_store is not None:
        await active_store.aset(idempotency_key, result)  # type: ignore[arg-type]
    return result


def _chunks(items: tuple[Model, ...], batch_size: int | None) -> Iterable[tuple[Model, ...]]:
    if not batch_size:
        yield items
        return
    for start in range(0, len(items), batch_size):
        yield items[start : start + batch_size]


async def abort_bulk(
    model: type[Model],
    idempotency_key: str,
    *,
    store: BatchStore | None = None,
) -> BatchResult:
    """Cancel a not-yet-committed bulk operation by its idempotency key.

    If the key already has a terminal result (a finished or cancelled
    submission), the stored result is returned unchanged — a cancellation can
    never undo a commit. Otherwise a cancelled :class:`BatchResult` is recorded
    under the key, so any later :func:`bulk_save` retry with the same key
    resolves to :attr:`BatchStatus.DUPLICATE` instead of writing rows.
    """
    if not idempotency_key:
        raise ParamsError("abort_bulk requires an idempotency_key")
    active_store = store or default_store
    existing = await active_store.aget(idempotency_key)
    if existing is not None:
        return BatchResult(
            model=existing.model,
            status=BatchStatus.DUPLICATE,
            total=existing.total,
            rows=existing.rows,
            idempotency_key=idempotency_key,
        )

    result = _cancelled_result(model, 0, (), idempotency_key)
    await active_store.aset(idempotency_key, result)
    return result


async def iter_bulk_save(
    model: type[Model],
    objects: Iterable[Model],
    *,
    batch_size: int = 100,
    max_rows: int = DEFAULT_MAX_ROWS,
    idempotency_key: str | None = None,
    store: BatchStore | None = None,
    using_db: BaseDBAsyncClient | None = None,
) -> AsyncIterator[BatchResult]:
    """Stream very large inputs as several bounded :func:`bulk_save` calls.

    Each chunk gets its own transaction and its own derived idempotency key
    (when one is supplied), so memory stays at ``batch_size`` while every chunk
    keeps the transactional, signal and idempotency guarantees of
    :func:`bulk_save`. A failed chunk does not stop later chunks; inspect each
    yielded :class:`BatchResult`.
    """
    if batch_size <= 0:
        raise ParamsError("batch_size must be a positive integer")

    seen = 0
    chunk_index = 0
    pending: list[Model] = []
    for instance in objects:
        pending.append(instance)
        seen += 1
        if seen > max_rows:
            raise BatchSizeError(f"iter_bulk_save stream exceeded max_rows={max_rows}")
        if len(pending) == batch_size:
            yield await _run_chunk(
                model,
                pending,
                chunk_index,
                idempotency_key,
                store,
                using_db,
            )
            pending = []
            chunk_index += 1

    if pending:
        yield await _run_chunk(
            model,
            pending,
            chunk_index,
            idempotency_key,
            store,
            using_db,
        )


async def _run_chunk(
    model: type[Model],
    pending: list[Model],
    chunk_index: int,
    idempotency_key: str | None,
    store: BatchStore | None,
    using_db: BaseDBAsyncClient | None,
) -> BatchResult:
    chunk_key = (
        make_idempotency_key(idempotency_key, chunk_index) if idempotency_key is not None else None
    )
    return await bulk_save(
        model,
        pending,
        batch_size=None,
        max_rows=len(pending),
        idempotency_key=chunk_key,
        store=store,
        using_db=using_db,
    )


# Re-exported for callers that only import from this module.
__all__ = [
    "DEFAULT_MAX_ROWS",
    "DEFAULT_STORE_LIMIT",
    "BatchError",
    "BatchOperation",
    "BatchResult",
    "BatchRow",
    "BatchSizeError",
    "BatchStatus",
    "BatchStore",
    "InMemoryBatchStore",
    "RowLocator",
    "abort_bulk",
    "bulk_save",
    "default_store",
    "is_bulk_save_active",
    "iter_bulk_save",
    "make_idempotency_key",
]
