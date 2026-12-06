"""
Versioned Pydantic contracts for Tortoise ORM models.

The plain :func:`tortoise.contrib.pydantic.pydantic_model_creator` generates a
Pydantic model from a Tortoise model.  That model is a good *serialisation*
shape, but an external contract usually adds three requirements that the
generator alone does not cover:

1. **One field description for the whole lifecycle.**  Generation
   (``create_pydantic_model``), input validation (``validate``) and output
   serialisation (``dump``/``dump_json``) all consume the same
   :class:`FieldSpec` objects, so a relation, its default or its alias cannot
   mean different things on the ORM side and on the wire.

2. **Presence is explicit.**  A relation key that is absent from a payload is
   a different statement from ``"relation": null``.  :class:`Presence` reports
   ``missing``/``null``/``set`` per field and the validated model keeps
   ``model_fields_set``.

3. **Contracts are versioned and migratable.**  A :class:`ContractSpec` carries
   a version, the current external alias and any legacy aliases that older
   clients still send.  A :class:`ContractRegistry` keeps every version alive
   during a migration window and resolves unknown versions to an explicit,
   observable degradation instead of failing silently.

The :class:`ContractMigrator` converts payloads between registered versions
(including alias-only renames).  The :class:`RolloutManager` gates the default
path behind a full validate-then-commit sequence and can roll back in-process
(no restart required), while old and new clients keep using their pinned
versions at the same time.

The module is additive: ``pydantic_model_creator`` and the JSON it produces are
unchanged.  New code opts into contracts via :func:`build_contract` /
:func:`contract_model_creator` or the :class:`ContractManager` facade.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from enum import Enum
from typing import TYPE_CHECKING, Any, cast, get_args, get_origin

from pydantic import AliasChoices, BaseModel, ConfigDict, ValidationError, create_model
from pydantic import Field as PydanticField
from pydantic.fields import FieldInfo

from tortoise import (
    BackwardFKRelation,
    BackwardOneToOneRelation,
    ForeignKeyFieldInstance,
    ManyToManyFieldInstance,
    OneToOneFieldInstance,
)
from tortoise.contrib.pydantic.base import PydanticModel
from tortoise.contrib.pydantic.descriptions import ModelDescription
from tortoise.contrib.pydantic.utils import get_annotations
from tortoise.fields import Field, JSONField
from tortoise.fields.data import CharEnumFieldInstance, IntEnumFieldInstance

if TYPE_CHECKING:  # pragma: nocoverage
    from tortoise.models import Model

__all__ = (
    "MISSING",
    # Sentinels / enums
    "UNSET",
    "Contract",
    "ContractDefinition",
    "ContractDegradedError",
    # Errors
    "ContractError",
    "ContractFacade",
    "ContractField",
    "ContractFieldError",
    # Facade / helpers
    "ContractManager",
    # Migration
    "ContractMigration",
    "ContractMigrationError",
    "ContractMigrationUnsafe",
    "ContractMigrator",
    # Registry / resolution
    "ContractRegistry",
    "ContractResult",
    "ContractRollout",
    "ContractSchema",
    "ContractSpec",
    "ContractValidationError",
    "ContractVersionSpec",
    "DegradationEvent",
    "DegradationPolicy",
    "FieldDescription",
    "FieldDescriptor",
    # Shared description / contract
    "FieldSpec",
    "MigrationBatchReport",
    "MigrationOutcome",
    "Presence",
    "RelationKind",
    "RelationPresence",
    "ResolvedContract",
    "RolloutController",
    "RolloutError",
    "RolloutEvent",
    # Rollout
    "RolloutManager",
    "RolloutValidationError",
    "StagingReport",
    "StagingState",
    "UnknownContractVersionError",
    "VersionedContract",
    "build_contract",
    "build_contract_versions",
    "contract_from_tortoise",
    "contract_model_creator",
    "default_contract_manager",
    "dump_contract",
    "fetch_contract_relations",
    "get_contract",
    "validate_contract",
)

# ---------------------------------------------------------------------------
# Sentinels and small enumerations
# ---------------------------------------------------------------------------


class _Unset:
    """Sentinel for "no value provided", distinct from ``None``."""

    __slots__ = ("_name",)

    def __init__(self, name: str = "UNSET") -> None:
        self._name = name

    def __repr__(self) -> str:
        return f"<{self._name}>"

    def __bool__(self) -> bool:
        return False

    def __reduce__(self) -> tuple[type[_Unset], tuple[str]]:
        return (_Unset, (self._name,))


UNSET: Any = _Unset("UNSET")
"""Marker for a field/argument that was not supplied at all."""

MISSING: Any = UNSET
"""Semantic alias for :data:`UNSET` when talking about absent payload keys."""


class Presence(str, Enum):
    """Whether a relation (or any field) was absent, explicitly null or set."""

    MISSING = "missing"
    """The key was not present in the payload."""

    NULL = "null"
    """The key was present with an explicit ``null`` value."""

    SET = "set"
    """The key was present with a non-null value."""


#: Backwards-readable alias for relation-focused call sites.
RelationPresence = Presence


class RelationKind(str, Enum):
    """The kind of a Tortoise relational field."""

    NONE = "none"
    FOREIGN_KEY = "fk"
    ONE_TO_ONE = "o2o"
    BACKWARD_FK = "backward_fk"
    BACKWARD_ONE_TO_ONE = "backward_o2o"
    MANY_TO_MANY = "m2m"

    @classmethod
    def from_field(cls, field: Field) -> RelationKind:
        if isinstance(field, ForeignKeyFieldInstance):
            return cls.ONE_TO_ONE if isinstance(field, OneToOneFieldInstance) else cls.FOREIGN_KEY
        if isinstance(field, BackwardOneToOneRelation):
            return cls.BACKWARD_ONE_TO_ONE
        if isinstance(field, BackwardFKRelation):
            return cls.BACKWARD_FK
        if isinstance(field, ManyToManyFieldInstance):
            return cls.MANY_TO_MANY
        return cls.NONE

    @property
    def is_relation(self) -> bool:
        return self is not RelationKind.NONE

    @property
    def is_many(self) -> bool:
        return self in (RelationKind.BACKWARD_FK, RelationKind.MANY_TO_MANY)


class DegradationPolicy(str, Enum):
    """What a registry/rollout should do when a version cannot be served."""

    FALLBACK = "fallback"
    """Serve the current default (latest stable) contract, flagged degraded."""

    LEGACY = "legacy"
    """Serve the oldest registered contract (the previous behaviour)."""

    RAISE = "raise"
    """Raise :class:`UnknownContractVersionError` / migration error."""


# Reason codes used on degraded resolutions and events.
REASON_UNKNOWN_VERSION = "unknown_version"
REASON_UNSAFE_MIGRATION = "unsafe_migration"
REASON_VALIDATION_FAILED = "validation_failed"
REASON_NO_FALLBACK = "no_fallback"

# Union branch labels that pydantic-core inserts into ``loc`` for union members
# (e.g. ``("rel", "int")`` or ``("rel", "ContractBook_v1", "name")``).  They are
# not model field paths and are stripped when building ContractFieldError.path.
_PRIMITIVE_BRANCH_LABELS = frozenset(
    {
        "int",
        "str",
        "float",
        "bool",
        "bytes",
        "bytearray",
        "date",
        "datetime",
        "time",
        "timedelta",
        "Decimal",
        "UUID",
        "dict",
        "list",
        "tuple",
        "set",
        "frozenset",
        "none_type",
        "NoneType",
        "type",
    }
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ContractError(Exception):
    """Base class for every contract-related failure.

    Every error optionally carries the canonical model name and a dotted
    :attr:`path` into the contract (e.g. ``("event", "tournament", "name")``),
    so callers can point at the exact model field that failed.
    """

    def __init__(
        self,
        message: str = "",
        *,
        model: str | type[Model] | None = None,
        path: Sequence[str | int] = (),
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.model = model
        self.path: tuple[str | int, ...] = tuple(path)
        self.cause = cause

    @property
    def model_name(self) -> str | None:
        if self.model is None:
            return None
        if isinstance(self.model, str):
            return self.model
        return getattr(self.model, "__name__", str(self.model))

    @property
    def field_path(self) -> str:
        """Dotted model-field path (list indices rendered as ``[i]``)."""
        parts: list[str] = []
        for segment in self.path:
            if isinstance(segment, int):
                if parts:
                    parts[-1] = f"{parts[-1]}[{segment}]"
                else:
                    parts.append(f"[{segment}]")
            else:
                parts.append(str(segment))
        return ".".join(parts)

    @property
    def qualified_path(self) -> str:
        if self.model_name and self.field_path:
            return f"{self.model_name}.{self.field_path}"
        return self.field_path or self.model_name or ""

    def __str__(self) -> str:
        if self.qualified_path:
            return f"{self.message} (at {self.qualified_path})"
        return self.message or self.__class__.__name__


@dataclass
class ContractFieldError:
    """A single field-level validation problem with a model field path."""

    path: tuple[str | int, ...]
    message: str
    code: str = "contract_error"
    input: Any = UNSET
    model: str | None = None
    raw_loc: tuple[Any, ...] = ()

    @property
    def field_path(self) -> str:
        return ContractError("", path=self.path).field_path

    @property
    def qualified_path(self) -> str:
        if self.model and self.field_path:
            return f"{self.model}.{self.field_path}"
        return self.field_path or (self.model or "")

    def as_dict(self, *, include_url: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "type": self.code,
            "loc": list(self.path),
            "msg": self.message,
        }
        if self.input is not UNSET:
            data["input"] = self.input
        if include_url:  # pragma: no cover - pydantic-compatible convenience
            data["url"] = ""
        return data


class ContractValidationError(ContractError):
    """Raised when a payload fails contract validation.

    The error behaves like Pydantic's ``ValidationError`` for the common
    introspection calls: :meth:`errors` returns a list of dicts with
    ``type``/``loc``/``msg`` and :meth:`first` returns the first
    :class:`ContractFieldError`.
    """

    def __init__(
        self,
        errors: Sequence[ContractFieldError],
        *,
        model: str | type[Model] | None = None,
    ) -> None:
        self.field_errors: list[ContractFieldError] = list(errors)
        first_path = self.field_errors[0].path if self.field_errors else ()
        super().__init__(
            f"{len(self.field_errors)} contract validation error(s)",
            model=model,
            path=first_path,
        )

    def errors(self, *, include_url: bool = False) -> list[dict[str, Any]]:
        return [e.as_dict(include_url=include_url) for e in self.field_errors]

    def first(self) -> ContractFieldError:
        if not self.field_errors:
            raise IndexError("ContractValidationError has no field errors")
        return self.field_errors[0]

    def __str__(self) -> str:
        lines = [super().__str__()]
        for err in self.field_errors:
            location = err.field_path or "<root>"
            lines.append(f"  - {location}: {err.message}")
        return "\n".join(lines)


class UnknownContractVersionError(ContractError):
    """A client asked for a contract version that is not registered."""

    def __init__(
        self,
        version: str,
        known_versions: Sequence[str],
        *,
        model: str | type[Model] | None = None,
    ) -> None:
        self.version = version
        self.known_versions = tuple(known_versions)
        super().__init__(
            f"Unknown contract version {version!r}; known versions: {', '.join(self.known_versions) or '<none>'}",
            model=model,
        )


class ContractMigrationError(ContractError):
    """A payload cannot be converted between two contract versions safely."""


class ContractMigrationUnsafe(ContractMigrationError):
    """A migration transform explicitly reports that conversion is unsafe."""


class RolloutError(ContractError):
    """The validate/commit/rollback lifecycle was used in an invalid state."""


class RolloutValidationError(RolloutError):
    """The staging contract failed complete validation; the default was not switched."""

    def __init__(self, report: StagingReport) -> None:
        self.report = report
        super().__init__(
            f"Contract rollout to {report.version!r} was rejected after validation "
            f"({len(report.errors)} error(s)); default path unchanged",
            model=report.model_key,
        )


class ContractDegradedError(ContractError):
    """Raised under the ``RAISE`` degradation policy instead of serving a fallback."""

    def __init__(self, resolution: ResolvedContract) -> None:
        self.resolution = resolution
        super().__init__(
            resolution.notice,
            model=resolution.model_key,
            path=(),
        )


# ---------------------------------------------------------------------------
# Shared field description
# ---------------------------------------------------------------------------


def _dedupe_keys(keys: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for key in keys:
        if key and key not in seen:
            seen.add(key)
            result.append(key)
    return tuple(result)


@dataclass
class FieldSpec:
    """The single description of one contract field.

    A :class:`FieldSpec` is built from a Tortoise :class:`~tortoise.fields.Field`
    (or reconstructed from a generated Pydantic field) and is then used to:

    * build the Pydantic field for generation,
    * drive alias/presence resolution during validation,
    * control aliases and shape during serialisation.

    ``default`` is :data:`UNSET` when the ORM field has no default; ``None`` is
    a genuine default value (and ``nullable`` fields default to ``None``).
    """

    name: str
    annotation: Any = str
    alias: str | None = None
    legacy_aliases: tuple[str, ...] = ()
    required: bool = True
    default: Any = UNSET
    nullable: bool = False
    #: Contract-level optional (e.g. PATCH/update schemas): the field may be
    #: omitted and defaults to ``None`` even when the ORM field is not nullable.
    optional: bool = False
    relation: RelationKind = RelationKind.NONE
    related_model: type[Model] | None = None
    is_list: bool = False
    description: str | None = None
    constraints: dict[str, Any] = dataclass_field(default_factory=dict)
    orm_field: Field | None = None
    computed: bool = False
    #: Recursive contract describing the related model (``None`` when recursion
    #: is cut off; the relation then accepts/serves the raw primary key).
    target_contract: ContractSpec | None = dataclass_field(default=None, repr=False)

    # -- naming / alias helpers -------------------------------------------

    @property
    def external_name(self) -> str:
        """The key used on the wire for the current contract version."""
        return self.alias or self.name

    @property
    def input_keys(self) -> tuple[str, ...]:
        """Every payload key accepted for this field, precedence order."""
        return _dedupe_keys((self.name, self.external_name, *self.legacy_aliases))

    def matches_key(self, key: str) -> bool:
        return key in self.input_keys

    # -- Pydantic construction --------------------------------------------

    def pydantic_annotation(self) -> Any:
        """The annotation handed to ``create_model`` for this field."""
        annotation: Any = self.annotation
        if self.relation.is_relation:
            annotation = self._relation_annotation(annotation)
        if self.nullable or self.optional:
            annotation = annotation | None
        return annotation

    def _relation_annotation(self, fallback: Any) -> Any:
        target_model: Any = None
        pk_type: Any = int
        if self.target_contract is not None:
            target_model = self.target_contract.pydantic_model
        if self.related_model is not None:
            try:
                pk_field = self.related_model._meta.pk_field  # type: ignore[attr-defined]
                pk_type = getattr(pk_field, "field_type", int) or int
            except Exception:  # nosec B110 - metadata may be unavailable pre-init
                pk_type = int
        member: Any
        if target_model is not None:
            member = target_model | pk_type
        else:
            member = pk_type
        if self.is_list:
            return list[member]  # type: ignore[valid-type]
        return member

    def build_field_info(self) -> FieldInfo:
        """Build the :class:`~pydantic.fields.FieldInfo` used by generation."""
        kwargs: dict[str, Any] = {}
        keys = self.input_keys
        if len(keys) > 1 or self.alias is not None or self.legacy_aliases:
            # Multiple accepted keys (canonical name + current alias + legacy
            # aliases) need AliasChoices; a plain canonical field needs none.
            kwargs["validation_alias"] = AliasChoices(*keys)
        if self.alias is not None:
            kwargs["serialization_alias"] = self.external_name
        if self.description:
            kwargs["description"] = self.description
        if self.constraints:
            kwargs.update(self.constraints)
        if self.default is not UNSET:
            if callable(self.default):
                # Tortoise callable defaults are factories (e.g. ``generate_token``).
                kwargs["default_factory"] = self.default
            else:
                kwargs["default"] = self.default
        elif self.nullable or self.optional:
            kwargs["default"] = None
        return PydanticField(**kwargs)

    def to_pydantic_field(self) -> tuple[Any, FieldInfo]:
        return self.pydantic_annotation(), self.build_field_info()

    # -- construction from ORM metadata ------------------------------------

    @classmethod
    def from_orm_field(
        cls,
        field: Field,
        *,
        annotation: Any = UNSET,
        alias: str | None = None,
        legacy_aliases: Sequence[str] = (),
        target_contract: ContractSpec | None = None,
        optional: bool = False,
    ) -> FieldSpec:
        """Build a description from a Tortoise field and resolved annotation."""
        kind = RelationKind.from_field(field)
        constraints = dict(getattr(field, "constraints", {}) or {})
        constraints.pop("readOnly", None)
        description = None
        if getattr(field, "docstring", None) or getattr(field, "description", None):
            description = getattr(field, "docstring", None) or getattr(field, "description", None)
        raw_default = getattr(field, "default", UNSET)
        mapped_default = raw_default if raw_default is not None else UNSET
        nullable = bool(getattr(field, "null", False))
        name = field.model_field_name
        if annotation is UNSET or annotation is None:
            annotation = _resolve_field_annotation(field, name)
        return cls(
            name=name,
            annotation=annotation,
            alias=alias,
            legacy_aliases=tuple(legacy_aliases),
            required=not nullable and not optional and mapped_default is UNSET,
            default=mapped_default,
            nullable=nullable,
            optional=optional,
            relation=kind,
            related_model=_related_model_of(field),
            is_list=kind.is_many,
            description=description,
            constraints=constraints,
            orm_field=field,
            target_contract=target_contract,
        )

    @classmethod
    def from_pydantic_field(
        cls,
        name: str,
        field_info: FieldInfo,
        *,
        annotation: Any = Any,
        orm_field: Field | None = None,
        alias: str | None = None,
        legacy_aliases: Sequence[str] = (),
    ) -> FieldSpec:
        """Reconstruct a shared description from a generated Pydantic field.

        This is the bridge used when an existing ``pydantic_model_creator`` model
        is the generation source: its resolved ``FieldInfo`` becomes the
        contract description, so validation/serialisation cannot drift.
        """
        kind = RelationKind.from_field(orm_field) if orm_field is not None else RelationKind.NONE
        default: Any = UNSET
        if field_info.is_required():
            default = UNSET
        elif field_info.default_factory is not None:
            default = field_info.default_factory
        else:
            default = field_info.default
        return cls(
            name=name,
            annotation=annotation,
            alias=alias or (field_info.serialization_alias or None),
            legacy_aliases=tuple(legacy_aliases),
            required=field_info.is_required(),
            default=default,
            nullable=False,
            relation=kind,
            related_model=_related_model_of(orm_field) if orm_field is not None else None,
            is_list=kind.is_many,
            description=field_info.description,
            constraints={},
            orm_field=orm_field,
        )


# Common aliases for call sites that prefer the "description" vocabulary.
FieldDescriptor = FieldSpec
FieldDescription = FieldSpec
ContractField = FieldSpec


def _is_field_annotation(type_obj: Any) -> bool:
    origin = get_origin(type_obj)
    if origin is None:
        return False
    return isinstance(origin, type) and issubclass(origin, Field)  # type: ignore[arg-type]


def _related_model_of(field: Field) -> type[Model] | None:
    """Return the related model class when known.

    Forward FK/O2O fields store the ``to=`` argument in ``model_name`` and only
    populate ``related_model`` during ``Apps._init_relations()``.  Accepting a
    model class directly (and contracts built before Tortoise init) therefore
    needs the ``model_name`` fallback.
    """
    related = getattr(field, "related_model", None)
    if isinstance(related, type):
        return cast("type[Model]", related)
    model_name = getattr(field, "model_name", None)
    if isinstance(model_name, type):
        return cast("type[Model]", model_name)
    return None


def _pk_type_name(related_model: type[Model] | None) -> str | None:
    """Return the Python type name of a related model's primary key, if known."""
    if related_model is None:
        return None
    try:
        pk_field = related_model._meta.pk_field  # type: ignore[attr-defined]
        pk_type = getattr(pk_field, "field_type", None)
    except Exception:  # nosec B110 - metadata may be unavailable pre-init
        return None
    return pk_type.__name__ if isinstance(pk_type, type) else None


def _resolve_field_annotation(field: Field, field_name: str) -> Any:
    """Resolve the Python annotation for an ORM field, mirroring the creator."""
    if isinstance(field, (IntEnumFieldInstance, CharEnumFieldInstance)):
        return field.enum_type
    if field.field_type is JSONField:
        return Any
    annotation = None
    try:
        annotations = (
            get_annotations(field.model) if getattr(field, "model", None) is not None else {}
        )
        annotation = annotations.get(field_name)
    except Exception:  # nosec B110 - annotation resolution is best effort
        annotation = None
    if annotation is not None:
        if _is_field_annotation(annotation):
            args = get_args(annotation)
            if args:
                return args[0]
        return annotation
    return getattr(field, "related_model", field.field_type)


# ---------------------------------------------------------------------------
# Versioned contract
# ---------------------------------------------------------------------------


@dataclass
class ContractResult:
    """Outcome of :meth:`ContractSpec.validate`."""

    ok: bool
    data: BaseModel | None
    errors: list[ContractFieldError]
    presence: dict[str, Presence]
    spec: ContractSpec

    def raise_for_errors(self) -> BaseModel:
        if not self.ok:
            raise ContractValidationError(self.errors, model=self.spec.contract_name)
        assert self.data is not None
        return self.data


@dataclass
class ContractVersionSpec:
    """Declarative description of one contract version for a model."""

    version: str
    field_aliases: Mapping[str, str] | None = None
    legacy_aliases: Mapping[str, Sequence[str]] | None = None
    alias_generator: Callable[[str], str] | None = None
    supersedes: str | None = None
    name: str | None = None
    description: str | None = None
    include: Sequence[str] = ()
    exclude: Sequence[str] = ()
    optional: Sequence[str] = ()


@dataclass
class ContractSpec:
    """A versioned, shared field description for one Tortoise model.

    Instances are normally created with :meth:`build`.  The same instance backs
    model generation (:meth:`create_pydantic_model`), validation
    (:meth:`validate`) and serialisation (:meth:`dump`).
    """

    model_cls: type[Model]
    version: str = "1"
    name: str | None = None
    fields: dict[str, FieldSpec] = dataclass_field(default_factory=dict)
    supersedes: str | None = None
    description: str | None = None
    extra: str = "forbid"
    config: ConfigDict | None = None
    max_depth: int = 3
    _pydantic_model: type[BaseModel] | None = dataclass_field(
        default=None, init=False, repr=False, compare=False
    )

    # -- identity ----------------------------------------------------------

    @property
    def model_key(self) -> str:
        return f"{self.model_cls.__module__}.{self.model_cls.__qualname__}"

    @property
    def contract_name(self) -> str:
        return self.name or f"{self.model_cls.__name__}Contract_v{self.version}"

    def __repr__(self) -> str:
        return f"<ContractSpec {self.contract_name} model={self.model_cls.__name__} version={self.version}>"

    # -- alias / presence index -------------------------------------------

    def alias_index(self) -> dict[str, str]:
        """Map every accepted external/canonical key to its canonical field name."""
        index: dict[str, str] = {}
        for field_spec in self.fields.values():
            for key in field_spec.input_keys:
                index.setdefault(key, field_spec.name)
        return index

    def field_for_key(self, key: str) -> FieldSpec | None:
        canonical = self.alias_index().get(key)
        return self.fields.get(canonical) if canonical is not None else None

    def presence_report(self, payload: Any) -> dict[str, Presence]:
        """Classify each field as missing / explicit-null / set in ``payload``."""
        report: dict[str, Presence] = {}
        if not isinstance(payload, Mapping):
            for name in self.fields:
                report[name] = Presence.SET
            return report
        keys = set(payload.keys())
        for name, field_spec in self.fields.items():
            used_key = next((key for key in field_spec.input_keys if key in keys), None)
            if used_key is None:
                report[name] = Presence.MISSING
            elif payload[used_key] is None:
                report[name] = Presence.NULL
            else:
                report[name] = Presence.SET
        return report

    def relation_presence(self, payload: Mapping[str, Any], field_name: str) -> Presence:
        field_spec = self.fields[field_name]
        used_key = next((key for key in field_spec.input_keys if key in payload), None)
        if used_key is None:
            return Presence.MISSING
        return Presence.NULL if payload[used_key] is None else Presence.SET

    def relation_states(self, payload: Mapping[str, Any]) -> dict[str, Presence]:
        return {
            name: self.relation_presence(payload, name)
            for name, spec in self.fields.items()
            if spec.relation.is_relation
        }

    # -- construction from a Tortoise model -------------------------------

    @classmethod
    def build(
        cls,
        model_cls: type[Model],
        *,
        version: str = "1",
        name: str | None = None,
        supersedes: str | None = None,
        description: str | None = None,
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
        optional: Sequence[str] = (),
        field_aliases: Mapping[str, str] | None = None,
        legacy_aliases: Mapping[str, Sequence[str]] | None = None,
        alias_generator: Callable[[str], str] | None = None,
        max_depth: int = 3,
        backward_relations: bool = True,
        extra: str = "forbid",
        config: ConfigDict | None = None,
        _depth: int = 0,
        _stack: tuple[str, ...] = (),
    ) -> ContractSpec:
        """Analyse ``model_cls`` and build the shared field description.

        The analysis follows the same field grouping and raw-relation-field
        exclusion rules as :class:`PydanticModelCreator`.  Relation targets are
        described recursively up to ``max_depth``; cycles and over-deep graphs
        fall back to primary-key references instead of recursing forever.
        """
        include_tuple = tuple(include)
        exclude_set = set(exclude) | {"Meta"}
        optional_set = set(optional)
        aliases = dict(field_aliases or {})
        legacy = {k: tuple(v) for k, v in (legacy_aliases or {}).items()}

        model_description = ModelDescription.from_model(model_cls)
        annotations = get_annotations(model_cls)

        def resolve_alias(fname: str) -> str | None:
            if fname in aliases:
                return aliases[fname]
            if alias_generator is not None:
                return alias_generator(fname)
            return None

        spec = cls(
            model_cls=model_cls,
            version=str(version),
            name=name,
            supersedes=supersedes,
            description=description or _clean_doc(model_cls),
            extra=extra,
            config=config,
            max_depth=max_depth,
        )

        pk_name = model_description.pk_field.model_field_name
        ordered: list[Field] = [model_description.pk_field]
        ordered.extend(model_description.data_fields)
        ordered.extend(model_description.fk_fields)
        ordered.extend(model_description.o2o_fields)
        ordered.extend(model_description.m2m_fields)
        if backward_relations:
            ordered.extend(model_description.backward_fk_fields)
            ordered.extend(model_description.backward_o2o_fields)
        else:
            # Mirror the creator: only explicitly annotated backward relations.
            for group in (
                model_description.backward_fk_fields,
                model_description.backward_o2o_fields,
            ):
                ordered.extend(f for f in group if f.model_field_name in annotations)

        # Names of the generated ``<relation>_id`` backing columns.
        raw_backing: set[str] = set()
        for rel_group in (
            model_description.fk_fields,
            model_description.o2o_fields,
        ):
            for rel_field in rel_group:
                raw_name = (
                    getattr(rel_field, "source_field", None) or f"{rel_field.model_field_name}_id"
                )
                if raw_name != pk_name:
                    raw_backing.add(raw_name)

        seen: set[str] = set()
        for field in ordered:
            fname = field.model_field_name
            if fname in seen:
                continue
            seen.add(fname)
            if include_tuple and fname not in include_tuple and fname != pk_name:
                continue
            if fname in exclude_set:
                continue
            # Exclude raw FK id columns in favour of the relation field.
            if fname in raw_backing and fname != pk_name:
                continue

            kind = RelationKind.from_field(field)
            target_contract: ContractSpec | None = None
            if kind.is_relation:
                related = _related_model_of(field)
                if (
                    related is not None
                    and _depth + 1 < max_depth
                    and f"{related.__module__}.{related.__qualname__}" not in _stack
                ):
                    target_contract = cls.build(
                        related,
                        version=str(version),
                        max_depth=max_depth,
                        backward_relations=backward_relations,
                        extra=extra,
                        _depth=_depth + 1,
                        _stack=_stack + (f"{model_cls.__module__}.{model_cls.__qualname__}",),
                    )
                elif related is not None and _depth + 1 >= max_depth:
                    target_contract = None
                # A many-relation whose nested contract cannot be described
                # (cycle/depth/unresolved target) is omitted entirely: keeping
                # it as an id-collection would demand a prefetch the shared
                # fetch planner cannot express.  Single relations degrade to a
                # plain primary-key reference below.
                if target_contract is None and kind.is_many:
                    continue

            annotation = annotations.get(fname, UNSET)
            field_spec = FieldSpec.from_orm_field(
                field,
                annotation=annotation if annotation is not None else UNSET,
                alias=resolve_alias(fname),
                legacy_aliases=legacy.get(fname, ()),
                target_contract=target_contract,
                optional=fname in optional_set,
            )
            spec.fields[fname] = field_spec

        return spec

    # -- generation ---------------------------------------------------------

    def create_pydantic_model(self, *, name: str | None = None) -> type[BaseModel]:
        """Generate (and cache) the Pydantic model driven by :attr:`fields`."""
        if self._pydantic_model is not None and name is None:
            return self._pydantic_model

        common_fields: dict[str, Any] = {}
        for field_name, field_spec in self.fields.items():
            annotation, field_info = field_spec.to_pydantic_field()
            common_fields[field_name] = (annotation, field_info)

        pconfig = ConfigDict(from_attributes=True, extra=self.extra)
        if self.config:
            pconfig.update(self.config)
        pconfig.setdefault("title", self.contract_name)
        if self.description:
            pconfig["title"] = pconfig.get("title", self.contract_name)

        base_model = type(
            "ContractPydanticBase",
            (PydanticModel,),
            {"model_config": pconfig},
        )
        model_name = name or self.contract_name
        model = create_model(
            model_name,
            __base__=base_model,
            __module__=__name__,
            **common_fields,
        )
        if self.description:
            model.__doc__ = self.description
        model.model_config["orig_model"] = self.model_cls  # type: ignore[attr-defined]
        model.model_config["contract_spec"] = self  # type: ignore[attr-defined]
        if name is None:
            self._pydantic_model = model
        return model

    @property
    def pydantic_model(self) -> type[BaseModel]:
        if self._pydantic_model is None:
            self.create_pydantic_model()
        assert self._pydantic_model is not None
        return self._pydantic_model

    # -- validation ---------------------------------------------------------

    def validate(self, payload: Any, *, context: Any = None) -> ContractResult:
        """Validate ``payload`` against this contract without raising.

        Returns a :class:`ContractResult` with path-aware field errors and a
        presence report that distinguishes missing keys from explicit nulls.
        """
        model = self.pydantic_model
        presence = self.presence_report(payload)
        try:
            instance = model.model_validate(payload, context=context)
        except ValidationError as exc:
            errors = [self._convert_error(err) for err in exc.errors(include_url=False)]
            return ContractResult(ok=False, data=None, errors=errors, presence=presence, spec=self)
        return ContractResult(ok=True, data=instance, errors=[], presence=presence, spec=self)

    def validate_or_raise(self, payload: Any, *, context: Any = None) -> BaseModel:
        """Validate and raise :class:`ContractValidationError` on failure."""
        result = self.validate(payload, context=context)
        return result.raise_for_errors()

    def _convert_error(self, err: dict[str, Any]) -> ContractFieldError:
        raw_loc = tuple(err.get("loc", ()))
        path = self._clean_loc(raw_loc)
        return ContractFieldError(
            path=path,
            message=err.get("msg", "Validation failed"),
            code=str(err.get("type", "contract_error")),
            input=err.get("input", UNSET),
            model=self.contract_name,
            raw_loc=raw_loc,
        )

    def _branch_labels(self, spec: ContractSpec) -> set[str]:
        labels: set[str] = set(_PRIMITIVE_BRANCH_LABELS)
        for field_spec in spec.fields.values():
            target = field_spec.target_contract
            if target is not None:
                labels.add(target.contract_name)
                labels.add(target.pydantic_model.__name__)
                pk_name = _pk_type_name(field_spec.related_model)
                if pk_name is not None:
                    labels.add(pk_name)
        return labels

    def _clean_loc(self, loc: Sequence[Any]) -> tuple[str | int, ...]:
        cleaned: list[str | int] = []
        current_spec: ContractSpec | None = self
        for segment in loc:
            if isinstance(segment, int):
                cleaned.append(segment)
                continue
            segment_str = str(segment)
            # Pydantic attributes errors inside wrap validators with a
            # ``function-wrap[<validator>]`` loc segment; it is not a field path.
            if segment_str.startswith(("function-wrap", "function-")):
                continue
            if current_spec is not None and segment_str in self._branch_labels(current_spec):
                continue
            field_spec = current_spec.fields.get(segment_str) if current_spec is not None else None
            if field_spec is not None:
                cleaned.append(segment_str)
                current_spec = field_spec.target_contract
                continue
            # Unknown string segment: keep it (could be a nested model field that
            # the spec tree does not describe because recursion was cut).
            cleaned.append(segment_str)
        return tuple(cleaned)

    # -- serialisation ------------------------------------------------------

    def _coerce(self, obj: Any) -> BaseModel:
        """Validate ``obj`` into the shared generated model.

        Failures are converted to :class:`ContractValidationError` so that
        serialisation-time problems carry the same model field paths as
        request validation.
        """
        model = self.pydantic_model
        if isinstance(obj, BaseModel) and isinstance(obj, model):
            return obj
        result = self.validate(obj)
        if not result.ok:
            raise ContractValidationError(result.errors, model=self.contract_name)
        assert result.data is not None
        return result.data

    def dump(
        self,
        obj: Any,
        *,
        by_alias: bool = True,
        mode: str = "python",
        exclude_unset: bool = False,
        include: Any = None,
        exclude: Any = None,
    ) -> Any:
        """Serialise a Pydantic model, dict or ORM object to contract data."""
        instance = self._coerce(obj)
        return instance.model_dump(
            mode=mode,
            by_alias=by_alias,
            exclude_unset=exclude_unset,
            include=include,
            exclude=exclude,
        )

    def dump_json(
        self,
        obj: Any,
        *,
        by_alias: bool = True,
        exclude_unset: bool = False,
    ) -> str:
        """Serialise to a JSON string using the contract's current aliases."""
        instance = self._coerce(obj)
        return instance.model_dump_json(by_alias=by_alias, exclude_unset=exclude_unset)


# Backwards/alternative vocabulary aliases.
Contract = ContractSpec
ContractDefinition = ContractSpec
ContractSchema = ContractSpec
VersionedContract = ContractSpec
FieldContract = ContractSpec


def _clean_doc(model_cls: type[Model]) -> str | None:
    doc = (model_cls.__doc__ or "").strip()
    return doc or None


# ---------------------------------------------------------------------------
# Registry and version resolution with explicit degradation
# ---------------------------------------------------------------------------


@dataclass
class DegradationEvent:
    model_key: str
    requested_version: str | None
    served_version: str | None
    reason: str
    policy: str
    timestamp: float = dataclass_field(default_factory=time.time)
    detail: dict[str, Any] = dataclass_field(default_factory=dict)


@dataclass
class ResolvedContract:
    """The result of resolving a client-requested version."""

    spec: ContractSpec
    model_key: str
    requested_version: str | None
    served_version: str
    degraded: bool = False
    reason: str | None = None
    policy: DegradationPolicy = DegradationPolicy.FALLBACK
    event: DegradationEvent | None = None

    @property
    def notice(self) -> str:
        if not self.degraded:
            return f"Serving contract version {self.served_version!r}"
        return (
            f"Degraded contract resolution for {self.model_key}: requested version "
            f"{self.requested_version!r} is unavailable ({self.reason}); serving "
            f"{self.served_version!r} under {self.policy.value} policy"
        )


class ContractRegistry:
    """Keeps all registered contract versions for a model alive.

    The registry is the coexistence point for the migration window: old clients
    pin an old version, new clients use the current default, and an unknown
    version never produces a silent shape mismatch -- it resolves to an explicit
    degraded :class:`ResolvedContract` (or raises under ``RAISE``).
    """

    def __init__(self) -> None:
        self._contracts: dict[str, dict[str, ContractSpec]] = {}
        self._default_version: dict[str, str] = {}
        self.degradations: list[DegradationEvent] = []

    @staticmethod
    def key_for(model: str | type[Model]) -> str:
        if isinstance(model, str):
            return model
        return f"{model.__module__}.{model.__qualname__}"

    def register(self, spec: ContractSpec, *, set_default: bool | None = None) -> ContractSpec:
        key = spec.model_key
        versions = self._contracts.setdefault(key, {})
        versions[spec.version] = spec
        if set_default is True or (set_default is None and key not in self._default_version):
            self._default_version[key] = spec.version
        return spec

    def unregister(self, model: str | type[Model], version: str) -> None:
        key = self.key_for(model)
        versions = self._contracts.get(key)
        if versions and version in versions:
            del versions[version]
            if self._default_version.get(key) == version:
                self._default_version.pop(key, None)

    def get(self, model: str | type[Model], version: str | None = None) -> ContractSpec | None:
        key = self.key_for(model)
        versions = self._contracts.get(key)
        if not versions:
            return None
        if version is None:
            version = self._default_version.get(key) or next(reversed(versions))
        return versions.get(version)

    def versions(self, model: str | type[Model]) -> list[str]:
        key = self.key_for(model)
        return list(self._contracts.get(key, {}).keys())

    def specs(self, model: str | type[Model]) -> dict[str, ContractSpec]:
        return dict(self._contracts.get(self.key_for(model), {}))

    def set_default(self, model: str | type[Model], version: str) -> None:
        key = self.key_for(model)
        if version not in self._contracts.get(key, {}):
            raise UnknownContractVersionError(version, self.versions(model), model=key)
        self._default_version[key] = version

    def default_version(self, model: str | type[Model]) -> str | None:
        return self._default_version.get(self.key_for(model))

    def resolve(
        self,
        model: str | type[Model],
        version: str | None = None,
        *,
        policy: DegradationPolicy | str = DegradationPolicy.FALLBACK,
    ) -> ResolvedContract:
        """Resolve ``version`` (or the default) to a contract.

        Unknown versions trigger explicit degradation according to ``policy``.
        """
        policy = DegradationPolicy(policy)
        key = self.key_for(model)
        versions = self._contracts.get(key, {})

        if version is not None and version in versions:
            return ResolvedContract(
                spec=versions[version],
                model_key=key,
                requested_version=version,
                served_version=version,
                policy=policy,
            )

        if version is None:
            spec = self.get(model)
            if spec is None:
                raise ContractError(f"No contract registered for {key}", model=key)
            return ResolvedContract(
                spec=spec,
                model_key=key,
                requested_version=None,
                served_version=spec.version,
                policy=policy,
            )

        # Unknown explicit version -> explicit degradation.
        known = list(versions.keys())
        if policy is DegradationPolicy.RAISE:
            raise UnknownContractVersionError(version, known, model=key)

        if policy is DegradationPolicy.LEGACY and known:
            fallback_version = known[0]  # oldest registered insertion order
        else:
            fallback_version = self._default_version.get(key) or (known[-1] if known else None)
        if fallback_version is None or fallback_version not in versions:
            event = DegradationEvent(
                model_key=key,
                requested_version=version,
                served_version=None,
                reason=REASON_NO_FALLBACK,
                policy=policy.value,
            )
            self.degradations.append(event)
            raise ContractError(
                f"Unknown contract version {version!r} for {key} and no fallback is registered",
                model=key,
            )

        fallback = versions[fallback_version]
        event = DegradationEvent(
            model_key=key,
            requested_version=version,
            served_version=fallback_version,
            reason=REASON_UNKNOWN_VERSION,
            policy=policy.value,
            detail={"known_versions": known},
        )
        self.degradations.append(event)
        return ResolvedContract(
            spec=fallback,
            model_key=key,
            requested_version=version,
            served_version=fallback_version,
            degraded=True,
            reason=REASON_UNKNOWN_VERSION,
            policy=policy,
            event=event,
        )


# ---------------------------------------------------------------------------
# Version-to-version migration
# ---------------------------------------------------------------------------


@dataclass
class ContractMigration:
    """A registered payload transform between two contract versions."""

    model_key: str
    from_version: str
    to_version: str
    upgrade: Callable[[dict[str, Any]], dict[str, Any]]
    downgrade: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    description: str = ""
    safe_check: Callable[[dict[str, Any]], bool] | None = None

    @property
    def edge(self) -> tuple[str, str]:
        return (self.from_version, self.to_version)


@dataclass
class MigrationOutcome:
    ok: bool
    payload: dict[str, Any]
    steps: list[str]
    degraded: bool = False
    reason: str | None = None
    error: ContractMigrationError | None = None


@dataclass
class MigrationBatchReport:
    total: int
    succeeded: int
    degraded: int
    failed: int
    outcomes: list[MigrationOutcome]

    @property
    def all_ok(self) -> bool:
        return self.failed == 0


class ContractMigrator:
    """Graph of version-to-version payload migrations with safe conversion.

    Edges are directed upgrades; a :meth:`path` is found with BFS so chains of
    versions (v1 -> v2 -> v3) work.  Transforms that raise
    :class:`ContractMigrationUnsafe` (or whose ``safe_check`` fails) are treated
    as "cannot convert safely": strict calls raise, ``migrate_safe`` returns a
    degraded :class:`MigrationOutcome` carrying the original payload.
    """

    def __init__(self) -> None:
        self._edges: dict[tuple[str, str], dict[str, ContractMigration]] = {}
        self._alias_migrations: list[ContractMigration] = []

    def register(self, migration: ContractMigration) -> ContractMigration:
        self._edges.setdefault((migration.model_key, migration.from_version), {})[
            migration.to_version
        ] = migration
        return migration

    def register_alias_renames(
        self,
        old_spec: ContractSpec,
        new_spec: ContractSpec,
        *,
        description: str | None = None,
    ) -> ContractMigration:
        """Register an automatic key-rename migration between two specs.

        Payload keys accepted by the old contract are normalised to canonical
        field names and then emitted using the new contract's current aliases.
        Keys the new contract no longer knows are preserved untouched.
        """
        old_index = old_spec.alias_index()
        new_fields = new_spec.fields

        def upgrade(payload: dict[str, Any]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in payload.items():
                canonical = old_index.get(key)
                if canonical is None:
                    result[key] = value
                    continue
                new_field = new_fields.get(canonical)
                if new_field is None:
                    result[key] = value
                else:
                    result[new_field.external_name] = value
            return result

        def downgrade(payload: dict[str, Any]) -> dict[str, Any]:
            reverse: dict[str, str] = {}
            for field_spec in new_spec.fields.values():
                for key in field_spec.input_keys:
                    reverse.setdefault(key, field_spec.name)
            result: dict[str, Any] = {}
            for key, value in payload.items():
                canonical = reverse.get(key, key)
                old_field = old_spec.fields.get(canonical)
                if old_field is None:
                    result[key] = value
                else:
                    result[old_field.external_name] = value
            return result

        migration = ContractMigration(
            model_key=new_spec.model_key,
            from_version=old_spec.version,
            to_version=new_spec.version,
            upgrade=upgrade,
            downgrade=downgrade,
            description=description or f"alias rename {old_spec.version} -> {new_spec.version}",
        )
        self.register(migration)
        self._alias_migrations.append(migration)
        return migration

    def path(
        self,
        model: str | type[Model],
        source: str,
        target: str,
    ) -> list[ContractMigration] | None:
        """Return the ordered migration edges from ``source`` to ``target``."""
        key = ContractRegistry.key_for(model)
        if source == target:
            return []
        queue: deque[tuple[str, list[ContractMigration]]] = deque([(source, [])])
        visited = {source}
        while queue:
            current, steps = queue.popleft()
            for nxt, migration in self._edges.get((key, current), {}).items():
                if nxt in visited:
                    continue
                new_steps = [*steps, migration]
                if nxt == target:
                    return new_steps
                visited.add(nxt)
                queue.append((nxt, new_steps))
        return None

    def has_path(self, model: str | type[Model], source: str, target: str) -> bool:
        return self.path(model, source, target) is not None

    def _apply_steps(
        self,
        payload: Mapping[str, Any],
        steps: Sequence[ContractMigration],
    ) -> dict[str, Any]:
        current = dict(payload)
        for step in steps:
            if step.safe_check is not None and not step.safe_check(current):
                raise ContractMigrationUnsafe(
                    f"Migration {step.from_version}->{step.to_version} refused by safe_check",
                    model=step.model_key,
                    path=(),
                )
            try:
                current = step.upgrade(current)
            except ContractMigrationUnsafe:
                raise
            except Exception as exc:
                raise ContractMigrationUnsafe(
                    f"Migration {step.from_version}->{step.to_version} failed: {exc}",
                    model=step.model_key,
                    cause=exc,
                ) from exc
            if current is UNSET or not isinstance(current, dict):
                raise ContractMigrationUnsafe(
                    f"Migration {step.from_version}->{step.to_version} produced a non-object payload",
                    model=step.model_key,
                )
        return current

    def migrate(
        self,
        payload: Mapping[str, Any],
        model: str | type[Model],
        source: str,
        target: str,
    ) -> dict[str, Any]:
        """Migrate ``payload``; raise :class:`ContractMigrationError` if impossible."""
        steps = self.path(model, source, target)
        if steps is None:
            key = ContractRegistry.key_for(model)
            raise ContractMigrationError(
                f"No migration path for {key}: {source!r} -> {target!r}",
                model=key,
            )
        return self._apply_steps(payload, steps)

    def migrate_safe(
        self,
        payload: Mapping[str, Any],
        model: str | type[Model],
        source: str,
        target: str,
    ) -> MigrationOutcome:
        """Migrate with explicit degradation instead of raising on unsafe data."""
        step_labels: list[str] = []
        steps = self.path(model, source, target)
        if steps is None:
            return MigrationOutcome(
                ok=False,
                payload=dict(payload),
                steps=(),
                degraded=True,
                reason=REASON_UNSAFE_MIGRATION,
                error=ContractMigrationError(
                    f"No migration path {source!r} -> {target!r}",
                    model=ContractRegistry.key_for(model),
                ),
            )
        try:
            migrated = self._apply_steps(payload, steps)
        except ContractMigrationError as exc:
            return MigrationOutcome(
                ok=False,
                payload=dict(payload),
                steps=step_labels,
                degraded=True,
                reason=REASON_UNSAFE_MIGRATION,
                error=exc,
            )
        step_labels = [f"{s.from_version}->{s.to_version}" for s in steps]
        return MigrationOutcome(ok=True, payload=migrated, steps=step_labels)

    def migrate_many(
        self,
        items: Iterable[Mapping[str, Any]],
        model: str | type[Model],
        source: str,
        target: str,
    ) -> MigrationBatchReport:
        outcomes = [self.migrate_safe(item, model, source, target) for item in items]
        return MigrationBatchReport(
            total=len(outcomes),
            succeeded=sum(1 for o in outcomes if o.ok and not o.degraded),
            degraded=sum(1 for o in outcomes if o.degraded and o.ok is False),
            failed=sum(1 for o in outcomes if not o.ok and not o.degraded),
            outcomes=outcomes,
        )


# ---------------------------------------------------------------------------
# Rollout / default-path lifecycle
# ---------------------------------------------------------------------------


@dataclass
class StagingReport:
    model_key: str
    version: str
    ok: bool
    errors: list[ContractFieldError | str] = dataclass_field(default_factory=list)
    samples_checked: int = 0
    migration_steps: list[str] = dataclass_field(default_factory=list)
    checks_run: list[str] = dataclass_field(default_factory=list)

    def error_messages(self) -> list[str]:
        return [
            e if isinstance(e, str) else f"{e.qualified_path}: {e.message}" for e in self.errors
        ]


@dataclass
class StagingState:
    model_key: str
    version: str
    report: StagingReport | None = None
    validated: bool = False


@dataclass
class RolloutEvent:
    seq: int
    timestamp: float
    model_key: str
    action: str
    version: str | None
    previous: str | None
    ok: bool
    detail: dict[str, Any] = dataclass_field(default_factory=dict)


CheckCallable = Callable[..., Any]


class RolloutManager:
    """Runtime gate for switching the default contract path.

    The lifecycle is deliberately validate-first::

        stage(model, version)          # prepare candidate + static checks
        validate_staging(...)          # samples + migration + user checks
        commit(model, version)         # atomic switch of the in-process default

    :meth:`promote` runs the whole sequence and never switches the default when
    validation fails.  :meth:`rollback` restores the previous default in the
    same process -- no restart, no external state.  All versions stay
    registered in the :class:`ContractRegistry`, so pinned old clients keep
    working throughout and after rollback.
    """

    def __init__(
        self,
        registry: ContractRegistry | None = None,
        migrator: ContractMigrator | None = None,
    ) -> None:
        self.registry = registry or ContractRegistry()
        self.migrator = migrator or ContractMigrator()
        self._lock = threading.RLock()
        self._default: dict[str, str] = {}
        self._previous: dict[str, str | None] = {}
        self._staging: dict[str, StagingState] = {}
        self.history: list[RolloutEvent] = []
        self._seq = 0

    # -- event log ----------------------------------------------------------

    def _record(
        self,
        model_key: str,
        action: str,
        version: str | None,
        previous: str | None,
        ok: bool,
        detail: dict[str, Any] | None = None,
    ) -> RolloutEvent:
        self._seq += 1
        event = RolloutEvent(
            seq=self._seq,
            timestamp=time.time(),
            model_key=model_key,
            action=action,
            version=version,
            previous=previous,
            ok=ok,
            detail=detail or {},
        )
        self.history.append(event)
        return event

    # -- baseline / current state ------------------------------------------

    def set_initial(self, model: str | type[Model], version: str) -> ContractSpec:
        """Establish the baseline (legacy) default without a promotion check."""
        key = self.registry.key_for(model)
        spec = self.registry.get(key, version)
        if spec is None:
            raise UnknownContractVersionError(version, self.registry.versions(key), model=key)
        with self._lock:
            self._default[key] = version
            self._previous.setdefault(key, None)
            self.registry.set_default(key, version)
            self._record(key, "set_initial", version, None, True)
        return spec

    def current_version(self, model: str | type[Model]) -> str | None:
        return self._default.get(self.registry.key_for(model))

    def previous_version(self, model: str | type[Model]) -> str | None:
        return self._previous.get(self.registry.key_for(model))

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                key: {
                    "default": self._default.get(key),
                    "previous": self._previous.get(key),
                    "versions": self.registry.versions(key),
                    "staging": (
                        {
                            "version": state.version,
                            "validated": state.validated,
                            "ok": state.report.ok if state.report else None,
                        }
                        if (state := self._staging.get(key)) is not None
                        else None
                    ),
                }
                for key in set(self._default) | set(self._staging)
            }

    # -- staging / validation / commit -------------------------------------

    def stage(self, model: str | type[Model], version: str) -> StagingReport:
        """Prepare ``version`` as the candidate and run static checks."""
        key = self.registry.key_for(model)
        spec = self.registry.get(key, version)
        errors: list[ContractFieldError | str] = []
        checks_run: list[str] = []
        if spec is None:
            errors.append(f"version {version!r} is not registered for {key}")
            report = StagingReport(key, version, False, errors, checks_run=checks_run)
            with self._lock:
                self._staging[key] = StagingState(key, version, report=report, validated=False)
                self._record(
                    key,
                    "stage",
                    version,
                    self._default.get(key),
                    False,
                    {"errors": report.error_messages()},
                )
            return report

        checks_run.append("build_pydantic_model")
        try:
            spec.create_pydantic_model()
        except Exception as exc:
            errors.append(f"cannot build pydantic model: {exc}")

        current = self._default.get(key)
        migration_steps: list[str] = []
        if current is not None and current != version:
            checks_run.append("migration_path")
            path = self.migrator.path(key, current, version)
            if path is None:
                errors.append(
                    f"no registered migration path from default {current!r} to candidate {version!r}"
                )
            else:
                migration_steps = [f"{s.from_version}->{s.to_version}" for s in path]

        report = StagingReport(
            model_key=key,
            version=version,
            ok=not errors,
            errors=errors,
            migration_steps=migration_steps,
            checks_run=checks_run,
        )
        with self._lock:
            self._staging[key] = StagingState(key, version, report=report, validated=False)
            self._record(
                key, "stage", version, current, report.ok, {"errors": report.error_messages()}
            )
        return report

    def validate_staging(
        self,
        model: str | type[Model],
        *,
        samples: Sequence[Mapping[str, Any]] = (),
        checks: Sequence[CheckCallable] = (),
        version: str | None = None,
    ) -> StagingReport:
        """Run full validation of the staged candidate.

        All samples must validate against the candidate contract (and, when a
        migration path exists, after migration from the current default).
        Every extra ``check`` callable must return truthy/``None`` or add a
        failure.  The staging is marked validated only when everything passes.
        """
        key = self.registry.key_for(model)
        if version is None:
            staging_state = self._staging.get(key)
            version = staging_state.version if staging_state is not None else None
        if version is None:
            raise RolloutError("no staged version; call stage() first", model=key)
        staging = self._staging.get(key)
        report = (
            staging.report
            if staging is not None and staging.version == version
            else self.stage(model, version)
        )
        assert report is not None

        spec = self.registry.get(key, version)
        assert spec is not None
        current = self._default.get(key)

        for index, sample in enumerate(samples):
            report.samples_checked += 1
            result = spec.validate(sample)
            if not result.ok:
                for err in result.errors:
                    report.errors.append(
                        ContractFieldError(
                            path=(f"sample[{index}]", *err.path),
                            message=err.message,
                            code=err.code,
                            input=err.input,
                            model=key,
                        )
                    )
            if current is not None and current != version:
                outcome = self.migrator.migrate_safe(sample, key, current, version)
                if outcome.degraded or not outcome.ok:
                    report.errors.append(
                        f"sample[{index}] migration {current}->{version} unsafe: {outcome.reason}"
                    )
                else:
                    migrated_result = spec.validate(outcome.payload)
                    if not migrated_result.ok:
                        for err in migrated_result.errors:
                            report.errors.append(
                                ContractFieldError(
                                    path=(f"migrated_sample[{index}]", *err.path),
                                    message=err.message,
                                    code=err.code,
                                    input=err.input,
                                    model=key,
                                )
                            )

        for check in checks:
            name = getattr(check, "__name__", repr(check))
            report.checks_run.append(name)
            try:
                outcome = check(self, report)
            except Exception as exc:
                report.errors.append(f"check {name!r} raised: {exc}")
                continue
            if outcome is False:
                report.errors.append(f"check {name!r} returned False")

        report.ok = not report.errors
        with self._lock:
            state = self._staging.setdefault(key, StagingState(key, version))
            state.version = version
            state.report = report
            state.validated = report.ok
            self._record(
                key,
                "validate",
                version,
                current,
                report.ok,
                {"samples": report.samples_checked, "errors": report.error_messages()},
            )
        return report

    def commit(self, model: str | type[Model], version: str | None = None) -> ContractSpec:
        """Atomically switch the default path to the validated staged version."""
        key = self.registry.key_for(model)
        with self._lock:
            staging = self._staging.get(key)
            target = version or (staging.version if staging is not None else None)
            if target is None:
                raise RolloutError("no version to commit; stage and validate first", model=key)
            spec = self.registry.get(key, target)
            if spec is None:
                raise UnknownContractVersionError(target, self.registry.versions(key), model=key)
            if staging is None or staging.version != target or not staging.validated:
                report = staging.report if staging is not None else None
                if report is None:
                    report = self.stage(key, target)
                raise RolloutValidationError(report)

            previous = self._default.get(key)
            self._previous[key] = previous
            self._default[key] = target
            self.registry.set_default(key, target)
            staging.validated = True
            self._record(key, "commit", target, previous, True)
            return spec

    def promote(
        self,
        model: str | type[Model],
        version: str,
        *,
        samples: Sequence[Mapping[str, Any]] = (),
        checks: Sequence[CheckCallable] = (),
        auto_alias_migration: bool = True,
    ) -> ContractSpec:
        """Validate then commit in one call; the default only switches on success.

        If the candidate has no migration path from the current default but the
        two registered specs only differ by aliases, an alias-rename migration
        is registered automatically (when ``auto_alias_migration`` is set).
        """
        key = self.registry.key_for(model)
        self.stage(model, version)
        report = self.validate_staging(model, samples=samples, checks=checks, version=version)

        if not report.ok and auto_alias_migration:
            current = self._default.get(key)
            old_spec = self.registry.get(key, current) if current else None
            new_spec = self.registry.get(key, version)
            if (
                old_spec is not None
                and new_spec is not None
                and not self.migrator.has_path(key, current or "", version)
            ):
                # Re-stage after registering the derived alias migration.
                self.migrator.register_alias_renames(old_spec, new_spec)
                report = self.stage(model, version)
                report = self.validate_staging(
                    model, samples=samples, checks=checks, version=version
                )

        if not report.ok:
            self._record(
                key,
                "promote_failed",
                version,
                self._default.get(key),
                False,
                {"errors": report.error_messages()},
            )
            raise RolloutValidationError(report)
        return self.commit(model, version)

    def rollback(self, model: str | type[Model], version: str | None = None) -> str:
        """Restore the previous default immediately, in this process.

        ``version`` may name an explicit target; otherwise the version active
        before the last commit is restored.  The version being rolled back from
        becomes the new "previous", so the switch remains reversible at runtime.
        """
        key = self.registry.key_for(model)
        with self._lock:
            target = version or self._previous.get(key)
            if target is None:
                raise RolloutError(f"no previous version to roll back to for {key}", model=key)
            if self.registry.get(key, target) is None:
                raise UnknownContractVersionError(target, self.registry.versions(key), model=key)
            current = self._default.get(key)
            self._previous[key] = current
            self._default[key] = target
            self.registry.set_default(key, target)
            self._staging.pop(key, None)
            self._record(key, "rollback", target, current, True)
            return target

    # -- client-facing resolution ------------------------------------------

    def resolve(
        self,
        model: str | type[Model],
        version: str | None = None,
        *,
        policy: DegradationPolicy | str = DegradationPolicy.FALLBACK,
    ) -> ResolvedContract:
        """Resolve a client version, recording rollout-visible degradations."""
        resolution = self.registry.resolve(model, version, policy=policy)
        if resolution.degraded and resolution.event is not None:
            with self._lock:
                self._record(
                    resolution.model_key,
                    "degrade",
                    resolution.served_version,
                    resolution.requested_version,
                    True,
                    {"reason": resolution.reason, "policy": resolution.policy.value},
                )
        return resolution


#: Alternate controller-style name.
ContractRollout = RolloutManager
RolloutController = RolloutManager


# ---------------------------------------------------------------------------
# Facade and module-level convenience API
# ---------------------------------------------------------------------------


class ContractManager:
    """Facade bundling a :class:`ContractRegistry`, :class:`ContractMigrator`
    and :class:`RolloutManager` for one application.
    """

    def __init__(
        self,
        registry: ContractRegistry | None = None,
        migrator: ContractMigrator | None = None,
        rollout: RolloutManager | None = None,
    ) -> None:
        self.registry = registry or ContractRegistry()
        self.migrator = migrator or ContractMigrator()
        self.rollout = rollout or RolloutManager(self.registry, self.migrator)

    # -- building / registration -------------------------------------------

    def build(
        self,
        model_cls: type[Model],
        *,
        version: str = "1",
        register: bool = True,
        set_default: bool | None = None,
        **kwargs: Any,
    ) -> ContractSpec:
        spec = ContractSpec.build(model_cls, version=version, **kwargs)
        if register:
            self.registry.register(spec, set_default=set_default)
        return spec

    def build_versions(
        self,
        model_cls: type[Model],
        version_specs: Sequence[ContractVersionSpec],
        *,
        auto_alias_migrations: bool = True,
    ) -> dict[str, ContractSpec]:
        """Build and register several coexisting versions for one model."""
        built: dict[str, ContractSpec] = {}
        previous: ContractSpec | None = None
        for version_spec in version_specs:
            spec = ContractSpec.build(
                model_cls,
                version=version_spec.version,
                name=version_spec.name,
                supersedes=version_spec.supersedes,
                description=version_spec.description,
                include=version_spec.include,
                exclude=version_spec.exclude,
                optional=version_spec.optional,
                field_aliases=version_spec.field_aliases,
                legacy_aliases=version_spec.legacy_aliases,
                alias_generator=version_spec.alias_generator,
            )
            self.registry.register(spec)
            built[spec.version] = spec
            if auto_alias_migrations and previous is not None:
                self.migrator.register_alias_renames(previous, spec)
            previous = spec
        return built

    # -- request path -------------------------------------------------------

    def resolve(
        self,
        model: str | type[Model],
        version: str | None = None,
        *,
        policy: DegradationPolicy | str = DegradationPolicy.FALLBACK,
    ) -> ResolvedContract:
        return self.rollout.resolve(model, version, policy=policy)

    def validate(
        self,
        model: str | type[Model],
        payload: Any,
        version: str | None = None,
        *,
        policy: DegradationPolicy | str = DegradationPolicy.FALLBACK,
        raise_on_error: bool = True,
    ) -> ContractResult:
        resolution = self.resolve(model, version, policy=policy)
        result = resolution.spec.validate(payload)
        if raise_on_error and not result.ok:
            raise ContractValidationError(result.errors, model=resolution.spec.contract_name)
        return result

    def dump(
        self,
        model: str | type[Model],
        obj: Any,
        version: str | None = None,
        *,
        policy: DegradationPolicy | str = DegradationPolicy.FALLBACK,
        by_alias: bool = True,
    ) -> Any:
        resolution = self.resolve(model, version, policy=policy)
        return resolution.spec.dump(obj, by_alias=by_alias)

    # -- lifecycle delegates -----------------------------------------------

    def promote(self, model: str | type[Model], version: str, **kwargs: Any) -> ContractSpec:
        return self.rollout.promote(model, version, **kwargs)

    def rollback(self, model: str | type[Model], version: str | None = None) -> str:
        return self.rollout.rollback(model, version)

    def set_initial(self, model: str | type[Model], version: str) -> ContractSpec:
        return self.rollout.set_initial(model, version)


#: Convenience alias for the orchestration facade.
ContractFacade = ContractManager

#: Process-wide default manager.  Applications with isolated contract sets can
#: instantiate :class:`ContractManager` themselves instead.
default_contract_manager = ContractManager()


def build_contract(
    model_cls: type[Model],
    *,
    version: str = "1",
    **kwargs: Any,
) -> ContractSpec:
    """Build a :class:`ContractSpec` without registering it globally."""
    return ContractSpec.build(model_cls, version=version, **kwargs)


def contract_model_creator(
    model_cls: type[Model],
    *,
    version: str = "1",
    name: str | None = None,
    field_aliases: Mapping[str, str] | None = None,
    legacy_aliases: Mapping[str, Sequence[str]] | None = None,
    alias_generator: Callable[[str], str] | None = None,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    optional: Sequence[str] = (),
    **kwargs: Any,
) -> type[BaseModel]:
    """Create a versioned Pydantic model driven by a shared :class:`FieldSpec`.

    Drop-in companion to :func:`tortoise.contrib.pydantic.pydantic_model_creator`
    with explicit contract-version alias control.  The generated model has
    ``model_config["contract_spec"]`` pointing at its :class:`ContractSpec`.
    """
    spec = ContractSpec.build(
        model_cls,
        version=version,
        name=name,
        field_aliases=field_aliases,
        legacy_aliases=legacy_aliases,
        alias_generator=alias_generator,
        include=include,
        exclude=exclude,
        optional=optional,
        **kwargs,
    )
    return spec.create_pydantic_model()


def build_contract_versions(
    model_cls: type[Model],
    version_specs: Sequence[ContractVersionSpec],
    *,
    manager: ContractManager | None = None,
) -> dict[str, ContractSpec]:
    """Build, register and link several contract versions (see :class:`ContractVersionSpec`)."""
    manager = manager or default_contract_manager
    return manager.build_versions(model_cls, version_specs)


def get_contract(
    model: str | type[Model],
    version: str | None = None,
    *,
    manager: ContractManager | None = None,
) -> ContractSpec | None:
    manager = manager or default_contract_manager
    return manager.registry.get(model, version)


def validate_contract(
    model: str | type[Model],
    payload: Any,
    version: str | None = None,
    *,
    manager: ContractManager | None = None,
    raise_on_error: bool = True,
) -> ContractResult:
    manager = manager or default_contract_manager
    return manager.validate(model, payload, version, raise_on_error=raise_on_error)


def dump_contract(
    model: str | type[Model],
    obj: Any,
    version: str | None = None,
    *,
    manager: ContractManager | None = None,
    by_alias: bool = True,
) -> Any:
    manager = manager or default_contract_manager
    return manager.dump(model, obj, version, by_alias=by_alias)


def fetch_contract_relations(spec: ContractSpec) -> list[str]:
    """Return the ``__``-joined fetch paths needed to serialise ``spec`` from ORM."""
    paths: list[str] = []
    for field_name, field_spec in spec.fields.items():
        if not field_spec.relation.is_relation or field_spec.target_contract is None:
            continue
        sub_paths = fetch_contract_relations(field_spec.target_contract)
        if sub_paths:
            paths.extend(f"{field_name}__{sub}" for sub in sub_paths)
        else:
            paths.append(field_name)
    return paths


async def contract_from_tortoise(
    spec: ContractSpec,
    obj: Model,
    *,
    fetch: bool = True,
    by_alias: bool = True,
) -> Any:
    """Prefetch the contract's relations and serialise an ORM instance to data."""
    if fetch:
        await obj.fetch_related(*fetch_contract_relations(spec))
    return spec.dump(obj, by_alias=by_alias)
