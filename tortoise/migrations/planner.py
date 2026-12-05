"""Complete-diff migration planning with dialect capability validation.

The historical generator appended operations one by one and only discovered that
a dialect could not execute them while the migration was already being applied
(typically after earlier operations had already run).  This module turns that
flow inside out:

1. :class:`MigrationPlanner` builds the **complete ordered diff** first
   (:class:`~tortoise.migrations.schema_generator.operation_generator.OperationGenerator`).
2. The table/foreign-key graph is analysed for cycles that would make the
   ordering impossible, with every cycle reported as concrete table/relation
   chains.
3. Every operation is validated against a :class:`~tortoise.migrations.dialect.DialectProfile`
   that mirrors the schema editors' real capability boundaries.  All problems
   are collected at once.
4. A valid :class:`MigrationPlan` is returned with the ordered operations; an
   invalid plan raises :class:`MigrationPlanValidationError` /
   :class:`CircularTableDependencyError` carrying the full report.

The whole process is read-only with respect to the input :class:`State`
snapshots and performs no database I/O, so a failed planning run can never
leave the current state or database modified.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from tortoise.fields.relational import (
    ForeignKeyFieldInstance,
    ManyToManyFieldInstance,
    OneToOneFieldInstance,
)
from tortoise.migrations.constraints import UniqueConstraint
from tortoise.migrations.dialect import DialectProfile, resolve_profile
from tortoise.migrations.exceptions import (
    CircularTableDependencyError,
    MigrationPlanValidationError,
)
from tortoise.migrations.operations import (
    AddConstraint,
    AlterField,
    Operation,
    TortoiseOperation,
)
from tortoise.migrations.schema_generator.operation_generator import OperationGenerator

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tortoise.migrations.schema_generator.state import ModelState, State

ModelKey = tuple[str, str]

RELATION_FIELD_TYPES = (
    ForeignKeyFieldInstance,
    OneToOneFieldInstance,
    ManyToManyFieldInstance,
)


# ---------------------------------------------------------------------------
# Cycle analysis
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TableRelation:
    """One directed foreign-key/M2M edge between two tables."""

    source_app: str
    source_table: str
    field: str
    target_app: str
    target_table: str
    kind: str = "fk"  # "fk" | "one_to_one" | "m2m"
    through: str | None = None

    @property
    def source_key(self) -> ModelKey:
        return (self.source_app, self.source_table)

    @property
    def target_key(self) -> ModelKey:
        return (self.target_app, self.target_table)

    def hop_label(self) -> str:
        through = f" (through {self.through})" if self.through else ""
        return (
            f"{self.source_app}.{self.source_table}."
            f"{self.field}[{self.kind}]{through} -> "
            f"{self.target_app}.{self.target_table}"
        )


@dataclass(frozen=True)
class TableCycle:
    """An elementary cycle of distinct tables.

    ``relations`` is the closed chain of edges; the target of the last edge
    equals the source of the first.
    """

    relations: tuple[TableRelation, ...]

    @property
    def tables(self) -> list[str]:
        seen: list[str] = []
        for relation in self.relations:
            label = f"{relation.source_app}.{relation.source_table}"
            if label not in seen:
                seen.append(label)
        last = self.relations[-1]
        closing = f"{last.target_app}.{last.target_table}"
        if closing not in seen:
            seen.append(closing)
        return seen

    def describe(self) -> str:
        chain = " -> ".join(
            f"{relation.source_app}.{relation.source_table} via {relation.field}"
            for relation in self.relations
        )
        closing = self.relations[-1].target_app
        closing_table = self.relations[-1].target_table
        return f"{chain} -> {closing}.{closing_table}"


def _relation_target_key(field: Any) -> ModelKey | None:
    model_name = getattr(field, "model_name", None)
    if isinstance(model_name, str):
        parts = model_name.split(".")
        if len(parts) == 2:
            return (parts[0], parts[1])
        return None
    if model_name is not None:
        meta = getattr(model_name, "_meta", None)
        app = getattr(meta, "app", None) or ""
        name = getattr(model_name, "__name__", None)
        if name:
            return (app, name)
    return None


def extract_table_edges(
    state: State, app_labels: Sequence[str] | None = None
) -> dict[ModelKey, set[TableRelation]]:
    """Build the directed table dependency graph from a model state.

    Only forward relation fields (FK / OneToOne / M2M) contribute edges;
    backward relations are not stored in ``ModelState.fields``.
    """
    app_set = set(app_labels) if app_labels else None
    edges: dict[ModelKey, set[TableRelation]] = {}
    for (app_label, model_name), model_state in state.models.items():
        if app_set is not None and app_label not in app_set:
            continue
        # Graph nodes are (app, model name): the identifiers operations carry.
        source_key: ModelKey = (app_label, model_name)
        for field_name, relation_field in model_state.fields.items():
            if not isinstance(relation_field, RELATION_FIELD_TYPES):
                continue
            target_key = _relation_target_key(relation_field)
            if target_key is None:
                continue
            if isinstance(relation_field, ManyToManyFieldInstance):
                kind = "m2m"
            elif isinstance(relation_field, OneToOneFieldInstance):
                kind = "one_to_one"
            else:
                kind = "fk"
            through = getattr(relation_field, "through", None)
            through_name = through if isinstance(through, str) else None
            relation = TableRelation(
                source_app=app_label,
                source_table=model_name,
                field=field_name,
                target_app=target_key[0],
                target_table=target_key[1],
                kind=kind,
                through=through_name,
            )
            edges.setdefault(source_key, set()).add(relation)
    return edges


def find_table_cycles(edges: dict[ModelKey, set[TableRelation]]) -> list[TableCycle]:
    """Return all elementary cycles of length >= 2 in ``edges``.

    Self-referential edges (``A -> A``) are legal in SQL and are deliberately
    ignored.  Each cycle is reported once, canonicalised by starting the DFS at
    the lexicographically smallest node of the cycle.
    """
    adjacency: dict[ModelKey, list[TableRelation]] = {
        key: sorted(
            rels,
            key=lambda rel: (rel.target_app, rel.target_table, rel.field, rel.kind),
        )
        for key, rels in edges.items()
    }
    cycles: list[TableCycle] = []
    seen_cycles: set[tuple[tuple[ModelKey, ModelKey, str], ...]] = set()

    for start in sorted(adjacency):
        # Iterative DFS carrying the current node path and the edge chain.
        # Each stack frame is (node, path_nodes, chain, next_edge_index).
        stack: list[tuple[ModelKey, list[ModelKey], list[TableRelation], int]] = [
            (start, [start], [], 0)
        ]
        while stack:
            node, path, chain, edge_index = stack[-1]
            outgoing = adjacency.get(node, [])
            if edge_index >= len(outgoing):
                stack.pop()
                continue
            relation = outgoing[edge_index]
            stack[-1] = (node, path, chain, edge_index + 1)

            target = relation.target_key
            if target == start:
                # Closing edge back to the smallest node of the cycle.
                if len(path) >= 2:  # ignore self-loops
                    cycle_relations = tuple(chain + [relation])
                    canonical = tuple(
                        (rel.source_key, rel.target_key, rel.field) for rel in cycle_relations
                    )
                    if canonical not in seen_cycles:
                        seen_cycles.add(canonical)
                        cycles.append(TableCycle(relations=cycle_relations))
                continue
            if target in path or target < start:
                continue
            if target not in adjacency:
                # Target table is outside the analysed graph (e.g. an app that
                # was filtered out); it cannot close a cycle inside this graph.
                continue
            stack.append((target, path + [target], chain + [relation], 0))

    cycles.sort(key=lambda cycle: cycle.describe())
    return cycles


def detect_table_cycles(state: State, app_labels: Sequence[str] | None = None) -> list[TableCycle]:
    """Convenience wrapper: extract edges from ``state`` and find cycles."""
    return find_table_cycles(extract_table_edges(state, app_labels))


# ---------------------------------------------------------------------------
# Capability validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CapabilityIssue:
    """A single dialect incompatibility found while validating a plan."""

    code: str
    message: str
    dialect: str
    operation_index: int
    operation_type: str
    model_name: str | None = None
    location: str = ""
    suggestion: str | None = None
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "dialect": self.dialect,
            "operation_index": self.operation_index,
            "operation_type": self.operation_type,
            "model_name": self.model_name,
            "location": self.location,
            "suggestion": self.suggestion,
            "severity": self.severity,
        }


def _resolve_model_state(
    state: State | None,
    model_name: str | None,
    app_labels: Sequence[str] | None,
) -> ModelState | None:
    if state is None or model_name is None:
        return None
    app_set = set(app_labels) if app_labels else None
    candidates = [
        model_state
        for (app_label, name), model_state in state.models.items()
        if name == model_name and (app_set is None or app_label in app_set)
    ]
    if not candidates and app_set is not None:
        # Fall back to an unfiltered lookup for plans spanning multiple apps.
        candidates = [
            model_state
            for (app_label, name), model_state in state.models.items()
            if name == model_name
        ]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        return candidates[0]
    return None


def _generated_sql(field: Any, dialect: str) -> str | None:
    if not getattr(field, "generated", False):
        return None
    try:
        return field.get_for_dialect(dialect, "GENERATED_SQL")
    except Exception:  # dialect-specific fields may lack the key
        try:
            return field.get_for_dialect("sql", "GENERATED_SQL")
        except Exception:
            return None


def _check_alter_field(
    operation: AlterField,
    index: int,
    profile: DialectProfile,
    *,
    old_state: State | None,
    app_labels: Sequence[str] | None,
) -> list[CapabilityIssue]:
    issues: list[CapabilityIssue] = []
    new_field = operation.field
    old_model_state = _resolve_model_state(old_state, operation.model_name, app_labels)
    old_field = None
    if old_model_state is not None:
        old_field = old_model_state.fields.get(operation.name)

    location = f"{operation.model_name}.{operation.name}"

    # Mirror BaseSchemaEditor.alter_field's universal field_type guard.  That
    # guard runs before any dialect-specific _alter_field dispatch, so a change
    # of the Python field class (e.g. IntField -> CharField) is unexecutable on
    # every dialect with the auto-generated AlterField operation.
    old_type = getattr(old_field, "field_type", None) if old_field is not None else None
    new_type = getattr(new_field, "field_type", None)
    if (
        old_field is not None
        and old_type is not None
        and new_type is not None
        and old_type != new_type
    ):
        old_type_name = getattr(old_type, "__name__", str(old_type))
        new_type_name = getattr(new_type, "__name__", str(new_type))
        issues.append(
            CapabilityIssue(
                code="FIELD_TYPE_CHANGE_UNSUPPORTED",
                message=(
                    f"Automatic field type altering is not supported yet for field "
                    f"'{operation.name}' on model '{operation.model_name}' "
                    f"({old_type_name} -> {new_type_name}). The generated AlterField "
                    "operation raises 'Automatic field type altering is not supported "
                    "yet' on every dialect, after earlier operations in the same "
                    "migration may already have run."
                ),
                dialect=profile.name,
                operation_index=index,
                operation_type=type(operation).__name__,
                model_name=operation.model_name,
                location=location,
                suggestion=(
                    "Replace the AlterField with RemoveField + AddField (plus the "
                    "matching index/constraint operations), or emit an explicit "
                    "table-rebuild migration for the target dialect."
                ),
            )
        )

    # Mirror BaseSchemaEditor._alter_generated_field.
    if (
        old_field is not None
        and not getattr(old_field, "pk", False)
        and not getattr(new_field, "pk", False)
    ):
        old_generated_sql = _generated_sql(old_field, profile.name)
        new_generated_sql = _generated_sql(new_field, profile.name)
        if (getattr(old_field, "generated", False) or getattr(new_field, "generated", False)) and (
            old_generated_sql != new_generated_sql
        ):
            issues.append(
                CapabilityIssue(
                    code="GENERATED_FIELD_CHANGE_UNSUPPORTED",
                    message=(
                        f"Modifying generated field '{operation.name}' on model "
                        f"'{operation.model_name}' is not supported by the schema "
                        "editor; the field must be removed and re-added with the new "
                        "definition."
                    ),
                    dialect=profile.name,
                    operation_index=index,
                    operation_type=type(operation).__name__,
                    model_name=operation.model_name,
                    location=location,
                    suggestion="Use RemoveField + AddField with the new generated definition.",
                )
            )

    return issues


def _check_add_constraint(
    operation: AddConstraint, index: int, profile: DialectProfile
) -> list[CapabilityIssue]:
    constraint = operation.constraint
    if not isinstance(constraint, UniqueConstraint):
        return []
    condition = constraint.condition
    if condition and not profile.supports_partial_unique_constraints and profile.known:
        return [
            CapabilityIssue(
                code="PARTIAL_UNIQUE_CONSTRAINT_UNSUPPORTED",
                message=(
                    f"Partial unique constraint on {operation.model_name} "
                    f"(fields={tuple(constraint.fields)}, condition={condition!r}) is "
                    f"not supported on dialect {profile.display_name!r}; its schema "
                    "editor raises NotImplementedError at execution time."
                ),
                dialect=profile.name,
                operation_index=index,
                operation_type=type(operation).__name__,
                model_name=operation.model_name,
                location=f"{operation.model_name}:{','.join(constraint.fields)}",
                suggestion="Use PostgreSQL for conditional unique constraints, or model "
                "the constraint as a plain unique constraint/index.",
            )
        ]
    return []


def validate_operation(
    operation: Operation,
    index: int,
    profile: DialectProfile,
    *,
    old_state: State | None = None,
    app_labels: Sequence[str] | None = None,
) -> list[CapabilityIssue]:
    """Validate a single ordered operation against a dialect profile."""
    if isinstance(operation, AlterField):
        return _check_alter_field(
            operation,
            index,
            profile,
            old_state=old_state,
            app_labels=app_labels,
        )
    if isinstance(operation, AddConstraint):
        return _check_add_constraint(operation, index, profile)
    return []


def validate_operations(
    operations: Sequence[Operation],
    profile: DialectProfile | str | None = None,
    *,
    old_state: State | None = None,
    app_labels: Sequence[str] | None = None,
) -> list[CapabilityIssue]:
    """Validate every operation in order and return all collected issues."""
    dialect_profile = resolve_profile(profile)
    issues: list[CapabilityIssue] = []
    for index, operation in enumerate(operations):
        issues.extend(
            validate_operation(
                operation,
                index,
                dialect_profile,
                old_state=old_state,
                app_labels=app_labels,
            )
        )
    return issues


# ---------------------------------------------------------------------------
# Plan aggregate
# ---------------------------------------------------------------------------


@dataclass
class MigrationPlan:
    """A complete, ordered migration diff together with its validation result."""

    dialect: str
    operations: list[TortoiseOperation]
    issues: list[CapabilityIssue] = field(default_factory=list)
    cycles: list[TableCycle] = field(default_factory=list)
    app_labels: tuple[str, ...] | None = None

    @property
    def is_valid(self) -> bool:
        return not self.issues and not self.cycles

    @property
    def blocking_issues(self) -> list[CapabilityIssue]:
        return list(self.issues)

    def raise_if_invalid(self) -> None:
        """Raise the aggregated planning error(s) if the plan is not executable."""
        if self.cycles:
            raise CircularTableDependencyError(self.cycles)
        if self.issues:
            raise MigrationPlanValidationError(self.issues, plan=self)

    def render(self) -> list[str]:
        """Return a human-readable, ordered representation of the plan."""
        lines = [f"# Dialect: {self.dialect} | {len(self.operations)} ordered operation(s)"]
        for index, operation in enumerate(self.operations, start=1):
            lines.append(f"{index:04d}. {operation.describe()}")
        for issue in self.issues:
            lines.append(f"! [{issue.code}] {issue.location} {issue.message}")
        for cycle in self.cycles:
            lines.append(f"! [CIRCULAR_DEPENDENCY] {cycle.describe()}")
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "dialect": self.dialect,
            "valid": self.is_valid,
            "app_labels": list(self.app_labels) if self.app_labels else None,
            "operations": [type(op).__name__ for op in self.operations],
            "issues": [issue.to_dict() for issue in self.issues],
            "cycles": [
                {"tables": cycle.tables, "chain": cycle.describe()} for cycle in self.cycles
            ],
        }


class MigrationPlanner:
    """Build a complete diff between two :class:`State` snapshots and validate it.

    Usage::

        planner = MigrationPlanner(old_state, new_state, dialect="sqlite")
        plan = planner.build()          # always returns the full analysis
        operations = planner.plan()     # raises on cycles/dialect incompatibility

    The planner is synchronous and side-effect free: it never touches the
    database and never mutates either state snapshot.
    """

    def __init__(
        self,
        old_state: State,
        new_state: State,
        *,
        dialect: str | DialectProfile | Any | None = None,
        app_labels: Sequence[str] | None = None,
    ) -> None:
        self.old_state = old_state
        self.new_state = new_state
        self.app_labels: tuple[str, ...] | None = tuple(app_labels) if app_labels else None
        self.profile = resolve_profile(dialect)

    def build(self) -> MigrationPlan:
        """Assemble the full ordered diff and run all validation checks."""
        operations = OperationGenerator(self.old_state, self.new_state).generate(
            app_labels=list(self.app_labels) if self.app_labels else None
        )
        cycles = detect_table_cycles(self.new_state, self.app_labels)
        issues = validate_operations(
            operations,
            self.profile,
            old_state=self.old_state,
            app_labels=self.app_labels,
        )
        return MigrationPlan(
            dialect=self.profile.name,
            operations=operations,
            issues=issues,
            cycles=cycles,
            app_labels=self.app_labels,
        )

    def plan(self) -> list[TortoiseOperation]:
        """Return the ordered operations, or raise the full validation report."""
        plan = self.build()
        plan.raise_if_invalid()
        return plan.operations


def build_migration_plan(
    old_state: State,
    new_state: State,
    *,
    dialect: str | DialectProfile | Any | None = None,
    app_labels: Sequence[str] | None = None,
) -> MigrationPlan:
    """Functional wrapper around :class:`MigrationPlanner.build`."""
    return MigrationPlanner(old_state, new_state, dialect=dialect, app_labels=app_labels).build()


def plan_migration_operations(
    old_state: State,
    new_state: State,
    *,
    dialect: str | DialectProfile | Any | None = None,
    app_labels: Sequence[str] | None = None,
) -> list[TortoiseOperation]:
    """Build and validate the ordered operations; raises on any blocker."""
    return MigrationPlanner(old_state, new_state, dialect=dialect, app_labels=app_labels).plan()


# Descriptive alias for callers that think of the planner as the plan builder.
MigrationPlanBuilder = MigrationPlanner
