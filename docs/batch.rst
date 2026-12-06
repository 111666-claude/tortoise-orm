=====
Batch
=====

Transactional bulk writes with a single summary result.

The regular :meth:`~tortoise.models.Model.bulk_create` and
:meth:`~tortoise.models.Model.bulk_update` methods stay available unchanged,
but they publish per-row ``post_save`` signals while earlier rows may already
be committed. The :func:`~tortoise.batch.bulk_save` entry point (also exposed
as :meth:`Model.bulk_save_rows() <tortoise.models.Model.bulk_save_rows>`)
adds stricter semantics for business-layer batch operations:

* the whole operation runs in one transaction (a savepoint when called inside
  an existing transaction), so a failed row never leaves committed siblings;
* successes and failures are collected into one
  :class:`~tortoise.batch.BatchResult` instead of raising on the first error;
* per-row ``pre_save``/``post_save`` signals are suppressed and replaced by a
  single ``pre_bulk_save``/``post_bulk_save`` pair — the completion signal is
  only dispatched after the commit succeeded;
* every failure carries a stable :class:`~tortoise.batch.RowLocator` (input
  index plus primary key when known), and failed instances are restored to
  their uncommitted state;
* inputs larger than ``max_rows`` are rejected while streaming, without being
  fully materialised;
* an optional idempotency key makes duplicate submissions return the stored
  result instead of writing the rows twice.

Basic usage
===========

.. code-block:: python3

    result = await Tournament.bulk_save_rows(
        [Tournament(name="A"), Tournament(name="B")],
        idempotency_key="request-123",
    )
    if result:
        print(f"committed {result.success_count} rows")
    else:
        for row in result.failed_rows:
            print(row.locator.index, row.locator.pk, row.error)

The result is truthy only when the transaction committed and every row
succeeded, so callers can judge the outcome without knowing about the internal
savepoints.

Cancellation
============

Cancellation is expressed through the same entry point so that success,
cancellation and duplicate submissions remain distinguishable:

.. code-block:: python3

    cancelled = await Tournament.bulk_save_rows(rows, cancel=True,
                                               idempotency_key="request-123")
    # or, before the operation ever ran:
    cancelled = await Tournament.abort_bulk("request-123")

A later submission with the same idempotency key then resolves to
:attr:`~tortoise.batch.BatchStatus.DUPLICATE` instead of writing rows.

Streaming very large inputs
===========================

:func:`~tortoise.batch.iter_bulk_save` splits a large iterable into bounded
chunks, each with its own transaction and derived idempotency key:

.. code-block:: python3

    async for chunk_result in iter_bulk_save(Tournament, rows, batch_size=500):
        if not chunk_result:
            ...  # handle the failed chunk, later chunks still run

API
===

.. automodule:: tortoise.batch
    :members:
    :undoc-members:
    :show-inheritance:
