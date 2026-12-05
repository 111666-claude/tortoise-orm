from __future__ import annotations

import abc
import asyncio
import contextlib
import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Generic, TypeAlias, TypeVar, cast

from pypika_tortoise import Query

from tortoise.backends.base.executor import BaseExecutor
from tortoise.backends.base.schema_generator import BaseSchemaGenerator
from tortoise.connection import get_connections
from tortoise.exceptions import TransactionManagementError
from tortoise.log import db_client_logger

if TYPE_CHECKING:
    from tortoise.signals import Signals

T_conn = TypeVar("T_conn")  # Instance of client connection, such as: asyncpg.Connection()

#: A callable returning a password, awaited first if it returns an awaitable.
PasswordFactory: TypeAlias = Callable[[], "str | Awaitable[str]"]
PasswordType: TypeAlias = "str | PasswordFactory | None"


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

    def __init__(self, connection_name: str, fetch_inserted: bool = True, **kwargs: Any) -> None:
        self.log = db_client_logger
        self.connection_name = connection_name
        self.fetch_inserted = fetch_inserted

    def _check_loop(self) -> bool:
        """Check if the current event loop matches the one this client was created on."""
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            return True  # No running loop — can't validate
        if self._bound_loop is None:
            return True  # Not yet bound (pool not created yet)
        return self._bound_loop is current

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
    #: Queue of post-write events (and savepoint markers) owned by the root
    #: transaction client and only published once the root transaction commits.
    #: Lazily initialised per instance to avoid sharing a mutable class default.
    _deferred_events: list[DeferredSignal | int] | None = None
    _event_marker_seq: int = 0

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

    # ------------------------------------------------------------------
    # Transaction boundary / deferred write-event support
    # ------------------------------------------------------------------
    #
    # Post-write signals (post_save / post_delete) must only be published
    # after the outermost transaction commits, so listeners never observe
    # rows that are subsequently rolled back. The outermost ("root")
    # transaction client therefore owns an event queue; every nested
    # savepoint level only places a marker on that queue so that, when the
    # savepoint is rolled back, all events recorded inside it (and any
    # nested markers) can be discarded.

    def _root_client(self) -> TransactionalDBClient:
        """Return the outermost transaction client of this nesting chain."""
        client: TransactionalDBClient = self
        parent = getattr(client, "_parent", None)
        while isinstance(parent, TransactionalDBClient):
            client = parent
            parent = getattr(client, "_parent", None)
        return client

    def _init_event_queue(self) -> None:
        """Initialise the deferred-event state on the root transaction client."""
        root = self._root_client()
        if root._deferred_events is None:
            root._deferred_events = []
            root._event_marker_seq = 0

    def queue_post_write_event(self, event: DeferredSignal) -> None:
        """Queue a post-write signal until the root transaction commits."""
        root = self._root_client()
        root._init_event_queue()
        assert root._deferred_events is not None
        root._deferred_events.append(event)

    def _push_event_marker(self) -> int:
        """Record a savepoint boundary in the root queue. Returns the marker id."""
        root = self._root_client()
        root._init_event_queue()
        root._event_marker_seq += 1
        marker = root._event_marker_seq
        assert root._deferred_events is not None
        root._deferred_events.append(marker)
        return marker

    def _rollback_event_marker(self, marker: int | None) -> None:
        """Discard every event recorded after ``marker`` (inclusive of it)."""
        if marker is None:
            return
        root = self._root_client()
        queue = root._deferred_events
        if queue is None:
            return
        for index in range(len(queue) - 1, -1, -1):
            if queue[index] == marker:
                del queue[index:]
                return

    async def _flush_deferred_events(self) -> None:
        """Dispatch all queued post-write signals, in registration order."""
        root = self._root_client()
        queued = root._deferred_events or []
        events = [item for item in queued if isinstance(item, DeferredSignal)]
        # The queue has served its purpose; drop it before dispatching so
        # listeners starting new transactions get a clean state.
        root._deferred_events = None
        root._event_marker_seq = 0
        for event in events:
            await event.dispatch()

    def _discard_deferred_events(self) -> None:
        """Drop every queued post-write signal without dispatching."""
        root = self._root_client()
        root._deferred_events = None
        root._event_marker_seq = 0

    async def _commit_with_events(self) -> None:
        """Commit the physical transaction and publish queued write events."""
        await self._commit()
        await self._flush_deferred_events()

    async def _rollback_with_events(self) -> None:
        """Rollback the physical transaction and discard queued write events."""
        try:
            await self._rollback()
        finally:
            self._discard_deferred_events()

    async def _commit(self) -> None:  # pragma: no cover - overridden by backends
        ...

    async def _rollback(self) -> None:  # pragma: no cover - overridden by backends
        ...


@dataclass(slots=True)
class DeferredSignal:
    """A post-write signal held back until its transaction has committed."""

    signal: Signals
    instance: Any
    args: tuple[Any, ...]
    listeners: list[Callable[..., Awaitable[Any]]] = field(default_factory=list)

    async def dispatch(self) -> None:
        await asyncio.gather(
            *(
                listener(type(self.instance), self.instance, *self.args)
                for listener in self.listeners
            )
        )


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
        await self.ensure_connection()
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

    __slots__ = ("client", "connection_name", "token", "_pool_init_lock")

    def __init__(self, client: TransactionalDBClient, pool_init_lock: asyncio.Lock) -> None:
        self.client = client
        self.connection_name = client.connection_name
        self._pool_init_lock = pool_init_lock

    async def ensure_connection(self) -> None:
        if not self.client._parent._pool:
            # a safeguard against multiple concurrent tasks trying to initialize the pool
            async with self._pool_init_lock:
                if not self.client._parent._pool:
                    await self.client._parent.create_connection(with_db=True)

    async def __aenter__(self) -> TransactionalDBClient:
        await self.ensure_connection()
        # Acquire connection first to avoid race condition where concurrent tasks
        # see the wrapper via the context before it has a connection.
        self.client._connection = await self.client._parent._pool.acquire()
        # Set the context variable so the current task is always seeing a
        # TransactionWrapper connection.
        self.token = get_connections().set(self.connection_name, self.client)
        self.client._init_event_queue()
        await self.client.begin()
        return self.client

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        # The DB-side cleanup is shielded so a cancellation cannot leave the
        # pooled connection with an open transaction and uncommitted state.
        # Context restoration stays in the caller's context because ContextVar
        # tokens cannot be reset from a copied (shielded) context.
        async def _db_cleanup() -> None:
            if not self.client._finalized:
                if exc_type:
                    # Can't rollback a transaction that already failed.
                    if exc_type is not TransactionManagementError:
                        await self.client._rollback_with_events()
                    else:
                        # Even failed-management transactions leave no events behind.
                        self.client._discard_deferred_events()
                else:
                    await self.client._commit_with_events()

        inner = asyncio.ensure_future(_db_cleanup())
        try:
            await asyncio.shield(inner)
        except asyncio.CancelledError:
            if not inner.done():
                # Wait for the rollback/commit to actually finish before the
                # connection is released back to the pool.
                with contextlib.suppress(asyncio.CancelledError):
                    await inner
            raise
        finally:
            if self.client._parent._pool:
                await self.client._parent._pool.release(self.client._connection)
            get_connections().reset(self.token)


class NestedTransactionContext(TransactionContext):
    __slots__ = ("client", "connection_name", "_marker")

    def __init__(self, client: TransactionalDBClient) -> None:
        self.client = client
        self.connection_name = client.connection_name
        self._marker: int | None = None

    async def __aenter__(self) -> TransactionalDBClient:
        await self.client.savepoint()
        self._marker = self.client._push_event_marker()
        return self.client

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        # Shield only the DB-side savepoint work so cancellation cannot leave
        # the outer transaction with a dangling savepoint; event bookkeeping
        # happens in the caller's context.
        async def _db_cleanup() -> None:
            if not self.client._finalized:
                if exc_type:
                    # Can't rollback a transaction that already failed.
                    if exc_type is not TransactionManagementError:
                        await self.client.savepoint_rollback()
                else:
                    await self.client.release_savepoint()

        inner = asyncio.ensure_future(_db_cleanup())
        try:
            await asyncio.shield(inner)
        except asyncio.CancelledError:
            if not inner.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await inner
            raise
        finally:
            if exc_type:
                self.client._rollback_event_marker(self._marker)
            self._marker = None


class PoolConnectionWrapper(Generic[T_conn]):
    """Class to manage acquiring from and releasing connections to a pool."""

    __slots__ = ("client", "connection", "_pool_init_lock")

    def __init__(self, client: BaseDBAsyncClient, pool_init_lock: asyncio.Lock) -> None:
        self.client = client
        self.connection: T_conn | None = None
        self._pool_init_lock = pool_init_lock

    async def ensure_connection(self) -> None:
        if not self.client._pool:
            # a safeguard against multiple concurrent tasks trying to initialize the pool
            async with self._pool_init_lock:
                if not self.client._pool:
                    await self.client.create_connection(with_db=True)

    async def __aenter__(self) -> T_conn:
        await self.ensure_connection()
        # get first available connection. If none available, wait until one is released
        self.connection = await self.client._pool.acquire()
        return cast(T_conn, self.connection)

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        # release the connection back to the pool
        await self.client._pool.release(self.connection)
