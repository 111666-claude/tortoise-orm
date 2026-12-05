"""Tests for the complete-diff migration planner and dialect validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.utils.purge import purge_app_modules
from tortoise import fields
from tortoise.indexes import Index, PartialIndex
from tortoise.migrations.autodetector import MigrationAutodetector
from tortoise.migrations.constraints import UniqueConstraint
from tortoise.migrations.exceptions import (
    CircularTableDependencyError,
    MigrationPlanValidationError,
)
from tortoise.migrations.operations import (
    AddConstraint,
    AddIndex,
    AlterField,
    CreateModel,
    RemoveConstraint,
    RemoveIndex,
)
from tortoise.migrations.planner import (
    MigrationPlanner,
    build_migration_plan,
    detect_table_cycles,
)
from tortoise.migrations.schema_generator.state import ModelState, State
from tortoise.migrations.schema_generator.state_apps import StateApps
from tortoise.models import Model


def build_state(app_label: str, *models: type[Model]) -> State:
    state = State(models={}, apps=StateApps())
    for model in models:
        state.models[(app_label, model.__name__)] = ModelState.make_from_model(app_label, model)
    return state


def make_model(
    model_name: str,
    table: str,
    meta_options: dict[str, Any] | None = None,
    /,
    *,
    app: str = "shop",
    **model_fields: fields.Field,
) -> type[Model]:
    options: dict[str, Any] = {"app": app, "table": table}
    if meta_options:
        options.update(meta_options)
    meta = type("Meta", (), options)
    return type(model_name, (Model,), {**model_fields, "Meta": meta})


# ---------------------------------------------------------------------------
# Headline scenario: type change + index change + constraint change at once
# ---------------------------------------------------------------------------


def _headline_states() -> tuple[State, State]:
    old_widget = make_model(
        "Widget",
        "widget",
        {
            "indexes": (Index(fields=("code",), name="idx_widget_code"),),
        },
        id=fields.IntField(pk=True),
        code=fields.CharField(max_length=32),
        name=fields.CharField(max_length=64),
    )
    new_widget = make_model(
        "Widget",
        "widget",
        {
            "indexes": (Index(fields=("code", "name"), name="idx_widget_code_name"),),
            "constraints": [UniqueConstraint(fields=("code", "name"), name="uq_widget_code_name")],
        },
        id=fields.IntField(pk=True),
        code=fields.IntField(),
        name=fields.CharField(max_length=64),
    )
    return build_state("shop", old_widget), build_state("shop", new_widget)


def test_planner_builds_complete_ordered_diff_before_validation() -> None:
    old_state, new_state = _headline_states()
    plan = MigrationPlanner(old_state, new_state, dialect="sqlite").build()

    types = [type(op) for op in plan.operations]
    # The complete diff contains every family of change, in generator order.
    assert AlterField in types
    assert RemoveIndex in types
    assert AddIndex in types
    assert RemoveConstraint in types or AddConstraint in types
    assert AddConstraint in types

    # AddIndex/AddConstraint are ordered after the field alteration.
    alter_idx = next(i for i, op in enumerate(plan.operations) if isinstance(op, AlterField))
    add_index_idx = next(i for i, op in enumerate(plan.operations) if isinstance(op, AddIndex))
    add_constraint_idx = next(
        i for i, op in enumerate(plan.operations) if isinstance(op, AddConstraint)
    )
    assert alter_idx < add_index_idx
    assert alter_idx < add_constraint_idx

    # The full ordered plan is renderable in one shot.
    rendered = plan.render()
    assert any("Alter field code on Widget" in line for line in rendered)
    assert any("Add index to Widget" in line for line in rendered)


def test_planner_reports_type_change_as_dialect_blocker_with_location() -> None:
    old_state, new_state = _headline_states()
    planner = MigrationPlanner(old_state, new_state, dialect="sqlite")
    plan = planner.build()

    assert not plan.is_valid
    codes = {issue.code for issue in plan.issues}
    assert "FIELD_TYPE_CHANGE_UNSUPPORTED" in codes

    issue = next(i for i in plan.issues if i.code == "FIELD_TYPE_CHANGE_UNSUPPORTED")
    assert issue.dialect == "sqlite"
    assert issue.model_name == "Widget"
    assert issue.location == "Widget.code"
    assert issue.operation_type == "AlterField"
    assert issue.operation_index == next(
        i for i, op in enumerate(plan.operations) if isinstance(op, AlterField)
    )
    assert "int" in issue.message and "str" in issue.message
    assert issue.suggestion

    with pytest.raises(MigrationPlanValidationError) as exc_info:
        planner.plan()
    error = exc_info.value
    assert len(error.issues) == len(plan.issues)
    message = str(error)
    assert "FIELD_TYPE_CHANGE_UNSUPPORTED" in message
    assert "Widget.code" in message
    assert "no changes were applied" in message


def test_planner_type_change_blocked_on_every_dialect() -> None:
    old_state, new_state = _headline_states()
    for dialect in ("sqlite", "postgres", "mysql", "mssql", "oracle", "asyncpg", None):
        plan = MigrationPlanner(old_state, new_state, dialect=dialect).build()
        assert any(i.code == "FIELD_TYPE_CHANGE_UNSUPPORTED" for i in plan.issues), dialect


def test_planner_collects_all_dialect_issues_at_once() -> None:
    old_widget = make_model(
        "Widget",
        "widget",
        id=fields.IntField(pk=True),
        code=fields.CharField(max_length=32),
        active=fields.BooleanField(),
    )
    new_widget = make_model(
        "Widget",
        "widget",
        {
            "constraints": [
                UniqueConstraint(
                    fields=("code",),
                    name="uq_partial_code",
                    condition="active = true",
                )
            ]
        },
        id=fields.IntField(pk=True),
        code=fields.IntField(),
        active=fields.BooleanField(),
    )
    old_state = build_state("shop", old_widget)
    new_state = build_state("shop", new_widget)

    sqlite_plan = MigrationPlanner(old_state, new_state, dialect="sqlite").build()
    codes = {issue.code for issue in sqlite_plan.issues}
    assert codes == {
        "FIELD_TYPE_CHANGE_UNSUPPORTED",
        "PARTIAL_UNIQUE_CONSTRAINT_UNSUPPORTED",
    }

    # PostgreSQL supports partial unique constraints, but the universal
    # field-type guard still blocks the auto AlterField.
    pg_plan = MigrationPlanner(old_state, new_state, dialect="postgres").build()
    assert {i.code for i in pg_plan.issues} == {"FIELD_TYPE_CHANGE_UNSUPPORTED"}

    # Unknown/generic dialect only enforces dialect-independent blockers.
    generic_plan = MigrationPlanner(old_state, new_state, dialect="mystery-db").build()
    assert {i.code for i in generic_plan.issues} == {"FIELD_TYPE_CHANGE_UNSUPPORTED"}


def test_partial_index_on_postgres_is_not_flagged() -> None:
    old_widget = make_model(
        "Widget", "widget", id=fields.IntField(pk=True), code=fields.CharField(max_length=32)
    )
    new_widget = make_model(
        "Widget",
        "widget",
        {
            "indexes": [
                PartialIndex(fields=("code",), name="idx_active", condition={"active": True})
            ]
        },
        id=fields.IntField(pk=True),
        code=fields.CharField(max_length=32),
        active=fields.BooleanField(default=True),
    )
    # Adding a brand-new PartialIndex via the diff generator: old has no indexes.
    new_state = build_state("shop", new_widget)
    old_state = build_state("shop", old_widget)
    plan = MigrationPlanner(old_state, new_state, dialect="postgres").build()
    assert plan.is_valid, [i.message for i in plan.issues]
    assert any(isinstance(op, AddIndex) for op in plan.operations)


# ---------------------------------------------------------------------------
# Circular table dependencies
# ---------------------------------------------------------------------------


def _cyclic_states() -> tuple[State, State]:
    # Two brand-new tables referencing each other in both directions.
    node_a = make_model(
        "NodeA",
        "node_a",
        id=fields.IntField(pk=True),
        b=fields.ForeignKeyField("shop.NodeB", related_name="a_links"),
    )
    node_b = make_model(
        "NodeB",
        "node_b",
        id=fields.IntField(pk=True),
        a=fields.ForeignKeyField("shop.NodeA", related_name="b_links"),
    )
    state = build_state("shop", node_a, node_b)
    empty = State(models={}, apps=StateApps())
    return empty, state


def test_cycle_detection_names_concrete_tables_and_relations() -> None:
    _old, new_state = _cyclic_states()
    edges = detect_table_cycles(new_state, app_labels=["shop"])
    assert len(edges) == 1
    cycle = edges[0]
    described = cycle.describe()
    assert "shop.NodeA" in described
    assert "shop.NodeB" in described
    assert ".b[" in described or "via b" in described
    assert ".a[" in described or "via a" in described
    assert set(cycle.tables) == {"shop.NodeA", "shop.NodeB"}


def test_planner_raises_circular_error_with_chain() -> None:
    old_state, new_state = _cyclic_states()
    planner = MigrationPlanner(old_state, new_state, dialect="sqlite", app_labels=["shop"])
    plan = planner.build()
    assert plan.cycles
    with pytest.raises(CircularTableDependencyError) as exc_info:
        planner.plan()
    message = str(exc_info.value)
    assert "shop.NodeA" in message and "shop.NodeB" in message
    assert "b" in message and "a" in message


def test_self_referential_fk_is_not_a_cycle_error() -> None:
    employee = make_model(
        "Employee",
        "employee",
        id=fields.IntField(pk=True),
        manager=fields.ForeignKeyField("shop.Employee", related_name="reports"),
    )
    state = build_state("shop", employee)
    cycles = detect_table_cycles(state, app_labels=["shop"])
    assert cycles == []
    plan = MigrationPlanner(State(models={}, apps=StateApps()), state, dialect="sqlite").build()
    assert plan.is_valid


def test_acyclic_fk_ordering_is_valid() -> None:
    team = make_model(
        "Team", "team", id=fields.IntField(pk=True), name=fields.CharField(max_length=32)
    )
    widget = make_model(
        "Widget",
        "widget",
        id=fields.IntField(pk=True),
        team=fields.ForeignKeyField("shop.Team"),
    )
    new_state = build_state("shop", team, widget)
    plan = build_migration_plan(State(models={}, apps=StateApps()), new_state, dialect="sqlite")
    assert plan.is_valid
    create_ops = [op for op in plan.operations if isinstance(op, CreateModel)]
    assert [op.name for op in create_ops] == ["Team", "Widget"]


# ---------------------------------------------------------------------------
# Compatibility: add / delete / rename / no-change stay valid
# ---------------------------------------------------------------------------


def test_plain_add_delete_rename_and_noop_remain_compatible() -> None:
    # Add model
    added = make_model("NewThing", "new_thing", id=fields.IntField(pk=True))
    empty = State(models={}, apps=StateApps())
    plan = MigrationPlanner(empty, build_state("shop", added), dialect="sqlite").build()
    assert plan.is_valid and any(isinstance(op, CreateModel) for op in plan.operations)

    # Delete model
    existing = build_state("shop", added)
    plan = MigrationPlanner(existing, empty, dialect="sqlite").build()
    assert plan.is_valid and any(type(op).__name__ == "DeleteModel" for op in plan.operations)

    # Rename model (same shape, new name/table)
    old_model = make_model("OldName", "old_table", id=fields.IntField(pk=True), x=fields.IntField())
    new_model = make_model("NewName", "new_table", id=fields.IntField(pk=True), x=fields.IntField())
    plan = MigrationPlanner(
        build_state("shop", old_model), build_state("shop", new_model), dialect="postgres"
    ).build()
    assert plan.is_valid
    assert any(type(op).__name__ == "RenameModel" for op in plan.operations)

    # No changes
    model = make_model("Same", "same", id=fields.IntField(pk=True), x=fields.IntField())
    state = build_state("shop", model)
    plan = MigrationPlanner(state, state, dialect="sqlite").build()
    assert plan.operations == [] and plan.is_valid


def test_planner_is_read_only_on_states() -> None:
    old_state, new_state = _headline_states()
    old_snapshot = {
        k: {n: f.describe(serializable=True) for n, f in ms.fields.items()}
        for k, ms in old_state.models.items()
    }
    new_snapshot = {
        k: {n: f.describe(serializable=True) for n, f in ms.fields.items()}
        for k, ms in new_state.models.items()
    }
    planner = MigrationPlanner(old_state, new_state, dialect="sqlite")
    with pytest.raises(MigrationPlanValidationError):
        planner.plan()
    # Building/validating must not mutate the snapshots.
    for key, fields_snapshot in old_snapshot.items():
        current = old_state.models[key].fields
        assert set(current) == set(fields_snapshot)
        for name, desc in fields_snapshot.items():
            assert current[name].describe(serializable=True) == desc
    for key, fields_snapshot in new_snapshot.items():
        current = new_state.models[key].fields
        assert set(current) == set(fields_snapshot)
        for name, desc in fields_snapshot.items():
            assert current[name].describe(serializable=True) == desc


def test_repeated_planning_is_deterministic_and_stateless() -> None:
    old_state, new_state = _headline_states()
    planner = MigrationPlanner(old_state, new_state, dialect="sqlite")
    plans = [planner.build() for _ in range(3)]
    assert [[type(op).__name__ for op in p.operations] for p in plans] == [
        [type(op).__name__ for op in plans[0].operations]
    ] * 3
    assert [i.code for p in plans for i in p.issues] == [i.code for i in plans[0].issues] * 3


# ---------------------------------------------------------------------------
# Autodetector integration: the generator validates before writing files
# ---------------------------------------------------------------------------


def _write_headline_migration_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    purge_app_modules("headline")
    package_dir = tmp_path / "headline"
    migrations_dir = package_dir / "migrations"
    migrations_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "__init__.py").write_text("", encoding="ascii")
    (migrations_dir / "__init__.py").write_text("", encoding="ascii")
    (migrations_dir / "0001_initial.py").write_text(
        "\n".join(
            [
                "from tortoise import fields, migrations",
                "from tortoise.migrations import operations as ops",
                "from tortoise.indexes import Index",
                "",
                "class Migration(migrations.Migration):",
                "    dependencies = []",
                "    operations = [",
                "        ops.CreateModel(",
                "            name='Widget',",
                "            fields=[",
                "                ('id', fields.IntField(primary_key=True)),",
                "                ('code', fields.CharField(max_length=32)),",
                "                ('name', fields.CharField(max_length=64)),",
                "            ],",
                "            options={",
                "                'indexes': (Index(fields=('code',), name='idx_widget_code'),),",
                "            },",
                "        ),",
                "    ]",
                "",
            ]
        ),
        encoding="ascii",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    return "headline.migrations"


@pytest.mark.asyncio
async def test_autodetector_fails_atomically_on_unsupported_combined_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_path = _write_headline_migration_package(tmp_path, monkeypatch)
    migrations_dir = tmp_path / "headline" / "migrations"
    before = sorted(p.name for p in migrations_dir.glob("*.py"))

    apps = StateApps()
    new_widget = make_model(
        "Widget",
        "widget",
        {
            "indexes": (Index(fields=("code", "name"), name="idx_widget_code_name"),),
            "constraints": [UniqueConstraint(fields=("code", "name"), name="uq_widget_code_name")],
        },
        app="headline",
        id=fields.IntField(pk=True),
        code=fields.IntField(),
        name=fields.CharField(max_length=64),
    )
    apps.register_model("headline", new_widget)

    autodetector = MigrationAutodetector(
        apps,
        {
            "headline": {
                "models": [],
                "default_connection": "default",
                "migrations": module_path,
            }
        },
        dialect="sqlite",
    )
    with pytest.raises(MigrationPlanValidationError, match="FIELD_TYPE_CHANGE_UNSUPPORTED"):
        await autodetector.changes()

    with pytest.raises(MigrationPlanValidationError):
        await autodetector.write()

    # No migration file was written and the package directory is unchanged.
    after = sorted(p.name for p in migrations_dir.glob("*.py"))
    assert after == before
    purge_app_modules("headline")


@pytest.mark.asyncio
async def test_autodetector_accepts_supported_index_constraint_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_path = _write_headline_migration_package(tmp_path, monkeypatch)

    apps = StateApps()
    # Same field type for code (CharField) — only index + constraint evolve.
    new_widget = make_model(
        "Widget",
        "widget",
        {
            "indexes": (Index(fields=("code", "name"), name="idx_widget_code_name"),),
            "constraints": [UniqueConstraint(fields=("code", "name"), name="uq_widget_code_name")],
        },
        app="headline",
        id=fields.IntField(pk=True),
        code=fields.CharField(max_length=32),
        name=fields.CharField(max_length=64),
    )
    apps.register_model("headline", new_widget)

    autodetector = MigrationAutodetector(
        apps,
        {
            "headline": {
                "models": [],
                "default_connection": "default",
                "migrations": module_path,
            }
        },
        dialect="sqlite",
    )
    writers = await autodetector.changes()
    assert len(writers) == 1
    assert any(isinstance(op, AddIndex) for op in writers[0].operations)
    assert any(isinstance(op, AddConstraint) for op in writers[0].operations)

    path = writers[0].write()
    assert Path(path).exists()
    purge_app_modules("headline")
