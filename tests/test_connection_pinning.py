"""
Tests for query-level connection pinning, pool-acquisition timeouts and
idempotent/drain-aware shutdown.

The pool-facing machinery is exercised with in-memory fakes so the guarantees
can be verified deterministically without a real database server; end-to-end
routing and cancellation behaviour is checked against SQLite.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tortoise.backends.base.client import (
    BaseDBAsyncClient,
    PoolConnectionWrapper,
    _PinnedConnection,
    pinned_query,
)
from tortoise.context import TortoiseContext
from tortoise.exceptions import ConnectionTimeoutError
from tortoise.router import ConnectionRouter


class FakePool:
    """Minimal async pool recording acquisitions and releases."""

    def __init__(self, size: int = 1) -> None:
        self._available = [object() for _ in range(size)]
        self.acquired: list[Any] = []
        self.released: list[Any] = []
        self.acquire_calls = 0

    async def acquire(self) -> Any:
        self.acquire_calls += 1
        while not self._available:
            await asyncio.sleep(0.01)
        conn = self._available.pop()
        self.acquired.append(conn)
        return conn

    async def release(self, conn: Any) -> None:
        self.released.append(conn)
        self._available.append(conn)


class FakePooledClient(BaseDBAsyncClient):
    """A pool-owning client using the real PoolConnectionWrapper machinery."""

    _pooled = True

    def __init__(self, pool: FakePool, acquire_timeout: float | None = None) -> None:
        super().__init__(connection_name="fake")
        self._pool = pool
        self._connection = None
        self._pool_init_lock = asyncio.Lock()
        self.acquire_timeout = acquire_timeout

    def acquire_connection(self) -> PoolConnectionWrapper:
        return PoolConnectionWrapper(self, self._pool_init_lock)

    async def create_connection(self, with_db: bool) -> None:  # pragma: no cover
        raise NotImplementedError

    async def close(self) -> None:  # pragma: no cover
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Pinning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pin_reuses_one_connection_for_whole_query() -> None:
    pool = FakePool(size=1)
    client = FakePooledClient(pool)

    async def statement() -> int:
        async with client.acquire_connection():
            await asyncio.sleep(0)
            return pool.acquire_calls

    async with client.connection_pin():
        first = await statement()
        second = await statement()
        third = await statement()

    assert first == second == third == 1
    assert len(pool.released) == 1
    assert pool.acquired == pool.released
    assert client._in_flight == 0


@pytest.mark.asyncio
async def test_nested_pins_do_not_borrow_twice() -> None:
    pool = FakePool(size=1)
    client = FakePooledClient(pool)

    async with client.connection_pin():
        async with client.acquire_connection() as outer:
            async with client.connection_pin():
                async with client.acquire_connection() as inner:
                    assert inner is outer
    assert pool.acquire_calls == 1
    assert len(pool.released) == 1


@pytest.mark.asyncio
async def test_pin_always_releases_on_business_error() -> None:
    pool = FakePool(size=1)
    client = FakePooledClient(pool)

    with pytest.raises(RuntimeError, match="boom"):
        async with pinned_query(client):
            async with client.acquire_connection():
                raise RuntimeError("boom")

    assert pool.acquired == pool.released
    assert client._in_flight == 0


@pytest.mark.asyncio
async def test_pin_releases_when_cancelled() -> None:
    pool = FakePool(size=1)
    client = FakePooledClient(pool)
    entered = asyncio.Event()

    async def query() -> None:
        async with pinned_query(client):
            async with client.acquire_connection():
                entered.set()
                await asyncio.Event().wait()  # block until cancelled

    task = asyncio.ensure_future(query())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert pool.acquired == pool.released
    assert client._in_flight == 0


@pytest.mark.asyncio
async def test_pin_serializes_concurrent_sibling_statements() -> None:
    pool = FakePool(size=1)
    client = FakePooledClient(pool)
    concurrent = 0
    max_concurrent = 0

    async def statement() -> None:
        nonlocal concurrent, max_concurrent
        async with client.acquire_connection():
            concurrent += 1
            max_concurrent = max(max_concurrent, concurrent)
            await asyncio.sleep(0.02)
            concurrent -= 1

    async with client.connection_pin():
        await asyncio.gather(statement(), statement(), statement())

    assert max_concurrent == 1
    assert pool.acquire_calls == 1
    assert pool.acquired == pool.released


def test_pinned_connection_lock_is_task_reentrant() -> None:
    holder = _PinnedConnection(object())

    async def scenario() -> None:
        await holder.acquire()
        await holder.acquire()  # same task: must not block
        holder.release()
        holder.release()
        assert holder._holder is None

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Timeout separation and shutdown bookkeeping
# ---------------------------------------------------------------------------


class BlockingPool(FakePool):
    def __init__(self) -> None:
        super().__init__(size=0)

    async def acquire(self) -> Any:  # never has a free connection
        self.acquire_calls += 1
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_exhausted_pool_raises_connection_timeout_error() -> None:
    client = FakePooledClient(BlockingPool(), acquire_timeout=0.05)
    with pytest.raises(ConnectionTimeoutError):
        async with client.acquire_connection():
            pytest.fail("should not get a connection")
    # Nothing was borrowed, so nothing is in flight.
    assert client._in_flight == 0


@pytest.mark.asyncio
async def test_timeout_error_is_distinct_from_business_errors() -> None:
    from tortoise.exceptions import OperationalError

    assert not issubclass(ConnectionTimeoutError, OperationalError)
    assert issubclass(ConnectionTimeoutError, TimeoutError)


@pytest.mark.asyncio
async def test_closed_client_rejects_new_borrows() -> None:
    pool = FakePool(size=1)
    client = FakePooledClient(pool)
    await client.begin_shutdown()

    with pytest.raises(ConnectionTimeoutError):
        async with client.acquire_connection():
            pytest.fail("acquisition after shutdown must fail")
    assert pool.acquire_calls == 0
    # Idempotent.
    await client.begin_shutdown()


@pytest.mark.asyncio
async def test_shutdown_waits_for_borrowed_connection_to_drain() -> None:
    pool = FakePool(size=1)
    client = FakePooledClient(pool)
    client.shutdown_timeout = 5
    release_gate = asyncio.Event()
    release_started = asyncio.Event()
    original_release = pool.release

    async def slow_release(conn: Any) -> None:
        release_started.set()
        await release_gate.wait()
        await original_release(conn)

    pool.release = slow_release  # type: ignore[method-assign]

    async def hold_then_release() -> None:
        async with client.acquire_connection():
            assert client._in_flight == 1

    holder = asyncio.ensure_future(hold_then_release())
    # Give the holder time to borrow.
    while client._in_flight == 0:
        await asyncio.sleep(0.005)

    shutdown = asyncio.ensure_future(client.begin_shutdown())
    # Let the holder finish its block and enter the (gated) release.
    await release_started.wait()
    # Shutdown is still waiting for the drain.
    assert not shutdown.done()
    assert client._in_flight == 1

    release_gate.set()
    await asyncio.wait_for(asyncio.shield(shutdown), timeout=1)
    await holder
    assert client._in_flight == 0


@pytest.mark.asyncio
async def test_shutdown_proceeds_when_drain_times_out() -> None:
    pool = FakePool(size=1)
    client = FakePooledClient(pool)
    client.shutdown_timeout = 0.05
    release_gate = asyncio.Event()
    release_started = asyncio.Event()
    original_release = pool.release

    async def stuck_release(conn: Any) -> None:
        release_started.set()
        await release_gate.wait()  # never set during the shutdown wait
        await original_release(conn)

    pool.release = stuck_release  # type: ignore[method-assign]

    async def hold() -> None:
        async with client.acquire_connection():
            await asyncio.Event().wait()  # block until the test cancels us

    holder = asyncio.ensure_future(hold())
    while client._in_flight == 0:
        await asyncio.sleep(0.005)

    # Let the (cancelled) holder enter its release so the borrow stays open.
    holder.cancel()
    await release_started.wait()

    # begin_shutdown must not hang past the grace period even though the
    # connection is not yet returned.
    await asyncio.wait_for(client.begin_shutdown(), timeout=1)

    # Unblock the stuck release so every helper task can finish cleanly.
    release_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await holder
    assert client._in_flight == 0


# ---------------------------------------------------------------------------
# Routing: failure happens before a connection is borrowed
# ---------------------------------------------------------------------------


class _ExplodingRouter:
    def db_for_read(self, model: type) -> str:
        raise RuntimeError("router blew up")

    def db_for_write(self, model: type) -> str:
        raise RuntimeError("router blew up")


def test_router_exception_propagates_before_connection() -> None:
    router = ConnectionRouter()
    router.init_routers([_ExplodingRouter])
    with pytest.raises(RuntimeError, match="router blew up"):
        router.db_for_read(object)


class _UnknownAliasRouter:
    def db_for_read(self, model: type) -> str:
        return "does-not-exist"

    def db_for_write(self, model: type) -> str:
        return "does-not-exist"


@pytest.mark.asyncio
async def test_router_unknown_alias_falls_back_to_default() -> None:
    async with TortoiseContext() as ctx:
        await ctx.init(
            config={
                "connections": {"default": "sqlite://:memory:"},
                "apps": {
                    "models": {"models": ["tests.testmodels"], "default_connection": "default"}
                },
            },
            routers=[_UnknownAliasRouter],
        )
        from tests.testmodels import Tournament
        from tortoise.router import router as global_router

        # Historical contract: unknown alias is ignored, default connection used.
        assert global_router.db_for_read(Tournament) is None
        assert global_router.db_for_write(Tournament) is None
        # And a real query still works through the model's default connection.
        await ctx.generate_schemas()
        tournament = await Tournament.create(name="routed")
        assert await Tournament.filter(pk=tournament.pk).first() == tournament


@pytest.mark.asyncio
async def test_router_routes_to_explicit_connection() -> None:
    class _SplitRouter:
        def db_for_read(self, model: type) -> str:
            return "events"

        def db_for_write(self, model: type) -> str:
            return "models"

    async with TortoiseContext() as ctx:
        await ctx.init(
            config={
                "connections": {
                    "models": "sqlite://:memory:",
                    "events": "sqlite://:memory:",
                },
                "apps": {
                    "models": {
                        "models": ["tests.testmodels"],
                        "default_connection": "models",
                    }
                },
            },
            routers=[_SplitRouter],
        )
        await ctx.generate_schemas()
        from tests.testmodels import Tournament
        from tortoise.router import router as global_router

        read_db = global_router.db_for_read(Tournament)
        write_db = global_router.db_for_write(Tournament)
        assert read_db is ctx.connections.get("events")
        assert write_db is ctx.connections.get("models")


# ---------------------------------------------------------------------------
# End-to-end behaviour on the SQLite single-connection client
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_all_is_idempotent_and_repeatable() -> None:
    async with TortoiseContext() as ctx:
        await ctx.init(
            config={
                "connections": {"default": "sqlite://:memory:"},
                "apps": {
                    "models": {
                        "models": ["tests.testmodels"],
                        "default_connection": "default",
                    }
                },
            }
        )
        await ctx.generate_schemas()
        from tests.testmodels import Tournament

        await Tournament.create(name="once")
        # Repeated shutdown must not raise even though the first call discarded
        # every connection.
        await ctx.connections.close_all()
        await ctx.connections.close_all()
        await ctx.close_connections()
        await ctx.close_connections()


@pytest.mark.asyncio
async def test_cancelled_query_leaves_no_half_update() -> None:
    async with TortoiseContext() as ctx:
        await ctx.init(
            config={
                "connections": {"default": "sqlite://:memory:"},
                "apps": {
                    "models": {
                        "models": ["tests.testmodels"],
                        "default_connection": "default",
                    }
                },
            }
        )
        await ctx.generate_schemas()
        from tests.testmodels import Tournament

        original = await Tournament.create(name="original")

        async def flip() -> None:
            await Tournament.filter(pk=original.pk).update(name="cancelled")

        task = asyncio.ensure_future(flip())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Either the UPDATE committed atomically or not at all; the connection
        # stays usable for the next query.
        names = {t.name for t in await Tournament.all()}
        assert names <= {"original", "cancelled"}
        await Tournament.create(name="after")
        assert await Tournament.filter(name="after").count() == 1


@pytest.mark.asyncio
async def test_duplicate_create_with_unique_constraint_atomic() -> None:
    from tests.testmodels import UniqueName
    from tortoise.exceptions import IntegrityError

    async with TortoiseContext() as ctx:
        await ctx.init(
            config={
                "connections": {"default": "sqlite://:memory:"},
                "apps": {
                    "models": {
                        "models": ["tests.testmodels"],
                        "default_connection": "default",
                    }
                },
            }
        )
        await ctx.generate_schemas()
        await UniqueName.create(name="dup")
        with pytest.raises(IntegrityError):
            await UniqueName.create(name="dup")
        # The failed insert left no partial state: exactly one row remains and
        # the connection is still usable.
        assert await UniqueName.filter(name="dup").count() == 1


def test_acquire_timeout_is_configurable_through_db_url() -> None:
    from tortoise.backends.base.config_generator import expand_db_url

    for url in (
        "asyncpg://u:p@host:5432/db?acquire_timeout=2.5",
        "psycopg://u:p@host:5432/db?acquire_timeout=2",
        "mysql://u:p@host:3306/db?acquire_timeout=0.25",
    ):
        credentials = expand_db_url(url)["credentials"]
        assert credentials["acquire_timeout"] in (2.5, 2.0, 0.25)


class FakeTransactionClient:
    """Minimal stand-in for a pooled TransactionWrapper."""

    def __init__(self, parent: FakePooledClient) -> None:
        self._parent = parent
        self.connection_name = parent.connection_name
        self._connection = None
        self._finalized = False
        self.events: list[str] = []

    async def begin(self) -> None:
        self.events.append("begin")

    async def commit(self) -> None:
        self.events.append("commit")
        self._finalized = True

    async def rollback(self) -> None:
        self.events.append("rollback")
        self._finalized = True


@pytest.mark.asyncio
async def test_transaction_inside_pin_joins_pinned_connection() -> None:
    from tortoise.backends.base.client import TransactionContextPooled

    pool = FakePool(size=1)
    client = FakePooledClient(pool)
    trx = FakeTransactionClient(client)

    async with TortoiseContext():
        async with client.connection_pin() as pinned:
            async with TransactionContextPooled(trx, client._pool_init_lock) as wrapper:
                # No second pool borrow happened; the transaction uses the pin's connection.
                assert pool.acquire_calls == 1
                assert wrapper._connection is pinned
                assert trx.events == ["begin"]
            assert trx.events == ["begin", "commit"]

    # Only the pin ever touched the pool, and it released exactly once.
    assert pool.acquire_calls == 1
    assert len(pool.released) == 1
    assert client._in_flight == 0


@pytest.mark.asyncio
async def test_failed_transaction_inside_pin_rolls_back_and_releases_lock() -> None:
    from tortoise.backends.base.client import TransactionContextPooled

    pool = FakePool(size=1)
    client = FakePooledClient(pool)
    trx = FakeTransactionClient(client)

    with pytest.raises(RuntimeError, match="boom"):
        async with TortoiseContext(), client.connection_pin():
            async with TransactionContextPooled(trx, client._pool_init_lock):
                raise RuntimeError("boom")

    assert trx.events == ["begin", "rollback"]
    assert pool.acquired == pool.released
    assert client._in_flight == 0
