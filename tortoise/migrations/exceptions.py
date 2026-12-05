from __future__ import annotations

from collections.abc import Sequence
from typing import Any


class TortoiseMigrationError(Exception):
    """Base migration error."""


class IncompatibleStateError(TortoiseMigrationError):
    """Raised when a migration operation can't be executed on a given State."""


class MigrationPlanError(TortoiseMigrationError):
    """Base class for errors raised while building or validating a migration plan.

    A plan is always assembled in full before this error is raised: the complete
    ordered diff is analysed first, so callers receive the whole set of problems
    at once instead of a partially appended, unexecutable plan.
    """


class MigrationPlanValidationError(MigrationPlanError):
    """A complete ordered diff was built, but one or more operations cannot be
    executed on the target dialect.

    All incompatibilities are reported together (never only the first failure),
    and no database write or migration-state mutation has occurred.

    :param issues: The :class:`~tortoise.migrations.planner.CapabilityIssue`
        objects found while validating the ordered operations.
    :param plan: The fully built (but invalid)
        :class:`~tortoise.migrations.planner.MigrationPlan`, when available.
    """

    def __init__(self, issues: Sequence[Any], *, plan: object | None = None) -> None:
        self.issues = list(issues)
        self.plan = plan
        super().__init__(self._format_message())

    def _dialect(self) -> str:
        plan_dialect = getattr(self.plan, "dialect", None)
        if plan_dialect:
            return str(plan_dialect)
        for issue in self.issues:
            dialect = getattr(issue, "dialect", None)
            if dialect:
                return str(dialect)
        return "unknown"

    def _format_message(self) -> str:
        count = len(self.issues)
        lines = [
            f"Migration plan validation failed for dialect {self._dialect()!r}: "
            f"{count} unsupported operation(s); no changes were applied."
        ]
        for index, issue in enumerate(self.issues, start=1):
            code = getattr(issue, "code", "issue")
            message = getattr(issue, "message", str(issue))
            location = getattr(issue, "location", "")
            suffix = f" ({location})" if location else ""
            lines.append(f"  {index}. [{code}]{suffix} {message}")
            suggestion = getattr(issue, "suggestion", None)
            if suggestion:
                lines.append(f"       suggestion: {suggestion}")
        return "\n".join(lines)


class CircularTableDependencyError(MigrationPlanError):
    """The table/foreign-key dependency graph contains a cycle of two or more
    distinct tables, so the operations cannot be ordered into an executable
    sequence.

    The message names every table and the relationship fields that form the
    cycle. Self-referential foreign keys (``A -> A``) are legal and are not
    reported.
    """

    def __init__(self, cycles: Sequence[Any]) -> None:
        self.cycles = list(cycles)
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        lines = [
            f"Circular table dependency detected ({len(self.cycles)} cycle(s)); "
            "the migration plan cannot be ordered:"
        ]
        for cycle in self.cycles:
            describe = getattr(cycle, "describe", None)
            lines.append(f"  - {describe() if callable(describe) else str(cycle)}")
        lines.append(
            "Break the cycle by creating one side without the circular foreign key "
            "and adding the constraint/index in a follow-up operation."
        )
        return "\n".join(lines)


class MigrationCancelledError(MigrationPlanError):
    """Raised when a migration run is cancelled at a safe step boundary.

    The run's terminal state is recorded as ``cancelled``; steps that had
    already completed remain recorded by the migration recorder.
    """
