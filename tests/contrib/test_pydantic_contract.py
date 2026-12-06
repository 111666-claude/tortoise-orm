"""
Tests for the versioned Pydantic contract framework
(:mod:`tortoise.contrib.pydantic.contract`).

These tests pin down the requirements of the contract upgrade:

* generation, validation and serialisation share one :class:`FieldSpec`
* relation *missing* vs explicit ``null`` are distinguishable
* contract versions keep legacy field aliases and report model field paths
* plain models, nested relations and the existing JSON output stay compatible
* old/new clients coexist, unknown versions degrade explicitly
* migration converts safely (or degrades), and the default path switches only
  after full validation + commit, with runtime rollback that needs no restart
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import pytest_asyncio

from tortoise import fields
from tortoise.context import tortoise_test_context
from tortoise.contrib.pydantic import (
    ContractManager,
    ContractSpec,
    ContractValidationError,
    FieldSpec,
    Presence,
    pydantic_model_creator,
)
from tortoise.contrib.pydantic import contract as C
from tortoise.models import Model

# ---------------------------------------------------------------------------
# Local model graph (used by the pure contract tests; no DB required)
# ---------------------------------------------------------------------------


class ContractOrg(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=64)

    class Meta:
        table = "contract_org"


class ContractPerson(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=64)
    email = fields.CharField(max_length=128, null=True)
    org = fields.ForeignKeyField(ContractOrg, related_name="people", null=True)

    class Meta:
        table = "contract_person"


class ContractTag(Model):
    id = fields.IntField(primary_key=True)
    label = fields.CharField(max_length=32)

    class Meta:
        table = "contract_tag"


class ContractArticle(Model):
    id = fields.IntField(primary_key=True)
    title = fields.CharField(max_length=128)
    author = fields.ForeignKeyField(ContractPerson, related_name="articles")
    editor = fields.ForeignKeyField(ContractPerson, related_name="edited_articles", null=True)
    tags = fields.ManyToManyField(
        ContractTag, related_name="articles", through="contract_article_tag"
    )

    class Meta:
        table = "contract_article"


class ContractScalar(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=32)
    note = fields.TextField(null=True)
    score = fields.IntField(default=0)

    class Meta:
        table = "contract_scalar"


@pytest_asyncio.fixture(scope="function")
async def contract_db():
    """Fresh sqlite context with the contract test models and schema."""
    async with tortoise_test_context(
        modules=["tests.contrib.test_pydantic_contract"],
        db_url="sqlite://:memory:",
        app_label="models",
        connection_label="models",
    ) as ctx:
        yield ctx


# ---------------------------------------------------------------------------
# 1. Shared field description
# ---------------------------------------------------------------------------


def test_field_spec_is_the_single_description_for_generation_validation_dump():
    spec = ContractSpec.build(ContractScalar, version="1")
    assert set(spec.fields) == {"id", "name", "note", "score"}

    # The generated Pydantic model is built from the very same FieldSpecs.
    model = spec.pydantic_model
    assert model.model_config["contract_spec"] is spec
    for name, field_spec in spec.fields.items():
        assert name in model.model_fields
        assert model.model_fields[name].annotation == field_spec.pydantic_annotation()

    # Validation and serialisation go through that model.
    result = spec.validate({"id": 1, "name": "x", "note": None})
    assert result.ok
    assert result.data is not None
    assert spec.dump({"id": 1, "name": "x", "note": None, "score": 3}) == {
        "id": 1,
        "name": "x",
        "note": None,
        "score": 3,
    }


def test_callable_default_becomes_default_factory():
    class CallableDefaultModel(Model):
        id = fields.IntField(primary_key=True)
        token = fields.TextField(default=lambda: "generated-token")

        class Meta:
            table = "contract_callable_default"

    cspec = ContractSpec.build(CallableDefaultModel, version="1")
    info = cspec.pydantic_model.model_fields["token"]
    assert info.default_factory is not None
    instance = cspec.pydantic_model.model_validate({"id": 1})
    assert instance.token == "generated-token"
    # Factories are not baked into the JSON schema as a static default.
    token_schema = cspec.pydantic_model.model_json_schema()["properties"]["token"]
    assert "default" not in token_schema


def test_field_spec_bridge_from_generated_pydantic_field(db_simple):
    """FieldSpec can be reconstructed from an existing creator-generated field."""
    from tests.testmodels import User

    creator_model = pydantic_model_creator(User, name="UserForBridge")
    orm_field = User._meta.fields_map["username"]
    pfield = creator_model.model_fields["username"]
    spec = FieldSpec.from_pydantic_field("username", pfield, annotation=str, orm_field=orm_field)
    assert spec.name == "username"
    assert spec.annotation is str
    assert spec.relation is C.RelationKind.NONE
    assert spec.required is True


def test_optional_contract_fields_default_to_none_for_patch_style():
    """``optional`` mirrors the creator's PATCH semantics: the listed fields may
    be omitted and default to ``None`` even when the ORM field is not nullable,
    while explicit ``None`` is accepted and recorded as set."""
    spec = ContractSpec.build(
        ContractScalar,
        version="1",
        optional=("name", "note"),
    )
    assert spec.fields["name"].optional is True
    model = spec.pydantic_model
    assert model.model_fields["name"].is_required() is False
    assert model.model_fields["note"].is_required() is False
    # The primary key stays required unless explicitly marked optional.
    assert model.model_fields["id"].is_required() is True

    # Supplying the required pk, the optional fields default to None and are
    # absent from model_fields_set.
    result = spec.validate({"id": 1})
    assert result.ok, result.errors
    assert result.data is not None
    assert result.data.name is None and result.data.note is None
    assert "name" not in result.data.model_fields_set

    # Explicit null is accepted and recorded as explicitly set.
    explicit = spec.validate({"id": 1, "name": None})
    assert explicit.ok
    assert "name" in explicit.data.model_fields_set
    assert explicit.presence["name"] is Presence.NULL

    # Missing required pk is still reported with its field path.
    missing_pk = spec.validate({"name": "x"})
    assert not missing_pk.ok
    assert any(e.field_path == "id" for e in missing_pk.errors)

    # Marking every field optional yields a fully empty PATCH contract.
    patch_spec = ContractSpec.build(
        ContractScalar,
        version="1",
        optional=("id", "name", "note", "score"),
    )
    empty = patch_spec.validate({})
    assert empty.ok, empty.errors
    assert empty.data is not None
    assert empty.data.model_dump(exclude_unset=True) == {}


# ---------------------------------------------------------------------------
# 2. Missing vs explicit null for relations
# ---------------------------------------------------------------------------


def test_relation_missing_and_explicit_null_are_distinguishable():
    spec = ContractSpec.build(
        ContractArticle, version="1", include=("id", "title", "author", "editor")
    )

    absent = spec.validate({"id": 1, "title": "t"})  # author is required -> invalid
    assert not absent.ok
    assert spec.relation_presence({"id": 1, "title": "t"}, "author") is Presence.MISSING

    explicit_null = spec.validate({"id": 1, "title": "t", "author": None})
    # author is non-nullable in the ORM (no null=True) so explicit null is rejected.
    assert not explicit_null.ok
    assert spec.relation_presence({"author": None}, "author") is Presence.NULL

    nullable_editor_missing = spec.validate({"id": 1, "title": "t", "author": 2})
    assert nullable_editor_missing.ok
    assert nullable_editor_missing.presence["editor"] is Presence.MISSING
    assert nullable_editor_missing.data is not None
    # The defaulted/absent nullable relation is None in the instance, but the
    # field was not explicitly set (model_fields_set proves the distinction).
    assert "editor" not in nullable_editor_missing.data.model_fields_set
    assert nullable_editor_missing.data.editor is None

    editor_null = spec.validate({"id": 1, "title": "t", "author": 2, "editor": None})
    assert editor_null.ok
    assert editor_null.presence["editor"] is Presence.NULL
    assert "editor" in editor_null.data.model_fields_set
    assert editor_null.data.editor is None

    states = spec.relation_states({"author": 3, "editor": None})
    assert states == {"author": Presence.SET, "editor": Presence.NULL}


def test_relation_accepts_id_or_nested_object_and_reports_bad_data_at_validation():
    spec = ContractSpec.build(ContractArticle, version="1", include=("id", "title", "author"))

    by_id = spec.validate({"id": 1, "title": "t", "author": 7})
    assert by_id.ok and by_id.data is not None
    assert by_id.data.author == 7

    nested = spec.validate({"id": 1, "title": "t", "author": {"id": 9, "name": "Alice"}})
    assert nested.ok and nested.data is not None
    assert nested.data.author.name == "Alice"  # type: ignore[union-attr]

    # Illegal relation data fails NOW, at validation, with a path -- not later
    # during ORM serialisation.
    bad = spec.validate({"id": 1, "title": "t", "author": "not-a-relation"})
    assert not bad.ok
    paths = [".".join(str(p) for p in e.path) for e in bad.errors]
    assert any("author" in p for p in paths), paths

    with pytest.raises(ContractValidationError) as exc_info:
        spec.validate_or_raise({"id": 1, "title": 5, "author": {"name": 1}})
    error = exc_info.value
    assert error.model_name == spec.contract_name
    # Every reported path reaches a real model field.
    for field_error in error.field_errors:
        assert "function-wrap" not in ".".join(str(p) for p in field_error.path)
    joined = [e.field_path for e in error.field_errors]
    assert any(p.startswith("title") for p in joined)
    assert any("author" in p and "name" in p for p in joined), joined
    # Pydantic-compatible error dict shape.
    assert all({"type", "loc", "msg"} <= set(e) for e in error.errors())


def test_nested_relation_error_path_includes_full_model_path():
    spec = ContractSpec.build(ContractArticle, version="1", include=("id", "title", "author"))
    result = spec.validate(
        {
            "id": 1,
            "title": "t",
            "author": {"id": 1, "name": 123, "org": {"id": 1, "name": 9}},
        }
    )
    assert not result.ok
    paths = [e.field_path for e in result.errors]
    assert any("author.name" in p for p in paths), paths
    assert any("author.org.name" in p for p in paths), paths
    # Qualified path carries the root contract/model name.
    assert any(e.qualified_path.startswith(spec.contract_name + ".author") for e in result.errors)


# ---------------------------------------------------------------------------
# 3. Contract versions and legacy aliases
# ---------------------------------------------------------------------------


def _versioned_book_manager() -> ContractManager:
    manager = ContractManager()
    manager.build(
        ContractArticle,
        version="1",
        include=("id", "title", "author"),
        field_aliases={"title": "articleTitle", "author": "authorRef"},
    )
    manager.build(
        ContractArticle,
        version="2",
        include=("id", "title", "author"),
        field_aliases={"title": "titleV2"},
        legacy_aliases={"title": ("articleTitle",), "author": ("authorRef",)},
    )
    manager.set_initial(ContractArticle, "1")
    return manager


def test_version_contracts_keep_legacy_aliases_and_current_aliases():
    manager = _versioned_book_manager()

    # Old client (v1): old aliases on the wire, old alias on output.
    v1 = manager.resolve(ContractArticle, "1").spec
    old_payload = {"id": 1, "articleTitle": "Old", "authorRef": 3}
    old_result = v1.validate(old_payload)
    assert old_result.ok, old_result.errors
    assert old_result.data is not None
    assert old_result.data.model_dump(by_alias=True) == {
        "id": 1,
        "articleTitle": "Old",
        "authorRef": 3,
    }

    # New client (v2): current alias.
    v2 = manager.resolve(ContractArticle, "2").spec
    new_result = v2.validate({"id": 1, "titleV2": "New", "author": 4})
    assert new_result.ok, new_result.errors
    assert new_result.data.model_dump(by_alias=True) == {
        "id": 1,
        "titleV2": "New",
        "author": 4,
    }

    # v2 still accepts the v1 aliases (contract version change preserves them).
    legacy_result = v2.validate(old_payload)
    assert legacy_result.ok, legacy_result.errors
    assert legacy_result.data is not None
    # Under v2 output uses the new alias even when legacy input was used.
    assert legacy_result.data.model_dump(by_alias=True)["titleV2"] == "Old"

    # Canonical field names keep working on every version.
    assert v2.validate({"id": 1, "title": "Canonical", "author": 5}).ok


def test_alias_generator_supported():
    spec = ContractSpec.build(
        ContractPerson,
        version="1",
        include=("id", "name", "email"),
        alias_generator=lambda s: "".join(part.title() for part in s.split("_")),
    )
    # "name" -> "Name"; "email" -> "Email"
    result = spec.validate({"Id": 1, "Name": "Ada", "Email": "a@x"})
    assert result.ok, result.errors
    assert spec.dump({"id": 1, "name": "Ada", "email": "a@x"}, by_alias=True) == {
        "Id": 1,
        "Name": "Ada",
        "Email": "a@x",
    }


# ---------------------------------------------------------------------------
# 4. Registry: coexistence and explicit degradation for unknown versions
# ---------------------------------------------------------------------------


def test_registry_unknown_version_degrades_explicitly():
    registry = C.ContractRegistry()
    v1 = ContractSpec.build(ContractScalar, version="1")
    v2 = ContractSpec.build(ContractScalar, version="2")
    registry.register(v1)
    registry.register(v2, set_default=True)

    resolution = registry.resolve(ContractScalar, "99")
    assert resolution.degraded is True
    assert resolution.reason == C.REASON_UNKNOWN_VERSION
    assert resolution.served_version == "2"
    assert resolution.event is not None
    assert registry.degradations[-1].reason == C.REASON_UNKNOWN_VERSION
    assert "99" in resolution.notice

    legacy = registry.resolve(ContractScalar, "99", policy=C.DegradationPolicy.LEGACY)
    assert legacy.degraded and legacy.served_version == "1"

    with pytest.raises(C.UnknownContractVersionError) as exc_info:
        registry.resolve(ContractScalar, "99", policy=C.DegradationPolicy.RAISE)
    assert exc_info.value.version == "99"
    assert list(exc_info.value.known_versions) == ["1", "2"]

    # A known version is served directly with no degradation.
    direct = registry.resolve(ContractScalar, "1")
    assert not direct.degraded and direct.spec is v1


def test_manager_validate_routes_versions_and_can_raise_contract_error():
    manager = _versioned_book_manager()
    result = manager.validate(
        ContractArticle,
        {"id": 1, "articleTitle": "x", "authorRef": 1},
        version="1",
    )
    assert result.ok

    with pytest.raises(C.UnknownContractVersionError):
        manager.validate(
            ContractArticle,
            {"id": 1},
            version="nope",
            policy=C.DegradationPolicy.RAISE,
        )


# ---------------------------------------------------------------------------
# 5. Migration between contract versions
# ---------------------------------------------------------------------------


def test_alias_migration_renames_payload_keys_between_versions():
    manager = _versioned_book_manager()
    # The manager built no migration edges automatically; register the derived
    # alias migration (build_versions does this automatically).
    v1 = manager.registry.get(ContractArticle, "1")
    v2 = manager.registry.get(ContractArticle, "2")
    manager.migrator.register_alias_renames(v1, v2)

    migrated = manager.migrator.migrate(
        {"id": 1, "articleTitle": "Dune", "authorRef": 7, "extra": "keep"},
        ContractArticle,
        "1",
        "2",
    )
    assert migrated == {"id": 1, "titleV2": "Dune", "author": 7, "extra": "keep"}
    # The renamed contract fields validate against the new contract; unknown
    # passthrough keys are the migrator's responsibility (the contract forbids
    # extras at the boundary).
    assert v2.validate({k: v for k, v in migrated.items() if k != "extra"}).ok


def test_migration_chain_bfs_and_batch_report():
    migrator = C.ContractMigrator()
    key = C.ContractRegistry.key_for(ContractScalar)
    migrator.register(
        C.ContractMigration(
            key,
            "1",
            "2",
            upgrade=lambda p: {**p, "stage_1_2": True},
        )
    )
    migrator.register(
        C.ContractMigration(
            key,
            "2",
            "3",
            upgrade=lambda p: {**p, "stage_2_3": True},
        )
    )
    assert [
        f"{m.from_version}->{m.to_version}" for m in migrator.path(ContractScalar, "1", "3")
    ] == [
        "1->2",
        "2->3",
    ]
    out = migrator.migrate_safe({"id": 1}, ContractScalar, "1", "3")
    assert (
        out.ok
        and out.payload
        == {
            "id": 1,
            "stage_1_2": True,
            "stage_2_3": True,
        }
        and out.steps == ["1->2", "2->3"]
    )

    report = migrator.migrate_many([{"id": 1}, {"id": 2}], ContractScalar, "1", "3")
    assert report.total == 2 and report.succeeded == 2 and report.all_ok


def test_unsafe_migration_enters_explicit_degradation():
    migrator = C.ContractMigrator()
    key = C.ContractRegistry.key_for(ContractScalar)

    def unsafe_upgrade(payload: dict[str, Any]) -> dict[str, Any]:
        raise C.ContractMigrationUnsafe("ambiguous alias mapping")

    migrator.register(C.ContractMigration(key, "1", "2", upgrade=unsafe_upgrade))

    # Strict mode raises a typed migration error.
    with pytest.raises(C.ContractMigrationError) as exc_info:
        migrator.migrate({"id": 1}, ContractScalar, "1", "2")
    assert "ambiguous" in str(exc_info.value)

    # Safe mode returns an explicit degraded outcome with the original payload.
    outcome = migrator.migrate_safe({"id": 1, "name": "x"}, ContractScalar, "1", "2")
    assert not outcome.ok and outcome.degraded
    assert outcome.reason == C.REASON_UNSAFE_MIGRATION
    assert outcome.payload == {"id": 1, "name": "x"}
    assert isinstance(outcome.error, C.ContractMigrationError)

    # No path at all is also an explicit degradation, not a silent transform.
    missing = migrator.migrate_safe({"id": 1}, ContractScalar, "1", "9")
    assert missing.degraded and missing.reason == C.REASON_UNSAFE_MIGRATION

    batch = migrator.migrate_many([{"id": 1}, {"id": 2}], ContractScalar, "1", "2")
    assert batch.degraded == 2 and batch.failed == 0  # degraded outcomes are counted separately


def test_safe_check_failure_is_unsafe():
    migrator = C.ContractMigrator()
    key = C.ContractRegistry.key_for(ContractScalar)
    migrator.register(
        C.ContractMigration(
            key,
            "1",
            "2",
            upgrade=lambda p: p,
            safe_check=lambda p: p.get("name") is not None,
        )
    )
    good = migrator.migrate_safe({"name": "ok"}, ContractScalar, "1", "2")
    assert good.ok
    bad = migrator.migrate_safe({"id": 1}, ContractScalar, "1", "2")
    assert bad.degraded and "safe_check" in str(bad.error)


# ---------------------------------------------------------------------------
# 6. Rollout lifecycle: validate -> commit switch, runtime rollback
# ---------------------------------------------------------------------------


def _rollout_manager_with_v1_v2() -> ContractManager:
    manager = ContractManager()
    manager.build(
        ContractArticle,
        version="1",
        include=("id", "title", "author"),
        field_aliases={"title": "oldTitle"},
    )
    manager.build(
        ContractArticle,
        version="2",
        include=("id", "title", "author"),
        field_aliases={"title": "newTitle"},
        legacy_aliases={"title": ("oldTitle",)},
    )
    manager.set_initial(ContractArticle, "1")
    return manager


def test_default_path_does_not_switch_until_full_validation_and_commit():
    manager = _rollout_manager_with_v1_v2()
    rollout = manager.rollout
    key = C.ContractRegistry.key_for(ContractArticle)

    # Staging alone must not move the default.  With no migration edge yet the
    # static stage report honestly flags the missing version path.
    report = rollout.stage(ContractArticle, "2")
    assert not report.ok
    assert any("migration path" in e for e in report.error_messages())
    assert rollout.current_version(ContractArticle) == "1"

    # Validation with an invalid sample rejects promotion and leaves v1 active.
    with pytest.raises(C.RolloutValidationError) as exc_info:
        manager.promote(
            ContractArticle,
            "2",
            samples=[{"id": 1, "title": 123, "author": 1}],
        )
    assert exc_info.value.report.version == "2"
    assert rollout.current_version(ContractArticle) == "1"
    assert rollout.registry.get(ContractArticle, "2") is not None  # candidate stays registered

    # A user check can also veto promotion.
    def veto_check(rm: C.RolloutManager, report: C.StagingReport) -> bool:
        return False

    with pytest.raises(C.RolloutValidationError):
        manager.promote(
            ContractArticle,
            "2",
            samples=[{"id": 1, "newTitle": "ok", "author": 1}],
            checks=[veto_check],
        )
    assert rollout.current_version(ContractArticle) == "1"

    # Complete validation + commit switches the default atomically.
    spec_v2 = manager.promote(
        ContractArticle,
        "2",
        samples=[
            {"id": 1, "newTitle": "good", "author": 1},
            {"id": 2, "oldTitle": "legacy-still-accepted", "author": 2},
        ],
    )
    assert spec_v2.version == "2"
    assert rollout.current_version(ContractArticle) == "2"
    assert rollout.previous_version(ContractArticle) == "1"
    status = rollout.status()[key]
    assert status["default"] == "2" and status["previous"] == "1"
    actions = [e.action for e in rollout.history]
    assert "commit" in actions and actions.index("validate") < actions.index("commit")


def test_rollback_is_runtime_and_old_clients_keep_working():
    manager = _rollout_manager_with_v1_v2()
    manager.promote(
        ContractArticle,
        "2",
        samples=[{"id": 1, "newTitle": "ok", "author": 1}],
    )
    assert manager.resolve(ContractArticle).served_version == "2"

    # Old client pinned to v1 during the window.
    old_resolution = manager.resolve(ContractArticle, "1")
    assert old_resolution.spec.version == "1"
    assert old_resolution.spec.validate({"id": 1, "oldTitle": "old", "author": 2}).ok

    # Runtime rollback -- same process, no restart.
    restored = manager.rollback(ContractArticle)
    assert restored == "1"
    assert manager.rollout.current_version(ContractArticle) == "1"

    # After rollback the default is the old behaviour again...
    assert manager.resolve(ContractArticle).spec.version == "1"
    assert manager.validate(ContractArticle, {"id": 1, "oldTitle": "still works", "author": 1}).ok

    # ...while the new version remains registered and usable by new clients.
    v2 = manager.registry.get(ContractArticle, "2")
    assert v2 is not None
    assert v2.validate({"id": 1, "newTitle": "new still works", "author": 1}).ok
    assert manager.resolve(ContractArticle, "2").spec.version == "2"

    # Rollback is reversible at runtime (toggle back to v2 explicitly).
    assert manager.rollback(ContractArticle, "2") == "2"
    assert manager.rollout.current_version(ContractArticle) == "2"


def test_unknown_version_during_window_degrades_and_is_recorded():
    manager = _rollout_manager_with_v1_v2()
    manager.promote(ContractArticle, "2", samples=[{"id": 1, "newTitle": "x", "author": 1}])

    resolution = manager.rollout.resolve(ContractArticle, "v-next-99")
    assert resolution.degraded
    assert resolution.served_version == "2"  # current default
    assert resolution.reason == C.REASON_UNKNOWN_VERSION

    degrade_events = [e for e in manager.rollout.history if e.action == "degrade"]
    assert len(degrade_events) == 1
    assert degrade_events[0].version == "2"

    # A legacy-policy resolution serves v1 (the pre-upgrade behaviour).
    legacy = manager.rollout.resolve(ContractArticle, "whatever", policy=C.DegradationPolicy.LEGACY)
    assert legacy.served_version == "1"


def test_rollback_without_previous_raises():
    rollout = C.RolloutManager()
    spec = ContractSpec.build(ContractScalar, version="1")
    rollout.registry.register(spec)
    with pytest.raises(C.RolloutError):
        rollout.rollback(ContractScalar)


# ---------------------------------------------------------------------------
# 7. Compatibility with the existing generator and JSON output
# ---------------------------------------------------------------------------


def test_contract_plain_model_matches_creator_values(db_simple):
    from tests.testmodels import User

    creator = pydantic_model_creator(User, name="UserCompatCreator")
    contract = ContractSpec.build(User, version="1")

    payload = {"id": 1, "username": "alice", "mail": "alice@example.com", "bio": "hi"}
    creator_instance = creator.model_validate(payload)
    contract_result = contract.validate(payload)
    assert contract_result.ok
    assert contract_result.data is not None

    assert creator_instance.model_dump(mode="json") == contract_result.data.model_dump(mode="json")

    # Both expose the same scalar field set.
    assert set(creator.model_fields) == set(contract.pydantic_model.model_fields)


def test_contract_model_creator_helper_attaches_spec():
    model = C.contract_model_creator(
        ContractScalar,
        version="7",
        name="ScalarContractV7",
        field_aliases={"name": "displayName"},
    )
    assert model.__name__ == "ScalarContractV7"
    spec = model.model_config["contract_spec"]
    assert isinstance(spec, ContractSpec) and spec.version == "7"
    instance = model.model_validate({"id": 1, "displayName": "x"})
    assert instance.model_dump(by_alias=True)["displayName"] == "x"


def test_existing_pydantic_creator_output_unchanged(db):
    """Smoke that the legacy generator still produces the documented shapes."""
    from tests.testmodels import Event

    Event_Pydantic = pydantic_model_creator(Event, name="EventLegacyCompat")
    schema = Event_Pydantic.model_json_schema()
    assert "event_id" in schema["properties"]
    assert "tournament" in schema["properties"]
    assert "participants" in schema["properties"]
    # Non-nullable FK stays required; nullable reporter is not.
    assert "tournament" in schema["required"]
    assert "reporter" not in schema["required"]


# ---------------------------------------------------------------------------
# 8. Real sqlite ORM nested-relation serialization through the shared contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_contract_serializes_nested_orm_graph(contract_db):
    org = await ContractOrg.create(name="Acme")
    person = await ContractPerson.create(name="Alice", email="a@acme", org=org)
    tag_py = await ContractTag.create(label="python")
    tag_db = await ContractTag.create(label="database")
    article = await ContractArticle.create(title="Hello", author=person)
    await article.tags.add(tag_py, tag_db)

    spec = ContractSpec.build(ContractArticle, version="1")
    data = await C.contract_from_tortoise(spec, article)

    assert data["id"] == article.id
    assert data["title"] == "Hello"
    assert data["author"] == {
        "id": person.id,
        "name": "Alice",
        "email": "a@acme",
        "org": {"id": org.id, "name": "Acme"},
    }
    assert sorted(tag["label"] for tag in data["tags"]) == ["database", "python"]
    # The payload is JSON-serializable (datetime-free graph here).
    json.dumps(data)


@pytest.mark.asyncio
async def test_contract_orm_missing_relation_vs_null(contract_db):
    person = await ContractPerson.create(name="Bob")
    article = await ContractArticle.create(title="Draft", author=person)
    # editor is nullable and unset.
    spec = ContractSpec.build(
        ContractArticle, version="1", include=("id", "title", "author", "editor")
    )
    data = await C.contract_from_tortoise(spec, article)
    assert data["editor"] is None

    # An explicit detached null graph serialises as null too.  Passing the
    # nullable relations explicitly avoids tortoise's lazy awaitable getter for
    # attributes that were never loaded.
    detached_author = ContractPerson.construct(id=1, name="X", org=None)
    detached = ContractArticle.construct(
        id=99, title="Detached", author=detached_author, editor=None
    )
    dumped = spec.dump(detached, mode="json")
    assert dumped["editor"] is None
    assert dumped["author"] == {"id": 1, "name": "X", "email": None, "org": None}


@pytest.mark.asyncio
async def test_contract_validation_catches_illegal_relation_before_orm(contract_db):
    spec = ContractSpec.build(ContractArticle, version="1", include=("id", "title", "author"))
    # No DB write happens: the bad relation payload is rejected at validation.
    result = spec.validate({"id": 1, "title": "x", "author": {"id": "not-an-int"}})
    assert not result.ok
    assert any("author.id" in e.field_path for e in result.errors)

    # A valid payload can be turned into an ORM-free validated instance and
    # dumped back to the external contract shape; nested contract fields carry
    # their own defaults (email/org absent -> null).
    ok = spec.validate({"id": 1, "title": "x", "author": {"id": 3, "name": "N"}})
    assert ok.ok
    assert ok.data.model_dump(mode="json")["author"] == {
        "id": 3,
        "name": "N",
        "email": None,
        "org": None,
    }


# ---------------------------------------------------------------------------
# 9. Module / package surface and aliases
# ---------------------------------------------------------------------------


def test_public_api_surface_and_alias_modules():
    import tortoise.contrib.pydantic.contracts as contracts_pkg
    from tortoise.contrib.pydantic import contract as contract_mod

    for name in (
        "FieldSpec",
        "ContractSpec",
        "ContractRegistry",
        "ContractMigrator",
        "RolloutManager",
        "ContractManager",
        "ContractValidationError",
        "UnknownContractVersionError",
        "Presence",
        "RelationKind",
        "DegradationPolicy",
        "UNSET",
        "MISSING",
        "build_contract",
        "contract_model_creator",
    ):
        assert hasattr(contract_mod, name), name
        assert hasattr(contracts_pkg, name), f"contracts alias module missing {name}"

    # Alternative vocabulary aliases resolve to the same descriptions.
    assert C.FieldDescriptor is FieldSpec
    assert C.FieldDescription is FieldSpec
    assert C.Contract is ContractSpec
    assert C.ContractDefinition is ContractSpec
    assert C.ContractSchema is ContractSpec
    assert C.ContractRollout is C.RolloutManager
    assert C.ContractFacade is ContractManager

    # The package re-exports the headline API.
    import tortoise.contrib.pydantic as pydantic_pkg

    assert pydantic_pkg.ContractManager is ContractManager
    assert pydantic_pkg.Contract is ContractSpec
    assert pydantic_pkg.FieldSpec is FieldSpec
    assert pydantic_pkg.pydantic_model_creator is pydantic_model_creator


def test_unset_sentinel_is_distinct_from_none():
    assert C.UNSET is C.MISSING
    assert C.UNSET is not None
    assert bool(C.UNSET) is False
    assert repr(C.UNSET) == "<UNSET>"


# ---------------------------------------------------------------------------
# 10. End-to-end facade: migration window with old and new clients
# ---------------------------------------------------------------------------


def test_end_to_end_migration_window_coexistence():
    manager = ContractManager()
    manager.build_versions(
        ContractPerson,
        [
            C.ContractVersionSpec(
                version="1",
                include=("id", "name", "email"),
                field_aliases={"name": "fullName"},
            ),
            C.ContractVersionSpec(
                version="2",
                include=("id", "name", "email"),
                field_aliases={"name": "nameV2"},
                legacy_aliases={"name": ("fullName",)},
                supersedes="1",
            ),
        ],
    )
    manager.set_initial(ContractPerson, "1")

    # build_versions registered the alias migration automatically.
    assert manager.migrator.has_path(ContractPerson, "1", "2")

    # Simulate the rollout gate with real sample traffic from both clients.
    manager.promote(
        ContractPerson,
        "2",
        samples=[
            {"id": 1, "nameV2": "New Client"},
            {"id": 2, "fullName": "Old Client"},
        ],
    )

    # New client default path.
    new_res = manager.resolve(ContractPerson)
    assert new_res.spec.version == "2"
    new_payload = manager.validate(
        ContractPerson, {"id": 1, "nameV2": "Grace", "email": "g@x"}, version="2"
    )
    assert new_payload.ok

    # Old client pinned to v1 keeps working with the old alias.
    old_payload = manager.validate(
        ContractPerson, {"id": 2, "fullName": "Oldie", "email": None}, version="1"
    )
    assert old_payload.ok
    assert old_payload.data.model_dump(by_alias=True)["fullName"] == "Oldie"

    # A client sending an unrecognised version gets explicit degradation.
    degraded = manager.resolve(ContractPerson, "v0-beta")
    assert degraded.degraded and degraded.reason == C.REASON_UNKNOWN_VERSION

    # Roll back: old default behaviour resumes immediately; both versions live.
    manager.rollback(ContractPerson)
    assert manager.resolve(ContractPerson).spec.version == "1"
    assert manager.validate(ContractPerson, {"id": 3, "fullName": "After Rollback"}, version="1").ok
    assert manager.registry.get(ContractPerson, "2") is not None
