import pytest

from tests.testmodels import BatchRowModel, UniqueName
from tortoise.batch import (
    DEFAULT_MAX_ROWS,
    BatchResult,
    BatchRow,
    BatchSizeError,
    BatchStatus,
    BatchStore,
    InMemoryBatchStore,
    RowLocator,
    abort_bulk,
    bulk_save,
    is_bulk_save_active,
    iter_bulk_save,
    make_idempotency_key,
)
from tortoise.contrib.test import requireCapability
from tortoise.exceptions import ParamsError, UnSupportedError
from tortoise.signals import Signals, post_bulk_save, post_save, pre_bulk_save, pre_save


@pytest.fixture
def store():
    return InMemoryBatchStore(limit=10)


@pytest.mark.asyncio
async def test_bulk_save_mixed_insert_and_update(db_truncate):
    await UniqueName.create(id=1, name="old")
    existing = await UniqueName.get(pk=1)
    existing.name = "updated"

    result = await UniqueName.bulk_save_rows(
        [existing, UniqueName(id=2, name="new"), UniqueName(id=3, name="another")]
    )

    assert isinstance(result, BatchResult)
    assert result
    assert result.status is BatchStatus.SUCCESS
    assert result.total == 3
    assert result.success_count == 3
    assert result.failure_count == 0
    assert [row.locator.index for row in result.rows] == [0, 1, 2]
    assert [row.locator.pk for row in result.rows] == [1, 2, 3]
    assert all(row.ok for row in result.rows)
    assert await UniqueName.all().count() == 3
    assert (await UniqueName.get(pk=1)).name == "updated"


@pytest.mark.asyncio
async def test_bulk_save_empty_input(db_truncate):
    result = await BatchRowModel.bulk_save_rows([])
    assert result
    assert result.status is BatchStatus.SUCCESS
    assert result.total == 0
    assert result.rows == ()


@requireCapability(supports_transactions=True, dialect="sqlite")
@pytest.mark.asyncio
async def test_bulk_save_failure_collects_locator_and_rolls_back_row(db_truncate):
    await UniqueName.create(id=1, name="taken")
    good = UniqueName(id=2, name="good")
    bad = UniqueName(id=3, name="taken")  # unique violation

    result = await UniqueName.bulk_save_rows([good, bad])

    assert not result
    assert result.status is BatchStatus.FAILED
    assert result.success_count == 1
    failed = result.failed_rows
    assert len(failed) == 1
    row = failed[0]
    assert isinstance(row, BatchRow)
    assert row.status is BatchStatus.FAILED
    assert row.locator == RowLocator(index=1, pk=3)
    assert row.error and "UNIQUE" in row.error.upper()
    # sibling row committed in the same outer transaction
    assert await UniqueName.filter(pk=2).exists()
    # failed row left no committed data and the instance is restored
    assert not await UniqueName.filter(pk=3).exists()
    assert bad._saved_in_db is False


@requireCapability(supports_transactions=True, dialect="sqlite")
@pytest.mark.asyncio
async def test_bulk_save_rolls_back_when_outer_transaction_fails(db_truncate):
    from tortoise.transactions import in_transaction

    with pytest.raises(RuntimeError):
        async with in_transaction():
            await BatchRowModel.bulk_save_rows(
                [BatchRowModel(id=1, name="a"), BatchRowModel(id=2, name="b")]
            )
            raise RuntimeError("boom")

    assert await BatchRowModel.all().count() == 0


@pytest.mark.asyncio
async def test_bulk_save_suppresses_row_signals_and_emits_one_batch_pair(db_truncate):
    row_events = []
    batch_events = []

    @pre_save(UniqueName)
    async def row_pre(sender, instance, using_db, update_fields):
        row_events.append(instance.pk)

    @post_save(UniqueName)
    async def row_post(sender, instance, created, using_db, update_fields):
        row_events.append(instance.pk)

    @pre_bulk_save(UniqueName)
    async def batch_pre(sender, operation):
        batch_events.append(("pre", len(operation.objects), is_bulk_save_active()))

    @post_bulk_save(UniqueName)
    async def batch_post(sender, result):
        batch_events.append(("post", result.status.value))

    try:
        result = await UniqueName.bulk_save_rows(
            [UniqueName(id=1, name="a"), UniqueName(id=2, name="b")]
        )
        assert result
        assert row_events == []
        assert batch_events == [("pre", 2, True), ("post", "success")]
        # regular single-row save keeps emitting per-row signals
        row_events.clear()
        await UniqueName.create(id=3, name="c")
        assert row_events == [3, 3]
    finally:
        UniqueName._listeners[Signals.pre_save].pop(UniqueName, None)
        UniqueName._listeners[Signals.post_save].pop(UniqueName, None)
        UniqueName._listeners[Signals.pre_bulk_save].pop(UniqueName, None)
        UniqueName._listeners[Signals.post_bulk_save].pop(UniqueName, None)


@pytest.mark.asyncio
async def test_bulk_save_no_completion_signal_on_failed_commit(db_truncate):
    completed = []

    @post_bulk_save(UniqueName)
    async def batch_post(sender, result):
        completed.append(result.status.value)

    try:
        await UniqueName.bulk_save_rows(
            [UniqueName(id=1, name="dup"), UniqueName(id=2, name="dup")]
        )
        # even with collected row failures, the outer transaction commits and
        # exactly one completion summary is published
        assert completed == ["failed"]
    finally:
        UniqueName._listeners[Signals.post_bulk_save].pop(UniqueName, None)


@pytest.mark.asyncio
async def test_bulk_save_cancel_argument_writes_nothing(db_truncate):
    result = await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=1, name="a"), BatchRowModel(id=2, name="b")], cancel=True
    )
    assert result.status is BatchStatus.CANCELLED
    assert not result
    assert result.total == 2
    assert all(row.status is BatchStatus.CANCELLED for row in result.rows)
    assert await BatchRowModel.all().count() == 0


@pytest.mark.asyncio
async def test_bulk_save_cancel_via_listener(db_truncate):
    async def canceller(sender, operation):
        operation.cancel = True
        operation.reason = "blocked by listener"

    BatchRowModel.register_listener(Signals.pre_bulk_save, canceller)
    try:
        result = await BatchRowModel.bulk_save_rows([BatchRowModel(id=1, name="a")])
        assert result.status is BatchStatus.CANCELLED
        assert result.rows[0].error == "blocked by listener"
        assert await BatchRowModel.all().count() == 0
    finally:
        BatchRowModel._listeners[Signals.pre_bulk_save][BatchRowModel].remove(canceller)


@pytest.mark.asyncio
async def test_bulk_save_idempotent_duplicate_skips_second_write(db_truncate, store):
    key = make_idempotency_key("request", 7)
    first = await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=1, name="first")], idempotency_key=key, store=store
    )
    assert first.status is BatchStatus.SUCCESS

    duplicate = await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=2, name="second")], idempotency_key=key, store=store
    )
    assert duplicate.status is BatchStatus.DUPLICATE
    assert duplicate.idempotency_key == key
    assert duplicate.total == first.total
    assert duplicate.rows == first.rows
    # the second submission's objects never reached the database
    assert await BatchRowModel.all().count() == 1
    assert not await BatchRowModel.filter(pk=2).exists()


@pytest.mark.asyncio
async def test_bulk_save_failed_result_is_also_idempotent(db_truncate, store):
    key = "failed-request"
    first = await UniqueName.bulk_save_rows(
        [UniqueName(id=1, name="x"), UniqueName(id=2, name="x")],
        idempotency_key=key,
        store=store,
    )
    assert first.status is BatchStatus.FAILED

    duplicate = await UniqueName.bulk_save_rows(
        [UniqueName(id=3, name="y")], idempotency_key=key, store=store
    )
    assert duplicate.status is BatchStatus.DUPLICATE
    assert duplicate.failure_count == 1
    assert not await UniqueName.filter(pk=3).exists()


@pytest.mark.asyncio
async def test_abort_bulk_records_cancellation_and_blocks_later_submit(db_truncate, store):
    key = "abortable"
    cancelled = await abort_bulk(BatchRowModel, key, store=store)
    assert cancelled.status is BatchStatus.CANCELLED
    assert cancelled.idempotency_key == key

    later = await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=1, name="a")], idempotency_key=key, store=store
    )
    assert later.status is BatchStatus.DUPLICATE
    assert await BatchRowModel.all().count() == 0

    # aborting a finished submission cannot undo the commit
    done_key = "done"
    await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=9, name="z")], idempotency_key=done_key, store=store
    )
    repeat = await abort_bulk(BatchRowModel, done_key, store=store)
    assert repeat.status is BatchStatus.DUPLICATE
    assert await BatchRowModel.filter(pk=9).exists()


@pytest.mark.asyncio
async def test_abort_bulk_requires_key():
    with pytest.raises(ParamsError):
        await abort_bulk(BatchRowModel, "")


@pytest.mark.asyncio
async def test_bulk_save_rejects_over_limit_without_materializing(db_truncate):
    def huge_stream():
        for i in range(DEFAULT_MAX_ROWS + 50):
            yield BatchRowModel(id=i, name=str(i))

    with pytest.raises(BatchSizeError):
        await BatchRowModel.bulk_save_rows(huge_stream(), max_rows=10)
    assert await BatchRowModel.all().count() == 0


@pytest.mark.asyncio
async def test_bulk_save_at_exact_limit_succeeds(db_truncate):
    result = await BatchRowModel.bulk_save_rows(
        (BatchRowModel(id=i, name=str(i)) for i in range(5)), max_rows=5
    )
    assert result
    assert result.total == 5


@pytest.mark.asyncio
async def test_bulk_save_validates_arguments():
    with pytest.raises(ParamsError):
        await BatchRowModel.bulk_save_rows([], max_rows=0)
    with pytest.raises(ParamsError):
        await BatchRowModel.bulk_save_rows([], batch_size=0)
    with pytest.raises(ParamsError):
        await BatchRowModel.bulk_save_rows(None)


@pytest.mark.asyncio
async def test_iter_bulk_save_validates_batch_size():
    with pytest.raises(ParamsError):
        async for _ in iter_bulk_save(BatchRowModel, [], batch_size=0):
            pass


def test_in_memory_store_rejects_invalid_limit():
    with pytest.raises(ParamsError):
        InMemoryBatchStore(limit=0)


@pytest.mark.asyncio
async def test_cancelled_result_exposes_cancelled_rows_and_store_records_it(store):
    result = await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=1, name="a")], cancel=True, idempotency_key="c", store=store
    )
    assert len(result.cancelled_rows) == 1
    # the cancellation itself is stored, so a retry is a duplicate no-op
    retry = await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=2, name="b")], idempotency_key="c", store=store
    )
    assert retry.status is BatchStatus.DUPLICATE
    assert await BatchRowModel.all().count() == 0


@pytest.mark.asyncio
async def test_transaction_management_error_propagates(db_truncate, monkeypatch):
    from tortoise.exceptions import TransactionManagementError

    real_save = BatchRowModel.save

    async def broken_save(self, using_db=None, **kwargs):
        if self.pk == 2:
            raise TransactionManagementError("connection already failed")
        return await real_save(self, using_db=using_db, **kwargs)

    monkeypatch.setattr(BatchRowModel, "save", broken_save)
    # A poisoned transaction must surface instead of being hidden in a
    # FAILED row; backends deliberately skip rollback on TME as the
    # connection itself is already finalized.
    with pytest.raises(TransactionManagementError):
        await BatchRowModel.bulk_save_rows(
            [BatchRowModel(id=1, name="a"), BatchRowModel(id=2, name="b")]
        )


@pytest.mark.asyncio
async def test_bulk_save_batch_size_chunks_share_transaction(db_truncate):
    result = await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=i, name=f"n{i}") for i in range(10)], batch_size=3
    )
    assert result
    assert result.success_count == 10
    assert await BatchRowModel.all().count() == 10


@pytest.mark.asyncio
async def test_iter_bulk_save_streams_bounded_chunks(db_truncate, store):
    key = "streamed"
    results = []
    async for chunk_result in iter_bulk_save(
        BatchRowModel,
        (BatchRowModel(id=i, name=str(i)) for i in range(7)),
        batch_size=3,
        max_rows=100,
        idempotency_key=key,
        store=store,
    ):
        results.append(chunk_result)

    assert len(results) == 3
    assert [r.total for r in results] == [3, 3, 1]
    assert all(r for r in results)
    assert await BatchRowModel.all().count() == 7

    # replaying the same stream hits the stored per-chunk keys and writes nothing
    again = [
        r
        async for r in iter_bulk_save(
            BatchRowModel,
            (BatchRowModel(id=100 + i, name="x") for i in range(3)),
            batch_size=3,
            idempotency_key=key,
            store=store,
        )
    ]
    assert all(r.status is BatchStatus.DUPLICATE for r in again)
    assert not await BatchRowModel.filter(pk__gte=100).exists()


@pytest.mark.asyncio
async def test_iter_bulk_save_enforces_max_rows(db_truncate):
    with pytest.raises(BatchSizeError):
        async for _ in iter_bulk_save(
            BatchRowModel,
            (BatchRowModel(id=i, name=str(i)) for i in range(50)),
            batch_size=4,
            max_rows=10,
        ):
            pass
    # chunks before the limit breach still committed their own transactions
    assert await BatchRowModel.all().count() == 8


@pytest.mark.asyncio
async def test_in_memory_store_is_bounded_lru():
    bounded = InMemoryBatchStore(limit=2)
    await bounded.aset("a", BatchResult("m", BatchStatus.SUCCESS, 0))
    await bounded.aset("b", BatchResult("m", BatchStatus.SUCCESS, 0))
    assert await bounded.aget("a") is not None  # touch "a"
    await bounded.aset("c", BatchResult("m", BatchStatus.SUCCESS, 0))
    assert await bounded.aget("b") is None  # evicted as least recently used
    assert await bounded.aget("a") is not None
    assert await bounded.aget("c") is not None
    bounded.clear()
    assert await bounded.aget("a") is None


def test_result_serialization_is_stable_and_json_friendly():
    result = BatchResult(
        model="models.BatchRowModel",
        status=BatchStatus.FAILED,
        total=1,
        rows=(BatchRow(RowLocator(index=0, pk=4), BatchStatus.FAILED, "boom"),),
        idempotency_key="k",
    )
    payload = result.to_dict()
    assert payload == {
        "model": "models.BatchRowModel",
        "status": "failed",
        "total": 1,
        "idempotency_key": "k",
        "rows": [{"locator": {"index": 0, "pk": 4}, "status": "failed", "error": "boom"}],
    }
    import json

    json.dumps(payload)  # must survive a cross-process serialization boundary


@pytest.mark.asyncio
async def test_custom_store_implementation(db_truncate):
    class DictStore:
        def __init__(self):
            self.data = {}

        async def aget(self, key):
            return self.data.get(key)

        async def aset(self, key, result):
            self.data[key] = result

    store = DictStore()
    assert isinstance(store, BatchStore)
    key = "custom"
    await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=1, name="a")], idempotency_key=key, store=store
    )
    duplicate = await BatchRowModel.bulk_save_rows(
        [BatchRowModel(id=2, name="b")], idempotency_key=key, store=store
    )
    assert duplicate.status is BatchStatus.DUPLICATE
    assert await BatchRowModel.all().count() == 1


@pytest.mark.asyncio
async def test_bulk_save_functional_entry_matches_model_method(db_truncate):
    result = await bulk_save(BatchRowModel, [BatchRowModel(id=1, name="a")], max_rows=10)
    assert result
    assert result.model == BatchRowModel._meta.full_name


@pytest.mark.asyncio
async def test_unsupported_backend_raises(monkeypatch):
    db = BatchRowModel._meta.db

    class _NoTxCapabilities:
        supports_transactions = False
        dialect = "myisam-ish"

    monkeypatch.setattr(db, "capabilities", _NoTxCapabilities())
    with pytest.raises(UnSupportedError):
        await BatchRowModel.bulk_save_rows([BatchRowModel(id=1, name="a")])


@pytest.mark.asyncio
async def test_legacy_apis_remain_available_and_unawaited(db_truncate):
    # bulk_create / bulk_update keep their old awaitable-query behaviour
    await BatchRowModel.bulk_create([BatchRowModel(id=1, name="a"), BatchRowModel(id=2, name="b")])
    rows = await BatchRowModel.all()
    for row in rows:
        row.name = "up"
    updated = await BatchRowModel.bulk_update(rows, fields=["name"])
    assert updated == 2
    assert await BatchRowModel.filter(name="up").count() == 2
