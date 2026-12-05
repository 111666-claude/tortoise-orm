"""Tests for the MigrationRunner terminal-state lifecycle and resource hygiene."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import pytest

from tests.utils.purge import purge_app_modules
from tortoise import Tortoise
from tortoise.context import TortoiseContext
from tortoise.migrations.api import run_migrations
from tortoise.migrations.executor import MigrationExecutor
from tortoise.migrations.runner import (
    MigrationJob,
    MigrationRunner,
    RunStatus,
    TerminalRecordStore,
)


def _write_package(
    tmp_path: Path, app_label: str, files: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> str:
    purge_app_modules(app_label)
    package_dir = tmp_path / app_label
    migrations_dir = package_dir / "migrations"
    migrations_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "__init__.py").write_text("", encoding="ascii")
    (migrations_dir / "__init__.py").write_text("", encoding="ascii")
    for name, content in files.items():
        (migrations_dir / name).write_text(content, encoding="ascii")
    monkeypatch.syspath_prepend(str(tmp_path))
    return f"{app_label}.migrations"


_INITIAL_WIDGET = """
from tortoise import fields, migrations
from tortoise.migrations import operations as ops

class Migration(migrations.Migration):
    dependencies = []
    operations = [
        ops.CreateModel(
            name='Widget',
            fields=[
                ('id', fields.IntField(primary_key=True)),
                ('name', fields.CharField(max_length=50)),
            ],
        ),
    ]
"""

_ADD_INDEX = """
from tortoise import migrations
from tortoise.indexes import Index
from tortoise.migrations import operations as ops

class Migration(migrations.Migration):
    dependencies = [('{app}', '0001_initial')]
    operations = [
        ops.AddIndex(model_name='Widget', index=Index(fields=('name',), name='idx_widget_name')),
    ]
"""

_INITIAL_AGE = """
from tortoise import fields, migrations
from tortoise.migrations import operations as ops

class Migration(migrations.Migration):
    dependencies = []
    operations = [
        ops.CreateModel(
            name='Widget',
            fields=[
                ('id', fields.IntField(primary_key=True)),
                ('age', fields.IntField()),
            ],
        ),
    ]
"""

_CHANGE_TYPE = """
from tortoise import fields, migrations
from tortoise.migrations import operations as ops

class Migration(migrations.Migration):
    dependencies = [('{app}', '0001_initial')]
    operations = [
        ops.AlterField(model_name='Widget', name='age', field=fields.CharField(max_length=20)),
    ]
"""


async def _sqlite_executor(
    tmp_path: Path, module_path: str, app_label: str, db_name: str = "lifecycle.sqlite3"
) -> tuple[TortoiseContext, MigrationExecutor, Any]:
    ctx = TortoiseContext()
    await ctx.__aenter__()
    ctx.connections._init_config(
        {
            "default": {
                "engine": "tortoise.backends.sqlite",
                "credentials": {"file_path": str(tmp_path / db_name)},
            }
        }
    )
    connection = ctx.connections.get("default")
    apps_config = {
        app_label: {
            "models": [],
            "default_connection": "default",
            "migrations": module_path,
        }
    }
    executor = MigrationExecutor(connection, apps_config)
    return ctx, executor, connection


@pytest.mark.asyncio
async def test_runner_success_terminal_state_and_repeat_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_path = _write_package(
        tmp_path,
        "lifeok",
        {
            "0001_initial.py": _INITIAL_WIDGET,
            "0002_add_index.py": _ADD_INDEX.format(app="lifeok"),
        },
        monkeypatch,
    )
    ctx, executor, connection = await _sqlite_executor(
        tmp_path, module_path, "lifeok", "ok.sqlite3"
    )
    try:
        runner = MigrationRunner()
        result = await runner.run(executor)

        assert result.status is RunStatus.SUCCESS
        assert result.succeeded
        record = result.record
        assert record.is_terminal
        assert record.dialect == "sqlite"
        assert record.total_steps == 2
        assert record.completed_steps == 2
        assert record.finished_at is not None

        _, tables = await connection.execute_query(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        table_names = {row["name"] for row in tables}
        assert "widget" in table_names
        assert "tortoise_migrations" in table_names

        _, rows = await connection.execute_query(
            "SELECT app, name FROM tortoise_migrations ORDER BY name"
        )
        assert [(row["app"], row["name"]) for row in rows] == [
            ("lifeok", "0001_initial"),
            ("lifeok", "0002_add_index"),
        ]

        _, indexes = await connection.execute_query(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_widget_name'"
        )
        assert len(indexes) == 1

        # Repeat with the same runner + executor: nothing new to apply, and no
        # extra connections/records corruption.
        connection_count_before = len(ctx.connections.all())
        result2 = await runner.run(executor)
        assert result2.status is RunStatus.SUCCESS
        assert result2.record.total_steps == 0
        assert len(ctx.connections.all()) == connection_count_before == 1

        terminal = runner.store.terminal()
        assert [r.status for r in terminal] == [RunStatus.SUCCESS, RunStatus.SUCCESS]
        assert runner.last_result is not None
        assert runner.last_result.record is result2.record

        # The runner never spawns its own concurrency primitives for a plain run.
        assert runner._semaphore is None
    finally:
        await ctx.__aexit__(None, None, None)
        purge_app_modules("lifeok")


@pytest.mark.asyncio
async def test_runner_failure_is_terminal_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_path = _write_package(
        tmp_path,
        "lifebad",
        {
            "0001_initial.py": _INITIAL_AGE,
            "0002_change_type.py": _CHANGE_TYPE.format(app="lifebad"),
        },
        monkeypatch,
    )
    ctx, executor, connection = await _sqlite_executor(
        tmp_path, module_path, "lifebad", "bad.sqlite3"
    )
    try:
        store = TerminalRecordStore()
        runner = MigrationRunner(store=store)
        result = await runner.run(executor)

        assert result.status is RunStatus.FAILED
        assert result.failed
        record = result.record
        assert record.error_type == "MigrationPlanValidationError"
        assert any(issue["code"] == "FIELD_TYPE_CHANGE_UNSUPPORTED" for issue in record.issues)
        assert record.finished_at is not None

        # Pre-flight failed before executor.migrate: no recorder table and no
        # application table were created.
        _, tables = await connection.execute_query(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
        assert {row["name"] for row in tables} == set()

        persisted = store.terminal()
        assert len(persisted) == 1
        assert persisted[0].run_id == record.run_id
    finally:
        await ctx.__aexit__(None, None, None)
        purge_app_modules("lifebad")


@pytest.mark.asyncio
async def test_runner_cancel_with_real_sqlite_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_path = _write_package(
        tmp_path,
        "lifecancel",
        {"0001_initial.py": _INITIAL_WIDGET},
        monkeypatch,
    )
    ctx, executor, connection = await _sqlite_executor(
        tmp_path, module_path, "lifecancel", "cancel.sqlite3"
    )
    try:
        runner = MigrationRunner()
        cancel_event = asyncio.Event()
        cancel_event.set()  # cancellation requested before the run starts

        result = await runner.run(executor, cancel_event=cancel_event)

        assert result.status is RunStatus.CANCELLED
        assert result.cancelled
        assert result.record.completed_steps == 0

        # The pre-execution cancellation gate must prevent all DDL/recorder I/O.
        _, tables = await connection.execute_query(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
        assert {row["name"] for row in tables} == set()
    finally:
        await ctx.__aexit__(None, None, None)
        purge_app_modules("lifecancel")


class _FakeStep:
    def __init__(self, app: str, name: str) -> None:
        self.app_label = app
        self.name = name


class _CancelableExecutor:
    """Duck-typed executor that simulates a step loop with cancellation hooks."""

    def __init__(
        self,
        *,
        total: int = 6,
        cancel_after: int | None = None,
        event: asyncio.Event | None = None,
        step_delay: float = 0.0,
    ) -> None:
        self.connection = None
        self.total = total
        self.executed = 0
        self.cancel_after = cancel_after
        self.event = event
        self.step_delay = step_delay
        self.migrate_calls = 0

    async def plan(self, targets: Any = None) -> list[_FakeStep]:
        return [_FakeStep("app", f"000{i:04d}") for i in range(self.total)]

    async def preflight_plan(self, plan: Any) -> None:
        return None

    async def migrate(
        self,
        targets: Any = None,
        *,
        fake: bool = False,
        dry_run: bool = False,
        direction: str = "both",
        progress: Any = None,
        cancel_check: Any = None,
    ) -> None:
        self.migrate_calls += 1
        for i in range(self.total):
            if cancel_check is not None and cancel_check():
                from tortoise.migrations.exceptions import MigrationCancelledError

                raise MigrationCancelledError("cancelled at boundary")
            if self.cancel_after is not None and i == self.cancel_after and self.event is not None:
                self.event.set()
            progress("apply_start", "app", f"000{i:04d}")
            self.executed += 1
            progress("apply_done", "app", f"000{i:04d}")
            if self.step_delay:
                await asyncio.sleep(self.step_delay)


@pytest.mark.asyncio
async def test_runner_cancel_before_execution_is_terminal() -> None:
    runner = MigrationRunner()
    event = asyncio.Event()
    event.set()
    fake = _CancelableExecutor()

    result = await runner.run(cast(MigrationExecutor, fake), cancel_event=event)

    assert result.status is RunStatus.CANCELLED
    assert result.cancelled
    assert result.record.cancelled is True
    assert result.record.total_steps == 6
    assert result.record.completed_steps == 0
    assert fake.migrate_calls == 0  # pre-flight gate stopped before execution


@pytest.mark.asyncio
async def test_runner_cancel_mid_run_stops_further_steps() -> None:
    event = asyncio.Event()
    fake = _CancelableExecutor(total=8, cancel_after=2, event=event)
    runner = MigrationRunner()

    result = await runner.run(cast(MigrationExecutor, fake), cancel_event=event)

    assert result.status is RunStatus.CANCELLED
    assert fake.executed == 2
    assert result.record.completed_steps == 2
    assert runner.store.terminal()[0].status is RunStatus.CANCELLED


@pytest.mark.asyncio
async def test_runner_request_cancel_from_another_task() -> None:
    fake = _CancelableExecutor(total=100, step_delay=0.002)
    runner = MigrationRunner()

    async def _cancel_soon() -> None:
        await asyncio.sleep(0.01)
        runner.request_cancel()

    cancel_task = asyncio.create_task(_cancel_soon())
    try:
        result = await runner.run(cast(MigrationExecutor, fake))
        assert result.status is RunStatus.CANCELLED
        assert fake.executed < 100
        assert fake.executed > 0
    finally:
        await cancel_task


class _ConcurrencyTracker:
    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0


class _CountingExecutor:
    def __init__(self, tracker: _ConcurrencyTracker) -> None:
        self.connection = None
        self.tracker = tracker

    async def plan(self, targets: Any = None) -> list[_FakeStep]:
        return []

    async def preflight_plan(self, plan: Any) -> None:
        return None

    async def migrate(self, targets: Any = None, **kwargs: Any) -> None:
        self.tracker.active += 1
        self.tracker.max_active = max(self.tracker.max_active, self.tracker.active)
        try:
            await asyncio.sleep(0.03)
        finally:
            self.tracker.active -= 1


@pytest.mark.asyncio
async def test_run_many_bounds_concurrency_and_releases_permits() -> None:
    tracker = _ConcurrencyTracker()
    runner = MigrationRunner(max_concurrency=2)
    jobs = [
        MigrationJob(executor=cast(MigrationExecutor, _CountingExecutor(tracker))) for _ in range(6)
    ]

    results = await runner.run_many(jobs)

    assert len(results) == 6
    assert all(r.succeeded for r in results)
    assert tracker.max_active <= 2
    assert tracker.max_active >= 1
    # Semaphore permits are all released after the gather.
    assert runner._semaphore is not None
    assert runner._semaphore._value == 2
    assert [r.status for r in runner.store.terminal()] == [RunStatus.SUCCESS] * 6


@pytest.mark.asyncio
async def test_terminal_store_persists_jsonl(tmp_path: Path) -> None:
    sink = tmp_path / "terminal-runs.jsonl"
    store = TerminalRecordStore(path=sink)
    runner = MigrationRunner(store=store)
    fake = _CancelableExecutor(total=1)

    result = await runner.run(cast(MigrationExecutor, fake), run_id="run-jsonl-1")
    # The fake executor runs all steps without raising, so the run succeeds and
    # the terminal record is additionally persisted as a JSONL line.
    assert result.status is RunStatus.SUCCESS

    lines = sink.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["run_id"] == "run-jsonl-1"
    assert payload["status"] == "success"
    assert payload["finished_at"]


@pytest.mark.asyncio
async def test_runner_rejects_bad_concurrency_and_closed_run() -> None:
    with pytest.raises(ValueError):
        MigrationRunner(max_concurrency=0)

    runner = MigrationRunner()
    await runner.aclose()
    with pytest.raises(RuntimeError):
        await runner.run(cast(MigrationExecutor, _CancelableExecutor()))


@pytest.mark.asyncio
async def test_runner_context_manager_closes() -> None:
    async with MigrationRunner() as runner:
        assert runner._closed is False
    assert runner._closed is True


def _api_config(tmp_path: Path, app_label: str, db_name: str, module_path: str) -> dict[str, Any]:
    # TortoiseConfig requires a non-empty models list; migration execution only
    # needs the migrations package, so point at an empty placeholder module.
    (tmp_path / "api_empty_models.py").write_text("", encoding="ascii")
    return {
        "connections": {
            "default": {
                "engine": "tortoise.backends.sqlite",
                "credentials": {"file_path": str(tmp_path / db_name)},
            }
        },
        "apps": {
            app_label: {
                "models": ["api_empty_models"],
                "default_connection": "default",
                "migrations": module_path,
            }
        },
    }


@pytest.mark.asyncio
async def test_run_migrations_api_reports_success_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_path = _write_package(
        tmp_path,
        "apiok",
        {"0001_initial.py": _INITIAL_WIDGET},
        monkeypatch,
    )
    config = _api_config(tmp_path, "apiok", "api_ok.sqlite3", module_path)
    try:
        results = await run_migrations(config=config, app_labels=["apiok"])
        assert len(results) == 1
        result = results[0]
        assert result.status is RunStatus.SUCCESS
        assert result.record.dialect == "sqlite"
        assert result.record.total_steps == 1

        conn = Tortoise.get_connection("default")
        _, tables = await conn.execute_query("SELECT name FROM sqlite_master WHERE type='table'")
        assert {"widget", "tortoise_migrations"} <= {row["name"] for row in tables}

        # The returned record is the verifiable terminal state.
        assert result.record.finished_at is not None
        assert result.to_dict()["status"] == "success"
    finally:
        await Tortoise.close_connections()
        await Tortoise._reset_apps()
        purge_app_modules("apiok")


@pytest.mark.asyncio
async def test_run_migrations_api_reports_failure_terminal_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_path = _write_package(
        tmp_path,
        "apibad",
        {
            "0001_initial.py": _INITIAL_AGE,
            "0002_change_type.py": _CHANGE_TYPE.format(app="apibad"),
        },
        monkeypatch,
    )
    config = _api_config(tmp_path, "apibad", "api_bad.sqlite3", module_path)
    try:
        results = await run_migrations(config=config, app_labels=["apibad"])
        assert len(results) == 1
        result = results[0]
        assert result.status is RunStatus.FAILED
        assert result.record.error_type == "MigrationPlanValidationError"
        assert any(
            issue["code"] == "FIELD_TYPE_CHANGE_UNSUPPORTED" for issue in result.record.issues
        )

        conn = Tortoise.get_connection("default")
        _, tables = await conn.execute_query("SELECT name FROM sqlite_master WHERE type='table'")
        assert {row["name"] for row in tables} == set()
    finally:
        await Tortoise.close_connections()
        await Tortoise._reset_apps()
        purge_app_modules("apibad")


@pytest.mark.asyncio
async def test_run_migrations_api_requires_config() -> None:
    with pytest.raises(ValueError, match="requires a config"):
        await run_migrations()
