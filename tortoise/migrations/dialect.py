"""Dialect capability profiles for migration plan validation.

The profiles describe only the capability boundaries that the migration schema
editors actually enforce (explicit ``NotImplementedError``/``ValueError`` raise
sites and dialect-specific DDL paths).  They are used by
:mod:`tortoise.migrations.planner` to validate a complete ordered diff *before*
it is handed to an executor, so an unsupported combination never leaves a
half-applied plan behind.

The universal "automatic field type altering" guard lives in
:meth:`BaseSchemaEditor.alter_field` and therefore applies to every profile;
it is checked separately by the planner.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tortoise.backends.base.client import BaseDBAsyncClient

# Canonical dialect keys mirror the schema editors' ``DIALECT`` class attribute
# and ``Capabilities.dialect`` values.
SQLITE = "sqlite"
POSTGRES = "postgres"
MYSQL = "mysql"
MSSQL = "mssql"
ORACLE = "oracle"
GENERIC = "sql"


@dataclass(frozen=True)
class DialectProfile:
    """Capabilities of a database dialect relevant to migration operations."""

    name: str
    """Canonical dialect key (``sqlite``/``postgres``/``mysql``/``mssql``/
    ``oracle``/``sql``)."""

    known: bool
    """``False`` for an unknown/generic dialect: dialect-specific gates are then
    skipped so a plan is not rejected on guesswork."""

    display_name: str

    supports_partial_unique_constraints: bool
    """Whether ``AddConstraint(UniqueConstraint(condition=...))`` is executable.

    The PostgreSQL editor renders a partial unique index; the SQLite/MySQL and
    base editors raise ``NotImplementedError`` for a conditioned unique
    constraint.
    """

    supports_transactional_ddl: bool
    """Whether DDL can be rolled back inside a transaction
    (``Capabilities.can_rollback_ddl``)."""

    supports_native_rename_constraint: bool
    """Whether ``ALTER TABLE ... RENAME CONSTRAINT`` is emitted natively.

    Dialects without it fall back to drop+add in the editors, which is still
    executable, so this is informational rather than a blocking gate.
    """

    supports_schemas: bool
    """Whether real schema creation/qualification is supported."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "known": self.known,
            "display_name": self.display_name,
            "supports_partial_unique_constraints": self.supports_partial_unique_constraints,
            "supports_transactional_ddl": self.supports_transactional_ddl,
            "supports_native_rename_constraint": self.supports_native_rename_constraint,
            "supports_schemas": self.supports_schemas,
        }


_GENERIC = DialectProfile(
    name=GENERIC,
    known=False,
    display_name="generic SQL",
    supports_partial_unique_constraints=False,
    supports_transactional_ddl=False,
    supports_native_rename_constraint=True,
    supports_schemas=False,
)

_PROFILES: dict[str, DialectProfile] = {
    SQLITE: DialectProfile(
        name=SQLITE,
        known=True,
        display_name="SQLite",
        # SqliteSchemaEditor.add_constraint raises for UniqueConstraint.condition.
        supports_partial_unique_constraints=False,
        supports_transactional_ddl=True,
        # SQLite has no RENAME CONSTRAINT; the editor renames the backing index
        # (drop+create fallback via RENAME_INDEX_TEMPLATE = None).
        supports_native_rename_constraint=False,
        supports_schemas=False,
    ),
    POSTGRES: DialectProfile(
        name=POSTGRES,
        known=True,
        display_name="PostgreSQL",
        supports_partial_unique_constraints=True,
        supports_transactional_ddl=True,
        supports_native_rename_constraint=True,
        supports_schemas=True,
    ),
    MYSQL: DialectProfile(
        name=MYSQL,
        known=True,
        display_name="MySQL/MariaDB",
        # MySQLSchemaEditor.add_constraint raises for conditioned unique
        # constraints; partial indexes are not supported either.
        supports_partial_unique_constraints=False,
        supports_transactional_ddl=False,
        # The MySQL editor reuses ``ALTER TABLE ... RENAME INDEX`` for constraint
        # renames, which works for unique constraints backed by indexes.
        supports_native_rename_constraint=True,
        supports_schemas=False,
    ),
    MSSQL: DialectProfile(
        name=MSSQL,
        known=True,
        display_name="Microsoft SQL Server",
        # MSSQLSchemaEditor inherits the base add_constraint guard that raises
        # for conditioned unique constraints.
        supports_partial_unique_constraints=False,
        supports_transactional_ddl=False,
        supports_native_rename_constraint=True,
        supports_schemas=True,
    ),
    ORACLE: DialectProfile(
        name=ORACLE,
        known=True,
        display_name="Oracle",
        # OracleSchemaEditor inherits the base add_constraint guard.
        supports_partial_unique_constraints=False,
        supports_transactional_ddl=True,
        supports_native_rename_constraint=True,
        supports_schemas=True,
    ),
    GENERIC: _GENERIC,
}

# Driver/engine aliases that may appear in ``Capabilities.dialect`` or an engine
# module path.
_ALIASES: dict[str, str] = {
    "postgresql": POSTGRES,
    "pg": POSTGRES,
    "asyncpg": POSTGRES,
    "psycopg": POSTGRES,
    "psycopg2": POSTGRES,
    "postgres": POSTGRES,
    "mariadb": MYSQL,
    "aiomysql": MYSQL,
    "asyncmy": MYSQL,
    "pymysql": MYSQL,
    "mysql": MYSQL,
    "sqlserver": MSSQL,
    "mssql": MSSQL,
    "odbc": MSSQL,
    "oracle": ORACLE,
    "sqlite": SQLITE,
    "aiosqlite": SQLITE,
    "sql": GENERIC,
    "": GENERIC,
}

# Engine module path fragments -> canonical dialect (mirrors
# MigrationExecutor._schema_editor's module detection).
_ENGINE_FRAGMENTS: tuple[tuple[str, str], ...] = (
    ("sqlite", SQLITE),
    ("asyncpg", POSTGRES),
    ("psycopg", POSTGRES),
    ("base_postgres", POSTGRES),
    ("mysql", MYSQL),
    ("aiomysql", MYSQL),
    ("asyncmy", MYSQL),
    ("mssql", MSSQL),
    ("odbc", MSSQL),
    ("oracle", ORACLE),
)


def profile_for_dialect(dialect: str | None) -> DialectProfile:
    """Return the profile for a dialect name/alias.

    Unknown dialects resolve to the generic profile with ``known=False``.
    """
    if not dialect:
        return _GENERIC
    key = str(dialect).strip().lower()
    canonical = _ALIASES.get(key)
    if canonical is not None:
        return _PROFILES[canonical]
    for fragment, canonical_name in _ENGINE_FRAGMENTS:
        if fragment in key:
            return _PROFILES[canonical_name]
    return DialectProfile(
        name=key,
        known=False,
        display_name=key,
        supports_partial_unique_constraints=False,
        supports_transactional_ddl=False,
        supports_native_rename_constraint=True,
        supports_schemas=False,
    )


def profile_for_engine(engine: str | None) -> DialectProfile:
    """Resolve a profile from a Tortoise engine path such as
    ``tortoise.backends.sqlite``."""
    if not engine:
        return _GENERIC
    text = str(engine).lower()
    for fragment, canonical in _ENGINE_FRAGMENTS:
        if fragment in text:
            return _PROFILES[canonical]
    return _GENERIC


def profile_for_connection(connection: BaseDBAsyncClient | Any | None) -> DialectProfile:
    """Resolve the profile for a live (or fake) DB client.

    Uses ``capabilities.dialect`` first and falls back to the client class
    module name, matching :meth:`MigrationExecutor._schema_editor`.
    """
    if connection is None:
        return _GENERIC
    capabilities = getattr(connection, "capabilities", None)
    dialect = getattr(capabilities, "dialect", None)
    if dialect:
        return profile_for_dialect(str(dialect))
    module = type(connection).__module__ or ""
    for fragment, canonical in _ENGINE_FRAGMENTS:
        if fragment in module.lower():
            return _PROFILES[canonical]
    return _GENERIC


def resolve_profile(
    dialect: str | DialectProfile | BaseDBAsyncClient | Any | None,
) -> DialectProfile:
    """Normalise any accepted dialect argument into a :class:`DialectProfile`."""
    if dialect is None:
        return _GENERIC
    if isinstance(dialect, DialectProfile):
        return dialect
    if isinstance(dialect, str):
        # An engine path contains dots/backends; a plain dialect name does not.
        if "backends" in dialect or "." in dialect and dialect.split(".")[0] == "tortoise":
            return profile_for_engine(dialect)
        return profile_for_dialect(dialect)
    return profile_for_connection(dialect)
