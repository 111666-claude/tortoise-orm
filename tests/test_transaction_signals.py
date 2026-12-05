"""Regression tests for transaction boundaries and deferred write signals."""

from __future__ import annotations

import asyncio

import pytest

from tests.testmodels import Signals, Tournament
from tortoise.contrib.test import requireCapability
from tortoise.signals import Signals as SignalEnum
from tortoise.transactions import in_transaction


class _SomeError(Exception):
    pass


def _make_post_save_listener(events: list):
    async def listener(sender, instance, created, using_db, update_fields) -> None:
        # Query through a fresh statement so the listener observes committed state.
        visible = await sender.filter(pk=instance.pk).exists()
        events.append((instance.name, visible))

    return listener


def _make_post_delete_listener(events: list):
    async def listener(sender, instance, using_db) -> None:
        events.append(instance.name)

    return listener


@pytest.fixture
def signal_events():
    """Register a fresh post_save listener and collect its invocations."""
    events: list[tuple[str, bool]] = []
    listener = _make_post_save_listener(events)
    Signals.register_listener(SignalEnum.post_save, listener)
    try:
        yield events
    finally:
        Signals._listeners[SignalEnum.post_save][Signals].remove(listener)


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_post_save_deferred_until_outer_commit(db_isolated, signal_events):
    """A post_save inside a transaction only fires after the outer commit."""
    async with in_transaction():
        await Signals.create(name="committed")
        assert signal_events == [], "signal must not fire before commit"

    assert [e[0] for e in signal_events] == ["committed"]
    assert signal_events[0][1] is True


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_post_save_discarded_on_outer_rollback(db_isolated, signal_events):
    """Rolled-back outer transactions must never publish post_save."""
    with pytest.raises(_SomeError):
        async with in_transaction():
            await Signals.create(name="rolled-back")
            raise _SomeError()

    assert signal_events == []
    assert await Signals.filter(name="rolled-back").exists() is False


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_post_save_discarded_on_inner_savepoint_rollback(db_isolated, signal_events):
    """An inner savepoint rollback discards only that level's events."""
    async with in_transaction():
        try:
            async with in_transaction():
                await Signals.create(name="inner-bad")
                raise _SomeError()
        except _SomeError:
            pass
        await Signals.create(name="outer-good")

    assert [e[0] for e in signal_events] == ["outer-good"]
    assert await Signals.filter(name="inner-bad").exists() is False
    assert await Signals.filter(name="outer-good").exists() is True


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_post_save_on_manual_rollback(db_isolated, signal_events):
    """Explicit connection.rollback() discards queued events too."""
    async with in_transaction() as connection:
        await Signals.create(name="manual-rb")
        await connection.rollback()

    assert signal_events == []
    assert await Signals.all().count() == 0


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_post_save_on_manual_commit(db_isolated, signal_events):
    """Explicit connection.commit() publishes queued events immediately."""
    async with in_transaction() as connection:
        await Signals.create(name="manual-commit")
        assert signal_events == []
        await connection.commit()
        assert [e[0] for e in signal_events] == ["manual-commit"]


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_post_delete_deferred_and_discarded_on_rollback(db_isolated):
    """post_delete is also a post-write event subject to the same boundaries."""
    deleted: list[str] = []
    listener = _make_post_delete_listener(deleted)
    Signals.register_listener(SignalEnum.post_delete, listener)
    try:
        target = await Signals.create(name="delete-target")

        with pytest.raises(_SomeError):
            async with in_transaction():
                await target.delete()
                assert deleted == [], "post_delete must not fire before commit"
                raise _SomeError()

        assert deleted == []
        assert await Signals.filter(name="delete-target").exists() is True

        async with in_transaction():
            await target.delete()
        assert deleted == ["delete-target"]
        assert await Signals.filter(name="delete-target").exists() is False
    finally:
        Signals._listeners[SignalEnum.post_delete][Signals].remove(listener)


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_three_level_savepoints_with_inner_rollback(db_isolated):
    """Each nesting level gets an explicit savepoint boundary."""
    async with in_transaction():
        await Tournament.create(name="outer")
        try:
            async with in_transaction():
                await Tournament.create(name="middle")
                try:
                    async with in_transaction():
                        await Tournament.create(name="inner")
                        raise _SomeError()
                except _SomeError:
                    pass
                await Tournament.create(name="middle-recovered")
        except Exception as e:  # pragma: no cover - defensive
            pytest.fail(f"outer level must stay usable: {e}")

    names = set(await Tournament.all().values_list("name", flat=True))
    assert names == {"outer", "middle", "middle-recovered"}


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_repeated_savepoint_blocks_after_rollback(db_isolated):
    """A second savepoint block works after the first one rolled back."""
    async with in_transaction():
        try:
            async with in_transaction():
                await Tournament.create(name="first-bad")
                raise _SomeError()
        except _SomeError:
            pass

        async with in_transaction():
            await Tournament.create(name="second-good")

        async with in_transaction():
            await Tournament.create(name="third-good")

    names = set(await Tournament.all().values_list("name", flat=True))
    assert names == {"second-good", "third-good"}


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_cancelled_transaction_leaves_no_half_state(db_isolated):
    """Cancellation must wait for transaction cleanup to finish."""

    async def worker():
        async with in_transaction():
            await Tournament.create(name="cancelled")
            await asyncio.sleep(10)

    task = asyncio.create_task(worker())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The cleanup is awaited inside the context exit, so once the task is
    # done the connection must carry no open transaction or partial writes.
    assert await Tournament.filter(name="cancelled").exists() is False

    # And the connection is immediately reusable for a successful request.
    async with in_transaction():
        await Tournament.create(name="after-cancel")
    assert await Tournament.filter(name="after-cancel").exists() is True


@requireCapability(supports_transactions=True)
@pytest.mark.asyncio
async def test_retry_after_failure_reads_no_intermediate_data(db_isolated):
    """A later request must never see rows from a failed previous attempt."""
    for attempt in range(3):
        try:
            async with in_transaction():
                await Tournament.create(name=f"attempt-{attempt}")
                if attempt < 2:
                    raise _SomeError()
        except _SomeError:
            pass

    names = list(await Tournament.all().values_list("name", flat=True))
    assert names == ["attempt-2"]
