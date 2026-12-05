"""Config-level lifecycle runner for migrations.

This is the public, configuration-driven counterpart of
:class:`~tortoise.migrations.runner.MigrationRunner`.  It mirrors the connection
grouping and target parsing of :mod:`tortoise.migrations.api.migrate` but runs
every connection job through a lifecycle runner and returns one
:class:`~tortoise.migrations.runner.MigrationRunResult` per connection job, so
callers can observe the ``success`` / ``failed`` / ``cancelled`` terminal state
without wrapping the executor themselves.

Connection shutdown semantics are unchanged from :func:`tortoise.migrations.api.migrate`:
this function initialises Tortoise (connections are created lazily) and the
caller / CLI context owns ``Tortoise.close_connections()``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tortoise import Tortoise
from tortoise.config import TortoiseConfig
from tortoise.connection import get_connection
from tortoise.migrations.api.migrate import _parse_targets
from tortoise.migrations.executor import MigrationExecutor
from tortoise.migrations.runner import MigrationJob, MigrationRunner, MigrationRunResult


async def run_migrations(
    *,
    config: dict[str, Any] | TortoiseConfig | None = None,
    config_file: str | None = None,
    app_labels: Sequence[str] | None = None,
    target: str | None = None,
    max_concurrency: int = 1,
) -> list[MigrationRunResult]:
    """Plan, dialect-validate and run migrations for configured apps.

    Returns one terminal :class:`MigrationRunResult` per connection job.  A
    dialect/cycle validation failure or execution error is captured as a
    ``failed`` result (with the full issue/error record) rather than raised,
    while cooperative cancellation produces a ``cancelled`` result.
    """
    if config is None and config_file is None:
        raise ValueError("run_migrations requires a config or config_file")
    resolved = TortoiseConfig.resolve_args(config, config_file).to_dict()
    if not resolved:
        raise ValueError("run_migrations requires a config or config_file")

    await Tortoise.init(config=resolved, init_connections=False)

    configured_apps = resolved.get("apps", {})
    selected_apps = list(app_labels) if app_labels else list(configured_apps.keys())
    for label in selected_apps:
        if label not in configured_apps:
            raise ValueError(f"Unknown app label {label}")

    # Same scoping rationale as api.migrate: the executor needs the full
    # configured_apps so StateApps can resolve cross-app FK references.
    apps_by_connection: dict[str, dict[str, dict[str, Any]]] = {}
    for label in selected_apps:
        app_config = configured_apps[label]
        connection_name = app_config.get("default_connection", "default")
        apps_by_connection.setdefault(connection_name, {})[label] = app_config

    targets = _parse_targets(target, selected_apps)

    runner = MigrationRunner(max_concurrency=max_concurrency)
    jobs: list[MigrationJob] = []
    for connection_name, connection_apps in apps_by_connection.items():
        executor_targets = [t for t in targets if t.app_label in connection_apps]
        if not executor_targets:
            continue
        connection = get_connection(connection_name)
        executor = MigrationExecutor(
            connection,
            connection_apps,
            all_apps_config=configured_apps,
        )
        jobs.append(MigrationJob(executor=executor, targets=executor_targets))

    if not jobs:
        return []
    return await runner.run_many(jobs)
