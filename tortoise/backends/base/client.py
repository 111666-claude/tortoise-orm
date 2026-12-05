from __future__ import annotations

import abc
import asyncio
import contextlib
import contextvars
import inspect
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from typing import Any, Generic, TypeAlias, TypeVar, cast

from pypika_tortoise import Query

from tortoise.backends.base.executor import BaseExecutor
from tortoise.backends.base.schema_generator import BaseSchemaGenerator
from tortoise.connection import get_connections
from tortoise.exceptions import (
    ConnectionTimeoutError,
    TransactionManagementError,
)
from tortoise.log import db_client_logger

T_conn = TypeVar("T_conn")  # Instance of client connection, such as: asyncpg.Connection()


class _PinnedConnection:
    """A physical connection bound to a running query.

    Database drivers do not allow concurrent statements on one physical
    connection, so sibling coroutines sharing the pin (e.g. concurrent signal
    listeners or prefetch queries) take a lock. Nested statements issued by the
    same task (a query triggering a follow-up query while its own statement is
    in progress) are reentrant and must not deadlock.
    """

    __slots__ = ("connection", "_lock", "_holder", "_depth")

    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self._lock = asyncio.Lock()
        self._holder: asyncio.Task | None = None
        self._depth: int = 0

    async def acquire(self) -> None:
        task = asyncio.current_task()
        if self._holder is task:
            self._depth += 1
            return
        await self._lock.acquire()
        self._holder = task
        self._depth = 1

    def release(self) -> None:
        if self._holder is not asyncio.current_task():
            raise RuntimeError("Releasing a pinned connection lock held by another task")
        self._depth -= 1
        if self._depth == 0:
            self._holder = None
            self._lock.release()


#: Physical connection currently pinned to the running query, per DB client.
#: A query resolves its logical client once (routing happens before any connection
#: is borrowed) and then borrows exactly one physical connection for the whole
#: call, so every statement of the query — including retries and follow-up
#: statements such as post-INSERT fetches — runs on the same connection.
_pinned_connections: contextvars.ContextVar[dict[BaseDBAsyncClient, _PinnedConnection] | None] = (
    contextvars.ContextVar("tortoise_pinned_connections", default=None)
)

#: Default upper bound (seconds) for waiting on an exhausted connection pool.
#: ``None`` preserves the historical "wait indefinitely" behaviour unless the
#: client is configured with an explicit ``acquire_timeout``.
DEFAULT_ACQUIRE_TIMEOUT: float | None = None

#: A callable returning a password, awaited first if it returns an awaitable.
PasswordFactory: TypeAlias = Callable[[], "str | Awaitable[str]"]
PasswordType: TypeAlias = "str | PasswordFactory | None"


async def _shield_release(release_coro: Coroutine[Any, Any, Any]) -> None:
    """Return a borrowed connection without losing it on cancellation.

    A normal ``await`` would abandon the release coroutine when the caller's
    task is cancelled, leaving the connection permanently checked out of the
    pool. Shielding alone is also insufficient: if the cancellation is already
    pending, the shielded coroutine can still be cut short. Detach it onto a
    helper task and wait for it, swallowing only a repeat cancellation so that
    a failure here never masks the exception that triggered cleanup.
    """
    task = asyncio.ensure_future(release_coro)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            with contextlib.suppress(BaseException):
                await task
        raise
    except BaseException:
        # A release failure must not replace the original business error.
        db_client_logger.warning("Failed to release pooled connection", exc_info=True)


async def resolve_password(password: PasswordType) -> str | None:
    """
    Resolve a password that may be supplied as a plain string or as a callable.

    Callables are invoked once per connection attempt, which allows short-lived
    credentials (AWS RDS IAM tokens, Azure Entra ID tokens, Vault leases, ...) to be
    refreshed transparently without recreating the client.

    :param password: A string, ``None``, or a sync/async callable returning a string.
    """
    if callable(password):
        resolved = password()
        if inspect.isawaitable(resolved):
            resolved = await resolved
        return resolved
    return password


class Capabilities:
    """
    DB Client Capabilities indicates the supported feature-set,
    and is also used to note common workarounds to deficiencies.

    Defaults are set with the following standard:

    * Deficiencies: assume it is working right.
    * Features: assume it doesn't have it.

    :param dialect: Dialect name of the DB Client driver.
    :param daemon: Is the DB an external Daemon we connect to?
    :param requires_limit:  Indicates that this DB requires a ``LIMIT`` statement for
        an ``OFFSET`` statement to work.
    :param inline_comment: Indicates that comments should be rendered in line with the
        DDL statement, and not as a separate statement.
    :param supports_transactions: Indicates that this DB supports transactions.
    :param support_for_update: Indicates that this DB supports SELECT ... FOR UPDATE SQL statement.
    :param support_for_update_no_key: Indicates that this DB supports SELECT ... FOR NO KEY UPDATE SQL statement.
    :param support_index_hint: Support force index or use index.
    :param support_update_limit_order_by: support update/delete with limit and order by.
    :param support_for_posix_regex_queries: indicated if the db supports posix regex queries
    :param support_json_attributes: indicated if the db supports accessing json attributes
    :param can_rollback_ddl: Whether the database supports transactional DDL.
        Used to determine if migrations can be run atomically.
    :param support_returning: Indicates that this DB supports INSERT ... RETURNING.
    """

    def __init__(
        self,
        dialect: str,
        *,
        # Is the connection a Daemon?
        daemon: bool = True,
        # Deficiencies to work around:
        requires_limit: bool = False,
        inline_comment: bool = False,
        supports_transactions: bool = True,
        support_for_update: bool = True,
        support_for_no_key_update: bool = False,
        # Support force index or use index?
        support_index_hint: bool = False,
        # support update/delete with limit and order by
        support_update_limit_order_by: bool = True,
        support_for_posix_regex_queries: bool = False,
        support_json_attributes: bool = False,
        can_rollback_ddl: bool = False,
        support_returning: bool = False,
    ) -> None:
        super().__setattr__("_mutable", True)

        self.dialect = dialect
        self.daemon = daemon
        self.requires_limit = requires_limit
        self.inline_comment = inline_comment
        self.supports_transactions = supports_transactions
        self.support_for_update = support_for_update
        self.support_for_no_key_update = support_for_no_key_update
        self.support_index_hint = support_index_hint
        self.support_update_limit_order_by = support_update_limit_order_by
        self.support_for_posix_regex_queries = support_for_posix_regex_queries
        self.support_json_attributes = support_json_attributes
        self.can_rollback_ddl = can_rollback_ddl
        self.support_returning = support_returning
        super().__setattr__("_mutable", False)

    def __setattr__(self, attr: str, value: Any) -> None:
        if not getattr(self, "_mutable", False):
            raise AttributeError(attr)
        super().__setattr__(attr, value)

    def __str__(self) -> str:
        return str(self.__dict__)


class BaseDBAsyncClient(abc.ABC):
    """
    Base class for containing a DB connection.

    Parameters get passed as kwargs, and is mostly driver specific.

    .. attribute:: query_class
        :annotation: type[pypika_tortoise.Query]

        The PyPika Query dialect (low level dialect)

    .. attribute:: executor_class
        :annotation: type[BaseExecutor]

        The executor dialect class (high level dialect)

    .. attribute:: schema_generator
        :annotation: type[BaseSchemaGenerator]

        The DDL schema generator

    .. attribute:: capabilities
        :annotation: Capabilities

        Contains the connection capabilities
    """

    _connection: Any
    _parent: BaseDBAsyncClient
    _pool: Any
    _bound_loop: asyncio.AbstractEventLoop | None = None
    connection_name: str
    query_class: type[Query] = Query
    executor_class: type[BaseExecutor] = BaseExecutor
    schema_generator: type[BaseSchemaGenerator] = BaseSchemaGenerator
    capabilities: Capabilities = Capabilities("")
    #: Whether this client fronts a connection pool (and therefore which
    #: physical connection a statement gets is non-deterministic without
    #: pinning). Single-connection clients (e.g. SQLite) are inherently pinned.
    _pooled: bool = False

    def __init__(self, connection_name: str, fetch_inserted: bool = True, **kwargs: Any) -> None:
        self.log = db_client_logger
        self.connection_name = connection_name
        self.fetch_inserted = fetch_inserted
        # Maximum time to wait for a pooled connection when the pool is
        # exhausted. ``None`` means wait indefinitely (the historical behaviour).
        self.acquire_timeout: float | None = DEFAULT_ACQUIRE_TIMEOUT
        # Number of physical connections currently borrowed from this client's
        # pool (either pinned to a running query or used by a transaction).
        # Shutdown waits for the count to drain so borrowed pools are not leaked.
        # Only mutated synchronously inside the running event loop, so no lock.
        self._in_flight: int = 0
        self._drained: asyncio.Event | None = None
        # Set once close() has started: further acquisitions fail fast instead
        # of borrowing a connection from a pool that is being torn down.
        self._closed: bool = False

    def _check_loop(self) -> bool:
        """Check if the current event loop matches the one this client was created on."""
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            return True  # No running loop — can't validate
        if self._bound_loop is None:
            return True  # Not yet bound (pool not created yet)
        return self._bound_loop is current

    def _root_client(self) -> BaseDBAsyncClient:
        """The pool-owning client.

        Transaction wrappers delegate pool access to their parent client;
        pinning and in-flight bookkeeping must happen on that root client so
        that a query and the transaction it runs in share the same counters.
        """
        parent = getattr(self, "_parent", None)
        return parent._root_client() if parent is not None else self

    # ------------------------------------------------------------------
    # Query-level connection pinning
    # ------------------------------------------------------------------

    def _get_pinned_connection(self) -> _PinnedConnection | None:
        """Return the pinned physical-connection holder for this client, if any."""
        pinned = _pinned_connections.get()
        if pinned is None:
            return None
        return pinned.get(self._root_client())

    @contextlib.asynccontextmanager
    async def connection_pin(self):
        """Pin one physical connection for the whole duration of a query.

        The first pooled acquisition inside the scope is remembered and every
        later acquisition in the same task reuses it, so a multi-statement
        query (INSERT followed by a RETURNING fetch, batched bulk operations,
        prefetch queries, ...) never splits across connections — even when the
        pool becomes exhausted or the query is cancelled midway.

        Routing is resolved before entering this scope, so a routing failure
        is raised before any connection is borrowed. Nested pins are no-ops:
        the outermost scope owns and releases the connection.

        Single-connection clients (``_pooled`` is ``False``) already serialise
        every statement onto one connection, so the pin is a no-op there and
        avoids re-acquiring a non-reentrant client lock.

        Transaction wrappers (``self is not self._root_client()``) are also a
        no-op: the transaction has already borrowed its connection for its whole
        lifetime, so pinning through the pool would needlessly borrow a second
        one (and could deadlock a size-1 pool).
        """
        root = self._root_client()
        if not root._pooled or self is not root:
            # Single-connection clients already serialize via their own lock;
            # transaction wrappers already hold the borrowed connection.
            yield self._connection
            return

        pinned = _pinned_connections.get()
        token: contextvars.Token | None = None
        if pinned is None:
            pinned = {}
            token = _pinned_connections.set(pinned)
        elif root in pinned:
            # Already pinned by an enclosing query/transaction — nothing to do.
            yield pinned[root].connection
            return

        try:
            # Acquire through the wrapper machinery so pool initialization,
            # timeout handling and in-flight accounting all apply once.
            async with root.acquire_connection() as connection:
                holder = _PinnedConnection(connection)
                pinned[root] = holder
                try:
                    yield connection
                finally:
                    pinned.pop(root, None)
        finally:
            if token is not None:
                _pinned_connections.reset(token)

    # ------------------------------------------------------------------
    # Borrowed-connection bookkeeping (used by pooled wrappers)
    # ------------------------------------------------------------------

    def _enter_in_flight(self) -> None:
        self._in_flight += 1
        if self._drained is not None:
            self._drained.clear()

    def _exit_in_flight(self) -> None:
        self._in_flight -= 1
        if self._in_flight <= 0:
            self._in_flight = 0
            if self._drained is not None:
                self._drained.set()

    async def wait_for_drain(self, timeout: float | None = None) -> bool:
        """Wait until every borrowed connection has been returned to the pool.

        :returns: ``True`` if the pool drained within *timeout*, ``False`` on timeout.
        """
        if self._in_flight == 0:
            return True
        if self._drained is None:
            self._drained = asyncio.Event()
        try:
            await asyncio.wait_for(self._drained.wait(), timeout)
            return True
        except (asyncio.TimeoutError, TimeoutError):
            return False

    #: Grace period (seconds) for in-flight queries to return their connections
    #: during shutdown before the pool is closed/terminated anyway.
    shutdown_timeout: float = 30.0

    async def begin_shutdown(self) -> None:
        """Mark the client as closing and wait for borrowed connections to drain.

        Idempotent: repeated calls are no-ops. After this returns, no new
        acquisitions succeed (they raise :class:`ConnectionTimeoutError`) and
        all outstanding borrows have either been returned or the grace period
        elapsed, in which case the backend force-closes the pool.
        """
        if self._closed:
            return
        self._closed = True
        if not await self.wait_for_drain(self.shutdown_timeout):
            self.log.warning(
                "Pool '%s' did not drain within %ss; closing with %s connection(s) still borrowed",
                self.connection_name,
                self.shutdown_timeout,
                self._in_flight,
            )

    async def _post_connect(self) -> None:
        """Called after pool/connection is created. Records the bound loop."""
        self._bound_loop = asyncio.get_running_loop()

    async def create_connection(self, with_db: bool) -> None:
        """
        Establish a DB connection.

        :param with_db: If True, then select the DB to use, else use default.
            Use case for this is to create/drop a database.
        """
        raise NotImplementedError()  # pragma: nocoverage

    async def close(self) -> None:
        """
        Closes the DB connection.
        """
        raise NotImplementedError()  # pragma: nocoverage

    async def db_create(self) -> None:
        """
        Created the database in the server. Typically only called by the test runner.

        Need to have called ``create_connection()``` with parameter ``with_db=False`` set to
        use the default connection instead of the configured one, else you would get errors
        indicating the database doesn't exist.
        """
        raise NotImplementedError()  # pragma: nocoverage

    async def db_delete(self) -> None:
        """
        Delete the database from the Server. Typically only called by the test runner.

        Need to have called ``create_connection()``` with parameter ``with_db=False`` set to
        use the default connection instead of the configured one, else you would get errors
        indicating the database is in use.
        """
        raise NotImplementedError()  # pragma: nocoverage

    def acquire_connection(self) -> ConnectionWrapper | PoolConnectionWrapper:
        """
        Acquires a connection from the pool.
        Will return the current context connection if already in a transaction.
        """
        raise NotImplementedError()  # pragma: nocoverage

    async def _acquire_pool_connection(self) -> Any:
        """Borrow one raw connection from ``self._pool``.

        Applies :attr:`acquire_timeout` so that an exhausted pool fails with a
        dedicated :class:`~tortoise.exceptions.ConnectionTimeoutError` instead
        of blocking forever or surfacing a business-level :class:`OperationalError`.
        Backends whose driver raises its own pool-timeout exception should
        override this and translate that exception.
        """
        if self.acquire_timeout is None:
            return await self._pool.acquire()
        try:
            return await asyncio.wait_for(self._pool.acquire(), timeout=self.acquire_timeout)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise ConnectionTimeoutError(
                f"Timed out acquiring a connection from pool "
                f"'{self.connection_name}' after {self.acquire_timeout}s "
                f"(the pool is likely exhausted)"
            ) from exc

    async def _release_pool_connection(self, connection: Any) -> None:
        """Return a raw connection to ``self._pool``; tolerant of a missing pool."""
        if self._pool is not None and connection is not None:
            await self._pool.release(connection)

    def _in_transaction(self) -> TransactionContext:
        raise NotImplementedError()  # pragma: nocoverage

    async def execute_insert(self, query: str, values: list) -> Any:
        """
        Executes a RAW SQL insert statement, with provided parameters.

        :param query: The SQL string, pre-parametrized for the target DB dialect.
        :param values: A sequence of positional DB parameters.
        :return: The primary key if it is generated by the DB.
            (Currently only integer autonumber PK's)
        """
        raise NotImplementedError()  # pragma: nocoverage

    async def execute_query(
        self, query: str, values: list | None = None
    ) -> tuple[int, Sequence[dict]]:
        """
        Executes a RAW SQL query statement, and returns the resultset.

        :param query: The SQL string, pre-parametrized for the target DB dialect.
        :param values: A sequence of positional DB parameters.
        :return: A tuple of: (The number of rows affected, The resultset)
        """
        raise NotImplementedError()  # pragma: nocoverage

    async def execute_script(self, query: str) -> None:
        """
        Executes a RAW SQL script with multiple statements, and returns nothing.

        :param query: The SQL string, which will be passed on verbatim.
            Semicolons is supported here.
        """
        raise NotImplementedError()  # pragma: nocoverage

    async def execute_many(self, query: str, values: list[list]) -> None:
        """
        Executes a RAW bulk insert statement, like execute_insert, but returns no data.

        :param query: The SQL string, pre-parametrized for the target DB dialect.
        :param values: A sequence of positional DB parameters.
        """
        raise NotImplementedError()  # pragma: nocoverage

    async def execute_query_dict(self, query: str, values: list | None = None) -> list[dict]:
        """
        Executes a RAW SQL query statement, and returns the resultset as a list of dicts.

        :param query: The SQL string, pre-parametrized for the target DB dialect.
        :param values: A sequence of positional DB parameters.
        """
        return (await self.execute_query_dict_with_affected(query, values))[0]

    async def execute_query_dict_with_affected(
        self, query: str, values: list | None = None
    ) -> tuple[list[dict], int]:
        """
        Executes a RAW SQL query statement, and returns the resultset as a list of dicts
        along with the rows affected if available.

        :param query: The SQL string, pre-parametrized for the target DB dialect.
        :param values: A sequence of positional DB parameters.
        """
        rowcount, rows = await self.execute_query(query, values)
        normalized = [dict(row) for row in rows]
        return normalized, rowcount


class TransactionalDBClient(BaseDBAsyncClient, abc.ABC):
    """An interface of the DB client that supports transactions."""

    _finalized: bool = False

    @abc.abstractmethod
    async def begin(self) -> None: ...

    @abc.abstractmethod
    async def savepoint(self) -> None: ...

    @abc.abstractmethod
    async def rollback(self) -> None: ...

    @abc.abstractmethod
    async def savepoint_rollback(self) -> None: ...

    @abc.abstractmethod
    async def commit(self) -> None: ...

    @abc.abstractmethod
    async def release_savepoint(self) -> None: ...


class ConnectionWrapper(Generic[T_conn]):
    """Wraps the connections with a lock to facilitate safe concurrent access when using
    asyncio.gather, TaskGroup, or similar."""

    __slots__ = ("connection", "_lock", "client")

    def __init__(self, lock: asyncio.Lock, client: BaseDBAsyncClient) -> None:
        self._lock: asyncio.Lock = lock
        self.client = client
        self.connection: T_conn = client._connection

    async def ensure_connection(self) -> None:
        if not self.connection:
            await self.client.create_connection(with_db=True)
            self.connection = self.client._connection

    async def __aenter__(self) -> T_conn:
        await self._lock.acquire()
        try:
            await self.ensure_connection()
        except BaseException:
            # Never leave the lock held if connection establishment was cancelled.
            self._lock.release()
            raise
        return self.connection

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lock.release()


class TransactionContext:
    """A context manager interface for transactions. It is returned from in_transaction
    and _in_transaction."""

    client: TransactionalDBClient

    @abc.abstractmethod
    async def __aenter__(self) -> TransactionalDBClient: ...

    @abc.abstractmethod
    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None: ...


class TransactionContextPooled(TransactionContext):
    "A version of TransactionContext that uses a pool to acquire connections."

    __slots__ = ("client", "connection_name", "token", "_pool_init_lock", "_pin_holder")

    def __init__(self, client: TransactionalDBClient, pool_init_lock: asyncio.Lock) -> None:
        self.client = client
        self.connection_name = client.connection_name
        self._pool_init_lock = pool_init_lock
        self._pin_holder: _PinnedConnection | None = None

    async def ensure_connection(self) -> None:
        if not self.client._parent._pool:
            # a safeguard against multiple concurrent tasks trying to initialize the pool
            async with self._pool_init_lock:
                if not self.client._parent._pool:
                    await self.client._parent.create_connection(with_db=True)

    async def __aenter__(self) -> TransactionalDBClient:
        await self.ensure_connection()
        root = self.client._parent
        if root._closed:
            raise ConnectionTimeoutError(
                f"Connection '{self.connection_name}' is closing; no new transactions can start"
            )

        holder = root._get_pinned_connection()
        if holder is not None:
            # A query-level pin already owns a connection (e.g. a signal handler
            # opens a transaction while the outer query is in progress). Join it
            # instead of borrowing a second connection, which would deadlock a
            # size-1 pool. The pin keeps ownership of the borrow.
            await holder.acquire()
            self._pin_holder = holder
            self.client._connection = holder.connection
            self.token = get_connections().set(self.connection_name, self.client)
            try:
                await self.client.begin()
            except BaseException:
                get_connections().reset(self.token)
                holder.release()
                self._pin_holder = None
                raise
            return self.client

        # Acquire connection first to avoid race condition where concurrent tasks
        # see the wrapper via the context before it has a connection.
        root._enter_in_flight()
        try:
            self.client._connection = await root._acquire_pool_connection()
        except BaseException:
            root._exit_in_flight()
            raise
        # Set the context variable so the current task is always seeing a
        # TransactionWrapper connection.
        self.token = get_connections().set(self.connection_name, self.client)
        try:
            await self.client.begin()
        except BaseException:
            # begin() failed: return the borrowed connection and undo the
            # context swap so no half-open transaction remains visible.
            await root._release_pool_connection(self.client._connection)
            root._exit_in_flight()
            get_connections().reset(self.token)
            raise
        return self.client

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        root = self.client._parent
        if self._pin_holder is not None:
            try:
                if not self.client._finalized:
                    if exc_type:
                        # Can't rollback a transaction that already failed.
                        if exc_type is not TransactionManagementError:
                            await self.client.rollback()
                    else:
                        await self.client.commit()
            finally:
                get_connections().reset(self.token)
                self._pin_holder.release()
                self._pin_holder = None
            return
        try:
            if not self.client._finalized:
                if exc_type:
                    # Can't rollback a transaction that already failed.
                    if exc_type is not TransactionManagementError:
                        await self.client.rollback()
                else:
                    await self.client.commit()
        finally:
            try:
                if root._pool:
                    # Shield the release: a task cancelled while committing must
                    # still hand the connection back instead of leaking it.
                    await _shield_release(root._release_pool_connection(self.client._connection))
            finally:
                root._exit_in_flight()
                get_connections().reset(self.token)


class NestedTransactionContext(TransactionContext):
    __slots__ = ("client", "connection_name")

    def __init__(self, client: TransactionalDBClient) -> None:
        self.client = client
        self.connection_name = client.connection_name

    async def __aenter__(self) -> TransactionalDBClient:
        await self.client.savepoint()
        return self.client

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if not self.client._finalized:
            if exc_type:
                # Can't rollback a transaction that already failed.
                if exc_type is not TransactionManagementError:
                    await self.client.savepoint_rollback()
            else:
                await self.client.release_savepoint()


class PoolConnectionWrapper(Generic[T_conn]):
    """Class to manage acquiring from and releasing connections to a pool.

    Acquisition honours a query-level pin (:meth:`BaseDBAsyncClient.connection_pin`):
    inside a pinned scope the very same physical connection is returned for every
    acquisition and only the scope releases it. Pool exhaustion raises
    :class:`~tortoise.exceptions.ConnectionTimeoutError`, distinct from business
    errors raised while executing statements, and every borrow is tracked so that
    application shutdown can wait for all connections to be returned.
    """

    __slots__ = ("client", "connection", "_pool_init_lock", "_borrowed", "_pin_holder")

    def __init__(self, client: BaseDBAsyncClient, pool_init_lock: asyncio.Lock) -> None:
        self.client = client
        self.connection: T_conn | None = None
        self._pool_init_lock = pool_init_lock
        self._borrowed: bool = False
        self._pin_holder: _PinnedConnection | None = None

    async def ensure_connection(self) -> None:
        if not self.client._pool:
            # a safeguard against multiple concurrent tasks trying to initialize the pool
            async with self._pool_init_lock:
                if not self.client._pool:
                    await self.client.create_connection(with_db=True)

    async def __aenter__(self) -> T_conn:
        root = self.client._root_client()
        # A connection already pinned by the running query/transaction is reused
        # as-is: this wrapper neither borrows nor releases it, so the pin owns
        # the full lifecycle and nested statements see one stable connection.
        holder = root._get_pinned_connection()
        if holder is not None:
            self._pin_holder = holder
            await holder.acquire()
            self.connection = holder.connection
            return cast(T_conn, holder.connection)

        await self.ensure_connection()
        if root._closed:
            raise ConnectionTimeoutError(
                f"Connection '{root.connection_name}' is closing; no new connections can be acquired"
            )
        root._enter_in_flight()
        self._borrowed = True
        try:
            # get first available connection. If none available, wait until one is released.
            self.connection = await root._acquire_pool_connection()
        except BaseException:
            self._borrowed = False
            root._exit_in_flight()
            raise
        return cast(T_conn, self.connection)

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._pin_holder is not None:
            # The pinning scope owns the connection; just release the per-pin lock.
            self._pin_holder.release()
            self._pin_holder = None
            self.connection = None
            return
        root = self.client._root_client()
        if not self._borrowed:
            return
        try:
            # release the connection back to the pool. Cancellation-safe: a
            # cancelled query must still return its connection or the pool leaks.
            await _shield_release(root._release_pool_connection(self.connection))
        finally:
            self._borrowed = False
            self.connection = None
            root._exit_in_flight()


@contextlib.asynccontextmanager
async def pinned_query(client: BaseDBAsyncClient | None):
    """Run a whole ORM query against one stable physical connection.

    The logical client (router or model default) is resolved by the caller
    *before* entering this scope, so a routing/configuration error surfaces
    before any connection is borrowed. Inside the scope the first pooled
    acquisition is pinned and reused for every subsequent statement; the
    connection is always released, including when the query is cancelled or
    raises a business error. ``None`` clients (never resolved) and duck-typed
    clients without pinning support simply yield.
    """
    pin = getattr(client, "connection_pin", None)
    if pin is None:
        yield None
        return
    async with pin() as connection:
        yield connection
