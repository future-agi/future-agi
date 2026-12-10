"""Pure-Python unit and parity tests for ``tfc.db.fast_migrate``.

Every test runs without a database connection by recording schema-editor
invocations and comparing ``ProjectState`` and rendered ``StateApps`` against
stock Django (``fast_migrate_disabled()``).
"""

from __future__ import annotations

import os
import unittest
import warnings
from types import SimpleNamespace
from typing import Any
from unittest import mock

import django
from django.db import models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.migration import Migration
from django.db.migrations.operations.fields import (
    AddField,
    AlterField,
    RemoveField,
    RenameField,
)
from django.db.migrations.operations.models import (
    AddConstraint,
    AddIndex,
    AlterModelManagers,
    AlterModelOptions,
    AlterModelTable,
    AlterModelTableComment,
    AlterUniqueTogether,
    CreateModel,
    DeleteModel,
    RemoveConstraint,
    RemoveIndex,
    RenameIndex,
    RenameModel,
)
from django.db.migrations.operations.special import (
    RunPython,
    RunSQL,
    SeparateDatabaseAndState,
)
from django.db.migrations.state import ModelState, ProjectState

from tfc.db import fast_migrate


class _FakeFeatures:
    supports_foreign_keys = True
    supports_comments = True
    supports_comments_inline = False
    supports_expression_indexes = True
    can_rename_index = True
    allows_multiple_constraints_on_same_fields = True
    ignores_table_name_case = False
    connection_persists_old_columns = False
    supports_combined_alters = True
    requires_literal_defaults = False
    interprets_empty_strings_as_nulls = False


class _FakeConnection:
    alias = "default"
    vendor = "postgresql"
    in_atomic_block = False
    features = _FakeFeatures()
    ops = SimpleNamespace(prepare_sql_script=lambda sql: [sql])


def _describe_arg(value: Any) -> Any:
    if isinstance(value, type) and issubclass(value, models.Model):
        return (
            "Model",
            value._meta.label_lower,
            value._meta.db_table,
            value._meta.managed,
            tuple(f.name for f in value._meta.local_fields),
        )
    if isinstance(value, models.Field):
        target = None
        if value.remote_field is not None:
            rel_model = value.remote_field.model
            if isinstance(rel_model, type) and issubclass(rel_model, models.Model):
                target = (
                    rel_model._meta.label_lower,
                    rel_model._meta.db_table,
                    getattr(value.remote_field, "field_name", None),
                )
            else:
                target = str(rel_model)
        return (
            "Field",
            value.name,
            value.get_internal_type(),
            value.null,
            value.unique,
            value.primary_key,
            value.db_index,
            value.column,
            target,
        )
    if isinstance(value, (models.Index, models.BaseConstraint)):
        return (type(value).__name__, value.name, value.deconstruct())
    if isinstance(value, set):
        return ("set", tuple(sorted(value)))
    if isinstance(value, (list, tuple)):
        return tuple(_describe_arg(item) for item in value)
    return value


class _RecordingSchemaEditor:
    """Minimal schema editor double that captures DDL method signatures."""

    atomic_migration = True
    connection = _FakeConnection()

    def __init__(self) -> None:
        self.events: list[tuple[str, tuple[Any, ...], tuple[tuple[str, Any], ...]]] = []
        self.collected_sql: list[str] = []
        self.deferred_sql: list[Any] = []

    def _record(
        self, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> None:
        self.events.append(
            (
                method,
                tuple(_describe_arg(a) for a in args),
                tuple(sorted((k, _describe_arg(v)) for k, v in kwargs.items())),
            )
        )

    def _constraint_names(
        self, model: Any, column_names: Any = None, **kwargs: Any
    ) -> list[str]:
        self._record("_constraint_names", (model, column_names), kwargs)
        return ["synthetic_constraint"]

    def __getattr__(self, name: str) -> Any:
        def _handler(*args: Any, **kwargs: Any) -> None:
            self._record(name, args, kwargs)

        return _handler


def _canonical_value(value: Any) -> Any:
    """Normalize nested Field instances (e.g. ArrayField.base_field) by deconstruct."""
    if isinstance(value, models.Field):
        _, path, args, kwargs = value.deconstruct()
        return (
            "FieldDeconstruct",
            path,
            _canonical_value(args),
            _canonical_value(kwargs),
        )
    if isinstance(value, (models.Index, models.BaseConstraint)):
        path, args, kwargs = value.deconstruct()
        return (
            type(value).__name__,
            path,
            _canonical_value(args),
            _canonical_value(kwargs),
        )
    if isinstance(value, dict):
        return tuple(sorted((k, _canonical_value(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_canonical_value(v) for v in value)
    if isinstance(value, set):
        return ("set", tuple(sorted(_canonical_value(v) for v in value)))
    return value


def _canonical_project_state(state: ProjectState) -> dict[str, Any]:
    return {
        "real_apps": sorted(state.real_apps),
        "models": {
            key: {
                "app_label": ms.app_label,
                "name": ms.name,
                "bases": ms.bases,
                "managers": ms.managers,
                "options": _canonical_value(ms.options),
                "fields": {
                    fname: _canonical_value(field)
                    for fname, field in sorted(ms.fields.items())
                },
            }
            for key, ms in sorted(state.models.items())
        },
    }


def _snapshot_apps(apps: Any) -> dict[str, dict[str, Any]]:
    """Capture structural model and reverse-relation state from a StateApps."""
    snapshot: dict[str, dict[str, Any]] = {}
    for model in sorted(
        apps.get_models(include_auto_created=True), key=lambda m: m._meta.label_lower
    ):
        opts = model._meta
        related = sorted(
            (
                rel.related_model._meta.label_lower,
                rel.field.name,
                rel.get_accessor_name(),
            )
            for rel in opts.related_objects
        )
        snapshot[opts.label_lower] = {
            "db_table": opts.db_table,
            "proxy": opts.proxy,
            "managed": opts.managed,
            "fields": sorted(
                (f.name, f.get_internal_type(), getattr(f, "column", None))
                for f in opts.local_fields
            ),
            "m2m": sorted(f.name for f in opts.local_many_to_many),
            "indexes": sorted(idx.name for idx in opts.indexes),
            "constraints": sorted(c.name for c in opts.constraints),
            "related_objects": related,
        }
    return snapshot


def _make_migration(app_label: str, name: str, operations: list[Any]) -> Migration:
    migration = Migration(name, app_label)
    migration.operations = operations
    return migration


def _run_plan(
    migrations: list[Migration],
    *,
    fast: bool,
    collect_sql: bool = False,
) -> tuple[
    ProjectState,
    list[tuple[str, tuple[Any, ...], tuple[tuple[str, Any], ...]]],
    list[str],
    int,
    list[str],
]:
    editor = _RecordingSchemaEditor()
    state = ProjectState()
    render_calls = 0
    orig_render = ModelState.render

    def _counting_render(self_state: ModelState, apps: Any) -> Any:
        nonlocal render_calls
        render_calls += 1
        return orig_render(self_state, apps)

    ctx = mock.patch.object(ModelState, "render", _counting_render)
    prev_in_executor = getattr(fast_migrate._ACTIVE, "in_executor_migrate", False)
    with warnings.catch_warnings(record=True) as caught, ctx:
        warnings.simplefilter("always", RuntimeWarning)
        if fast:
            fast_migrate._ACTIVE.in_executor_migrate = True
            try:
                for migration in migrations:
                    if "apps" not in state.__dict__:
                        _ = state.apps
                    state = migration.apply(state, editor, collect_sql=collect_sql)
            finally:
                fast_migrate._ACTIVE.in_executor_migrate = prev_in_executor
        else:
            with fast_migrate.fast_migrate_disabled():
                for migration in migrations:
                    if "apps" not in state.__dict__:
                        _ = state.apps
                    state = migration.apply(state, editor, collect_sql=collect_sql)

    state.clear_delayed_apps_cache()
    runtime_warnings = [str(w.message) for w in caught]
    return state, editor.events, editor.collected_sql, render_calls, runtime_warnings


class _CustomAddIndex(AddIndex):
    """Unknown subclass that must bypass scoped reload and take stock Django."""


class FastMigrateLifecycleTest(unittest.TestCase):
    def tearDown(self) -> None:
        if not fast_migrate.is_installed():
            fast_migrate.install_fast_migrate()

    def test_installed_by_app_ready_and_idempotent(self) -> None:
        self.assertTrue(fast_migrate.is_installed())
        self.assertTrue(fast_migrate.install_fast_migrate())
        self.assertTrue(fast_migrate.is_installed())

    def test_env_kill_switch_and_uninstall_restore_stock_methods(self) -> None:
        fast_migrate.uninstall_fast_migrate()
        self.assertFalse(fast_migrate.is_installed())
        stock_apply = Migration.apply
        stock_find = ProjectState._find_reload_model
        stock_migrate = MigrationExecutor.migrate

        for disabled in ("0", "false", "OFF", "no"):
            with mock.patch.dict(os.environ, {fast_migrate.ENV_VAR: disabled}):
                self.assertFalse(fast_migrate.is_enabled())
                self.assertFalse(fast_migrate.install_fast_migrate())
                self.assertIs(Migration.apply, stock_apply)

        self.assertTrue(fast_migrate.install_fast_migrate())
        self.assertIsNot(Migration.apply, stock_apply)
        self.assertIsNot(ProjectState._find_reload_model, stock_find)
        self.assertIsNot(MigrationExecutor.migrate, stock_migrate)

        fast_migrate.uninstall_fast_migrate()
        self.assertIs(Migration.apply, stock_apply)
        self.assertIs(ProjectState._find_reload_model, stock_find)
        self.assertIs(MigrationExecutor.migrate, stock_migrate)

    def test_env_kill_switch_bypasses_installed_hooks_at_runtime(self) -> None:
        migration = _make_migration(
            "tapp",
            "0001_initial",
            [
                CreateModel("Hub", [("id", models.BigAutoField(primary_key=True))]),
                CreateModel(
                    "Leaf",
                    [
                        ("id", models.BigAutoField(primary_key=True)),
                        (
                            "hub",
                            models.ForeignKey("tapp.Hub", on_delete=models.CASCADE),
                        ),
                    ],
                ),
            ],
        )
        with mock.patch.dict(os.environ, {fast_migrate.ENV_VAR: "0"}):
            state, _, _, _, _ = _run_plan([migration], fast=True)
        self.assertFalse(state.is_delayed)

    def test_unsupported_django_version_and_missing_attrs_fail_open(self) -> None:
        fast_migrate.uninstall_fast_migrate()
        stock_apply = Migration.apply

        with (
            mock.patch.object(django, "VERSION", (5, 2, 0, "final", 0)),
            self.assertLogs(fast_migrate.logger.name, level="WARNING") as logs,
        ):
            self.assertFalse(fast_migrate.install_fast_migrate())
        self.assertFalse(fast_migrate.is_installed())
        self.assertIs(Migration.apply, stock_apply)
        self.assertTrue(any("fast_migrate skipped" in msg for msg in logs.output))

        with (
            mock.patch.object(
                fast_migrate, "_is_compatible_django", return_value=False
            ),
            self.assertLogs(fast_migrate.logger.name, level="WARNING"),
        ):
            self.assertFalse(fast_migrate.install_fast_migrate())
        self.assertIs(Migration.apply, stock_apply)

    def test_fast_migrate_disabled_context_restores_after_exception(self) -> None:
        with self.assertRaises(RuntimeError):
            with fast_migrate.fast_migrate_disabled():
                self.assertTrue(getattr(fast_migrate._ACTIVE, "disabled", False))
                raise RuntimeError("boom")
        self.assertFalse(getattr(fast_migrate._ACTIVE, "disabled", False))


class FastMigrateCorrectnessTest(unittest.TestCase):
    def setUp(self) -> None:
        fast_migrate.install_fast_migrate()

    def test_single_model_ops_avoid_sibling_rerenders_with_exact_parity(self) -> None:
        create_ops: list[Any] = [
            CreateModel(
                "Hub",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("code", models.CharField(max_length=32, unique=True)),
                ],
            )
        ]
        for idx in range(15):
            create_ops.append(
                CreateModel(
                    f"Sibling{idx}",
                    [
                        ("id", models.BigAutoField(primary_key=True)),
                        (
                            "hub",
                            models.ForeignKey("tapp.Hub", on_delete=models.CASCADE),
                        ),
                        ("label", models.CharField(max_length=64)),
                    ],
                )
            )

        mutate_ops: list[Any] = [
            AddField("Sibling0", "notes", models.TextField(blank=True, default="")),
            AddField(
                "Sibling0",
                "backup_hub",
                models.ForeignKey(
                    "tapp.Hub", null=True, on_delete=models.SET_NULL, related_name="+"
                ),
            ),
            AlterField(
                "Sibling0", "label", models.CharField(max_length=128, db_index=True)
            ),
            AddIndex("Sibling0", models.Index(fields=["label"], name="sib0_label_idx")),
            RenameIndex(
                "Sibling0", old_name="sib0_label_idx", new_name="sib0_label_v2_idx"
            ),
            RemoveIndex("Sibling0", name="sib0_label_v2_idx"),
            AddConstraint(
                "Sibling0",
                models.UniqueConstraint(
                    fields=["hub", "label"], name="sib0_hub_label_uniq"
                ),
            ),
            RemoveConstraint("Sibling0", name="sib0_hub_label_uniq"),
            AlterUniqueTogether("Sibling0", {("hub", "label")}),
            AlterUniqueTogether("Sibling0", set()),
            AlterModelTableComment("Sibling0", "Sibling table"),
            AlterModelOptions("Sibling0", {"ordering": ["label"]}),
            AlterModelManagers("Sibling0", [("objects", models.Manager())]),
            RemoveField("Sibling0", "notes"),
        ]

        plan = [
            _make_migration("tapp", "0001_initial", create_ops),
            _make_migration("tapp", "0002_mutations", mutate_ops),
        ]

        stock_state, stock_events, _, stock_renders, stock_warns = _run_plan(
            plan, fast=False
        )
        fast_state, fast_events, _, fast_renders, fast_warns = _run_plan(
            plan, fast=True
        )

        self.assertEqual(fast_warns, [])
        self.assertEqual(stock_warns, [])
        self.assertEqual(fast_events, stock_events)
        self.assertEqual(fast_state, stock_state)
        self.assertEqual(
            _snapshot_apps(fast_state.apps), _snapshot_apps(stock_state.apps)
        )
        # Stock re-renders all 16 models on every op (>350 renders); fast renders ~1 per op (<45).
        self.assertLess(fast_renders * 5, stock_renders)

    def test_run_python_sees_exact_reverse_relations_after_delayed_ops(self) -> None:
        observed_stock: list[dict[str, Any]] = []
        observed_fast: list[dict[str, Any]] = []

        def make_plan(bucket: list[dict[str, Any]]) -> list[Migration]:
            def _inspect(apps: Any, schema_editor: Any) -> None:
                hub = apps.get_model("tapp", "Hub")
                child = apps.get_model("tapp", "Child")
                bucket.append(
                    {
                        "snapshot": _snapshot_apps(apps),
                        "accessor_matches_child": hasattr(hub, "children_custom")
                        and hub.children_custom.rel.related_model is child,
                    }
                )

            return [
                _make_migration(
                    "tapp",
                    "0001_initial",
                    [
                        CreateModel(
                            "Hub", [("id", models.BigAutoField(primary_key=True))]
                        ),
                        CreateModel(
                            "Child",
                            [
                                ("id", models.BigAutoField(primary_key=True)),
                                (
                                    "hub",
                                    models.ForeignKey(
                                        "tapp.Hub",
                                        on_delete=models.CASCADE,
                                        related_name="children_custom",
                                    ),
                                ),
                            ],
                        ),
                        AddField(
                            "Child",
                            "extra_hub",
                            models.ForeignKey(
                                "tapp.Hub",
                                null=True,
                                on_delete=models.SET_NULL,
                                related_name="extra_children",
                            ),
                        ),
                        RemoveField("Child", "extra_hub"),
                        RunPython(_inspect),
                    ],
                )
            ]

        stock_state, stock_events, _, _, _ = _run_plan(
            make_plan(observed_stock), fast=False
        )
        fast_state, fast_events, _, _, _ = _run_plan(
            make_plan(observed_fast), fast=True
        )

        self.assertEqual(fast_events, stock_events)
        self.assertEqual(fast_state, stock_state)
        self.assertEqual(observed_fast, observed_stock)
        self.assertTrue(observed_fast[0]["accessor_matches_child"])

    def test_complex_operations_flush_and_match_stock_django(self) -> None:
        """Exercise self-FK, M2M, proxy, concrete inheritance, PK/to_field alter,
        RenameModel, AlterModelTable, RenameField, DeleteModel, RunSQL,
        SeparateDatabaseAndState, and custom Operation subclasses."""

        def _noop_python(apps: Any, schema_editor: Any) -> None:
            _ = _snapshot_apps(apps)

        plan = [
            _make_migration(
                "tapp",
                "0001_core",
                [
                    CreateModel(
                        "Parent",
                        [
                            ("id", models.BigAutoField(primary_key=True)),
                            ("code", models.CharField(max_length=32, unique=True)),
                            (
                                "parent",
                                models.ForeignKey(
                                    "self", null=True, on_delete=models.SET_NULL
                                ),
                            ),
                        ],
                    ),
                    CreateModel(
                        "Tag",
                        [
                            ("id", models.BigAutoField(primary_key=True)),
                            ("name", models.CharField(max_length=32)),
                        ],
                    ),
                    CreateModel(
                        "Child",
                        [
                            ("id", models.BigAutoField(primary_key=True)),
                            (
                                "parent_code",
                                models.ForeignKey(
                                    "tapp.Parent",
                                    to_field="code",
                                    on_delete=models.CASCADE,
                                ),
                            ),
                            ("tags", models.ManyToManyField("tapp.Tag")),
                        ],
                    ),
                    # Adding index/field on a model with M2M must not emit RuntimeWarning.
                    AddField(
                        "Child", "title", models.CharField(max_length=64, default="")
                    ),
                    AddIndex(
                        "Child", models.Index(fields=["title"], name="child_title_idx")
                    ),
                ],
            ),
            _make_migration(
                "tapp",
                "0002_inheritance_and_renames",
                [
                    CreateModel(
                        "ParentProxy",
                        fields=[],
                        options={"proxy": True},
                        bases=("tapp.parent",),
                    ),
                    CreateModel(
                        "ConcreteSub",
                        fields=[
                            (
                                "parent_ptr",
                                models.OneToOneField(
                                    auto_created=True,
                                    on_delete=models.CASCADE,
                                    parent_link=True,
                                    primary_key=True,
                                    serialize=False,
                                    to="tapp.parent",
                                ),
                            ),
                            ("sub_flag", models.BooleanField(default=False)),
                        ],
                        bases=("tapp.parent",),
                    ),
                    # Altering a model that now has a proxy + concrete subclass must flush.
                    AddField(
                        "Parent", "note", models.CharField(max_length=64, default="")
                    ),
                    # Altering a unique to_field referenced by Child.parent_code must flush.
                    AlterField(
                        "Parent", "code", models.CharField(max_length=64, unique=True)
                    ),
                    AlterModelTable("Tag", "custom_tag_table"),
                    RenameField("Parent", old_name="code", new_name="slug"),
                    RenameModel(old_name="Tag", new_name="Label"),
                    RunSQL("SELECT 1;"),
                    RunSQL(
                        "SELECT 2;",
                        state_operations=[
                            AddIndex(
                                "Label",
                                models.Index(fields=["name"], name="label_name_idx"),
                            )
                        ],
                    ),
                    SeparateDatabaseAndState(
                        database_operations=[RunSQL("SELECT 2;")],
                        state_operations=[
                            AddField(
                                "Label",
                                "color",
                                models.CharField(max_length=16, default="blue"),
                            )
                        ],
                    ),
                    _CustomAddIndex(
                        "Label",
                        models.Index(fields=["color"], name="label_color_idx"),
                    ),
                    RunPython(_noop_python),
                    DeleteModel("ParentProxy"),
                    DeleteModel("ConcreteSub"),
                ],
            ),
        ]

        stock_state, stock_events, _, _, stock_warns = _run_plan(plan, fast=False)
        fast_state, fast_events, _, _, fast_warns = _run_plan(plan, fast=True)

        self.assertEqual(fast_warns, [])
        self.assertEqual(stock_warns, [])
        self.assertEqual(fast_events, stock_events)
        self.assertEqual(fast_state, stock_state)
        self.assertEqual(
            _snapshot_apps(fast_state.apps), _snapshot_apps(stock_state.apps)
        )

    def test_stateless_run_sql_preserves_delayed_state_without_full_flush(self) -> None:
        migration = _make_migration(
            "tapp",
            "0001_sql",
            [
                CreateModel("Item", [("id", models.BigAutoField(primary_key=True))]),
                AddField("Item", "name", models.CharField(max_length=32, default="")),
                RunSQL("SELECT 1;"),
                AddIndex("Item", models.Index(fields=["name"], name="item_name_idx")),
            ],
        )
        state = ProjectState()
        _ = state.apps
        editor = _RecordingSchemaEditor()
        prev_in_executor = getattr(fast_migrate._ACTIVE, "in_executor_migrate", False)
        fast_migrate._ACTIVE.in_executor_migrate = True
        try:
            with mock.patch.object(
                ProjectState,
                "clear_delayed_apps_cache",
                wraps=state.clear_delayed_apps_cache,
            ) as clear_spy:
                migration.apply(state, editor)
        finally:
            fast_migrate._ACTIVE.in_executor_migrate = prev_in_executor
        clear_spy.assert_not_called()

    def test_direct_migration_apply_flushes_for_subsequent_unapply(self) -> None:
        """Direct Migration.apply() callers outside MigrationExecutor.migrate()
        must receive a clean, non-delayed ProjectState (including on errors)."""
        base = ProjectState()
        base.add_model(
            ModelState("tapp", "Hub", [("id", models.BigAutoField(primary_key=True))])
        )
        base.add_model(
            ModelState(
                "tapp",
                "Leaf",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("hub", models.ForeignKey("tapp.Hub", on_delete=models.CASCADE)),
                ],
            )
        )
        _ = base.apps

        mig = _make_migration(
            "tapp",
            "0002_direct_apply",
            [
                AddField(
                    "Leaf",
                    "extra_hub",
                    models.ForeignKey(
                        "tapp.Hub",
                        null=True,
                        on_delete=models.SET_NULL,
                        related_name="extra_leaves",
                    ),
                ),
                AddIndex("Leaf", models.Index(fields=["extra_hub"], name="leaf_xhub")),
            ],
        )
        after = mig.apply(base.clone(), _RecordingSchemaEditor())
        self.assertFalse(after.is_delayed)
        self.assertNotIn("apps", after.__dict__)
        # Immediately calling unapply() against the same base state works cleanly.
        reverted = mig.unapply(base.clone(), _RecordingSchemaEditor())
        self.assertNotIn("extra_hub", reverted.models["tapp", "leaf"].fields)

        # Even if a later operation raises mid-migration, direct apply flushes.
        def _boom(apps: Any, se: Any) -> None:
            raise RuntimeError("mid-migration failure")

        failing = _make_migration(
            "tapp",
            "0003_failing",
            [
                AddField("Leaf", "flag", models.BooleanField(default=False)),
                RunPython(_boom),
            ],
        )
        err_state = base.clone()
        with self.assertRaises(RuntimeError):
            failing.apply(err_state, _RecordingSchemaEditor())
        self.assertFalse(err_state.is_delayed)

    def test_explicit_through_m2m_falls_back_without_stale_m2m_field_name(self) -> None:
        """Scoped ops on a model with an explicit through= M2M must fall back so
        m2m_field_name() never goes stale before a flush."""
        setup = _make_migration(
            "tapp",
            "0001_explicit_through",
            [
                CreateModel("Article", [("id", models.BigAutoField(primary_key=True))]),
                CreateModel("Tag", [("id", models.BigAutoField(primary_key=True))]),
                CreateModel(
                    "Membership",
                    [
                        ("id", models.BigAutoField(primary_key=True)),
                        (
                            "article",
                            models.ForeignKey("tapp.Article", on_delete=models.CASCADE),
                        ),
                        (
                            "tag",
                            models.ForeignKey("tapp.Tag", on_delete=models.CASCADE),
                        ),
                    ],
                ),
                AddField(
                    "Article",
                    "tags",
                    models.ManyToManyField("tapp.Tag", through="tapp.Membership"),
                ),
            ],
        )
        mutate = _make_migration(
            "tapp",
            "0002_article_title",
            [AddField("Article", "title", models.CharField(max_length=64, default=""))],
        )

        # Inspect state.apps immediately inside executor context (before final flush).
        prev_in_executor = getattr(fast_migrate._ACTIVE, "in_executor_migrate", False)
        fast_migrate._ACTIVE.in_executor_migrate = True
        try:
            fast_state = ProjectState()
            _ = fast_state.apps
            fast_state = setup.apply(fast_state, _RecordingSchemaEditor())
            fast_state = mutate.apply(fast_state, _RecordingSchemaEditor())
            fast_m2m_name = (
                fast_state.apps.get_model("tapp", "Article")
                ._meta.get_field("tags")
                .m2m_field_name()
            )
        finally:
            fast_migrate._ACTIVE.in_executor_migrate = prev_in_executor

        with fast_migrate.fast_migrate_disabled():
            stock_state = ProjectState()
            _ = stock_state.apps
            stock_state = setup.apply(stock_state, _RecordingSchemaEditor())
            stock_state = mutate.apply(stock_state, _RecordingSchemaEditor())
            stock_m2m_name = (
                stock_state.apps.get_model("tapp", "Article")
                ._meta.get_field("tags")
                .m2m_field_name()
            )

        self.assertEqual(fast_m2m_name, "article")
        self.assertEqual(fast_m2m_name, stock_m2m_name)

    def test_collect_sql_matches_stock_django_exactly(self) -> None:
        plan = [
            _make_migration(
                "tapp",
                "0001_sql_collect",
                [
                    CreateModel(
                        "Item", [("id", models.BigAutoField(primary_key=True))]
                    ),
                    AlterModelOptions("Item", {"ordering": ["id"]}),
                    RunPython(lambda apps, se: None),
                    AddField(
                        "Item", "name", models.CharField(max_length=32, default="")
                    ),
                ],
            )
        ]
        stock_state, stock_events, stock_sql, _, _ = _run_plan(
            plan, fast=False, collect_sql=True
        )
        fast_state, fast_events, fast_sql, _, _ = _run_plan(
            plan, fast=True, collect_sql=True
        )
        self.assertEqual(fast_sql, stock_sql)
        self.assertEqual(fast_events, stock_events)
        self.assertEqual(fast_state, stock_state)

    def test_unapply_and_direct_project_state_keep_stock_behavior(self) -> None:
        state = ProjectState()
        state.add_model(
            ModelState("tapp", "Hub", [("id", models.BigAutoField(primary_key=True))])
        )
        state.add_model(
            ModelState(
                "tapp",
                "Leaf",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("hub", models.ForeignKey("tapp.Hub", on_delete=models.CASCADE)),
                ],
            )
        )
        _ = state.apps

        # Outside Migration.apply, _find_reload_model delegates straight to stock Django.
        related = state._find_reload_model("tapp", "leaf", delay=True)
        self.assertIn(("tapp", "hub"), related)
        self.assertIn(("tapp", "leaf"), related)

        # Migration.unapply is not hooked and runs stock Django cleanly.
        mig = _make_migration(
            "tapp",
            "0002_add_flag",
            [AddField("Leaf", "flag", models.BooleanField(default=False))],
        )
        editor = _RecordingSchemaEditor()
        state_after = mig.apply(state.clone(), editor)
        state_after.clear_delayed_apps_cache()
        reverted = mig.unapply(state.clone(), _RecordingSchemaEditor())
        self.assertNotIn("flag", reverted.models["tapp", "leaf"].fields)

    def test_executor_migrate_clears_delayed_apps_cache_on_return(self) -> None:
        executor = MigrationExecutor.__new__(MigrationExecutor)
        delayed_state = ProjectState()
        delayed_state.add_model(
            ModelState("tapp", "Item", [("id", models.BigAutoField(primary_key=True))])
        )
        _ = delayed_state.apps
        delayed_state.is_delayed = True

        with mock.patch.object(
            fast_migrate._HOOKS, "orig_executor_migrate", return_value=delayed_state
        ):
            returned = executor.migrate(targets=[])

        self.assertIs(returned, delayed_state)
        self.assertFalse(returned.is_delayed)
        self.assertNotIn("apps", returned.__dict__)
        self.assertFalse(getattr(fast_migrate._ACTIVE, "in_executor_migrate", False))

    def test_executor_migrate_flushes_passed_state_on_exception(self) -> None:
        executor = MigrationExecutor.__new__(MigrationExecutor)
        passed_state = ProjectState()
        passed_state.add_model(
            ModelState("tapp", "Item", [("id", models.BigAutoField(primary_key=True))])
        )
        _ = passed_state.apps
        passed_state.is_delayed = True

        with (
            mock.patch.object(
                fast_migrate._HOOKS,
                "orig_executor_migrate",
                side_effect=RuntimeError("migrate error"),
            ),
            self.assertRaises(RuntimeError),
        ):
            executor.migrate(targets=[], state=passed_state)

        self.assertFalse(passed_state.is_delayed)
        self.assertNotIn("apps", passed_state.__dict__)
        self.assertFalse(getattr(fast_migrate._ACTIVE, "in_executor_migrate", False))

    def test_real_futureagi_migration_slice_parity_and_render_reduction(self) -> None:
        """Replay a multi-app slice of real repo migrations and verify exact parity."""
        loader = MigrationLoader(None, ignore_no_migrations=True)
        # Pick the core dependency trunk plus early tracer/model_hub migrations
        # (fast enough for unit CI while exercising real FK hubs, indexes,
        # constraints, renames, and RunPython boundaries).
        target_nodes = [
            node
            for node in (
                ("accounts", "0040_alter_organization_options"),
                ("tracer", "0030_alter_project_options"),
            )
            if node in loader.graph.nodes
        ]
        if not target_nodes:
            # Fallback to the first 120 migrations in topological order.
            seen: set[tuple[str, str]] = set()
            ordered_nodes: list[tuple[str, str]] = []
            for leaf in sorted(loader.graph.leaf_nodes()):
                for node in loader.graph.forwards_plan(leaf):
                    if node not in seen:
                        seen.add(node)
                        ordered_nodes.append(node)
            selected_nodes = ordered_nodes[:120]
        else:
            seen = set()
            selected_nodes = []
            for target in target_nodes:
                for node in loader.graph.forwards_plan(target):
                    if node not in seen:
                        seen.add(node)
                        selected_nodes.append(node)

        self.assertGreaterEqual(len(selected_nodes), 50)

        def _build_plan(rp_snapshots: list[int]) -> list[Migration]:
            migs: list[Migration] = []
            for node in selected_nodes:
                orig = loader.get_migration(*node)
                ops = [
                    RunPython(
                        lambda apps, se, _b=rp_snapshots: _b.append(
                            len(apps.get_models())
                        )
                    )
                    if isinstance(op, RunPython)
                    else op
                    for op in orig.operations
                ]
                copy_mig = Migration(orig.name, orig.app_label)
                copy_mig.operations = ops
                copy_mig.dependencies = orig.dependencies
                copy_mig.atomic = orig.atomic
                migs.append(copy_mig)
            return migs

        stock_rp: list[int] = []
        fast_rp: list[int] = []

        stock_state, stock_events, _, stock_renders, stock_warns = _run_plan(
            _build_plan(stock_rp), fast=False
        )
        fast_state, fast_events, _, fast_renders, fast_warns = _run_plan(
            _build_plan(fast_rp), fast=True
        )

        self.assertEqual(fast_warns, [])
        self.assertEqual(stock_warns, [])
        self.assertEqual(fast_rp, stock_rp)
        self.assertEqual(fast_events, stock_events)
        self.assertEqual(
            _canonical_project_state(fast_state),
            _canonical_project_state(stock_state),
        )
        self.assertEqual(
            _snapshot_apps(fast_state.apps), _snapshot_apps(stock_state.apps)
        )
        self.assertLess(fast_renders * 5, stock_renders)
