"""Real Django MigrationLoader/ProjectState checks, collected by backend pytest.

Fixture tests use an isolated app registry and no database. The OSS production
registry cross-check runs in a fresh process (test.py deliberately enables EE).
Run this module with unittest in a private Django-only venv for local fixtures;
the production registry case requires the complete locked backend environment.
"""

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from django.db import migrations, models
from django.db.migrations.loader import MigrationLoader
from django.test import override_settings

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "safety_gate_django", ROOT / "scripts/check_update_safety.py"
)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)
REGISTRY = {
    "schema_version": 1,
    "tables": [
        {
            "database": "postgres",
            "table": "hot_events",
            "reason": "One row per observation",
            "source": "fixture",
        }
    ],
}
INITIAL = """from django.db import migrations, models
class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [migrations.CreateModel(name="Event", fields=[
        ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
        ("value", models.CharField(max_length=20, null=True)),
    ], options={"db_table": "hot_events"}), migrations.CreateModel(name="ColdEvent", fields=[
        ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
    ], options={"db_table": "cold_events"})]
"""
SECOND = """from django.db import migrations

def forward(apps, schema_editor):
    Event = apps.get_model("fixed_label", "Event")
    Event.objects.all().update(value="filled")

def cold_seed(apps, schema_editor):
    from product.defaults import DEFAULT_VALUE
    Cold = apps.get_model("fixed_label", "ColdEvent")
    Cold.objects.update(value=DEFAULT_VALUE)

def hidden_backfill(apps, schema_editor):
    from product.backfill import run
    run(apps, schema_editor)

class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0001_initial")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
"""


def reviewed(risks):
    return {
        "schema_version": 1,
        "risk_classes": sorted({r["risk_class"] for r in risks}),
        "tables": sorted({r.get("table", "postgres:hot_events") for r in risks}),
        "mitigation": "Nullable expansion followed by 500-row batched cursor backfill; a separate index migration.",
        "review": "https://github.com/future-agi/future-agi/pull/123#discussion_r456",
        "reviewer": "fixture-reviewer",
        "large_volume_rehearsal": True,
    }


def hot_parent_lock(operation, via):
    # The row a new FK constraint referencing hot_events must produce.
    return {
        "table": "postgres:hot_events",
        "risk_class": "constraint",
        "operation": operation,
        "lock": "SHARE ROW EXCLUSIVE",
        "via": via,
    }


class TestLoaderFixtures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from django.apps import apps
        from django.conf import settings

        if not settings.configured:
            settings.configure(
                INSTALLED_APPS=[],
                SECRET_KEY="fixture",
                DEFAULT_AUTO_FIELD="django.db.models.AutoField",
                DATABASES={
                    "default": {
                        "ENGINE": "django.db.backends.sqlite3",
                        "NAME": ":memory:",
                    }
                },
            )
        if not apps.ready:
            import django

            django.setup()
        cls.directory = tempfile.TemporaryDirectory(prefix="update-safety-gate-")
        cls.root = Path(cls.directory.name)
        cls.package = cls.root / "update_gate_fixture"
        (cls.package / "migrations").mkdir(parents=True)
        (cls.package / "__init__.py").write_text("")
        (cls.package / "apps.py").write_text(
            'from django.apps import AppConfig\nclass FixtureConfig(AppConfig):\n    name="update_gate_fixture"\n    label="fixed_label"\n'
        )
        (cls.package / "models.py").write_text(
            'from django.db import models\nclass Event(models.Model):\n    value=models.CharField(max_length=20,null=True)\n    class Meta:\n        db_table="hot_events"\nclass ColdEvent(models.Model):\n    class Meta:\n        db_table="cold_events"\n'
        )
        (cls.package / "migrations/__init__.py").write_text("")
        (cls.package / "migrations/0001_initial.py").write_text(INITIAL)
        (cls.package / "migrations/0002_backfill.py").write_text(SECOND)
        sys.path.insert(0, str(cls.root))

    @classmethod
    def tearDownClass(cls):
        sys.path.remove(str(cls.root))
        for key in list(sys.modules):
            if key == "update_gate_fixture" or key.startswith("update_gate_fixture."):
                del sys.modules[key]
        cls.directory.cleanup()

    def setUp(self):
        self.override = override_settings(
            INSTALLED_APPS=["update_gate_fixture.apps.FixtureConfig"],
            MIGRATION_MODULES={},
            BASE_DIR=self.root,
        )
        self.override.enable()
        self.loader = MigrationLoader(None, replace_migrations=False)
        self.state = self.loader.project_state([("fixed_label", "0001_initial")])
        self.mapping = {
            "schema_version": 1,
            "apps": [
                {
                    "label": "fixed_label",
                    "module": "update_gate_fixture",
                    "source_root": "update_gate_fixture",
                    "condition": "always",
                    "migrations": True,
                }
            ],
        }
        self.addCleanup(self.override.disable)

    def risks(self, operation):
        return gate.operation_risks(operation, "fixed_label", self.state, REGISTRY)

    def test_real_layout_with_explicit_label_passes(self):
        from django.apps import apps
        from django.conf import settings

        gate.check_migration_layout(apps, self.loader, settings, self.mapping)

    def test_registry_model_table_cross_check_passes_and_rejects_typo(self):
        from django.apps import apps

        registry = copy.deepcopy(REGISTRY)
        registry["tables"][0].update(app_label="fixed_label", model="Event")
        gate.check_registry_models(apps, registry, self.mapping)
        registry["tables"][0]["table"] = "wrong_table"
        with self.assertRaisesRegex(gate.GateError, "table differs from registry"):
            gate.check_registry_models(apps, registry, self.mapping)

    def test_conditional_source_presence_uses_app_root_not_settings_base_dir(self):
        from django.apps import apps
        from django.conf import settings

        self.mapping["apps"][0]["condition"] = "if_present"
        with override_settings(BASE_DIR=self.root / "misleading_tfc"):
            gate.check_migration_layout(apps, self.loader, settings, self.mapping)

    EE_PATH = "futureagi/ee_only/migrations/0001_initial.py"

    def ee_mapping(self):
        # An EE-only app this OSS fixture registry does not install.
        mapping = copy.deepcopy(self.mapping)
        mapping["apps"].append(
            {
                "label": "ee_only",
                "module": "ee_only",
                "source_root": "ee_only",
                "condition": "unsupported_ee",
                "migrations": True,
            }
        )
        return mapping

    def test_uninstalled_ee_only_migration_is_deferred_never_skipped(self):
        deferred = []
        self.assertEqual(
            gate.lint_migrations(
                self.loader,
                [self.EE_PATH],
                self.root,
                REGISTRY,
                self.ee_mapping(),
                deferred=deferred,
            ),
            [],
        )
        self.assertEqual(deferred, [self.EE_PATH])
        # Without a list for the EE pass the path is refused, not dropped.
        with self.assertRaisesRegex(
            gate.GateError, "not in the active OSS MigrationLoader"
        ):
            gate.lint_migrations(
                self.loader, [self.EE_PATH], self.root, REGISTRY, self.ee_mapping()
            )
        # The EE pass itself never defers.
        deferred = []
        with self.assertRaisesRegex(
            gate.GateError, "not in the active EE MigrationLoader"
        ):
            gate.lint_migrations(
                self.loader,
                [self.EE_PATH],
                self.root,
                REGISTRY,
                self.ee_mapping(),
                inventory="ee",
                deferred=deferred,
            )
        self.assertEqual(deferred, [])

    def test_ee_only_app_is_refused_by_oss_layout_and_required_by_ee_layout(self):
        from django.apps import apps
        from django.conf import settings

        self.mapping["apps"][0]["condition"] = "unsupported_ee"
        with self.assertRaisesRegex(gate.GateError, "not a supported OSS app"):
            gate.check_migration_layout(apps, self.loader, settings, self.mapping)
        with override_settings(EE_LICENSE_KEY="update-safety-gate-not-a-license"):
            gate.check_migration_layout(
                apps, self.loader, settings, self.mapping, inventory="ee"
            )
        with override_settings(EE_LICENSE_KEY=""):
            with self.assertRaisesRegex(gate.GateError, "no EE license key"):
                gate.check_migration_layout(
                    apps, self.loader, settings, self.mapping, inventory="ee"
                )

    def test_ee_layout_refuses_a_shipped_ee_app_that_did_not_load(self):
        from django.apps import apps
        from django.conf import settings

        mapping = copy.deepcopy(self.mapping)
        # Its source directory exists, but EE settings did not install it.
        mapping["apps"].append(
            {
                "label": "ee_shipped",
                "module": "ee_shipped",
                "source_root": "update_gate_fixture/migrations",
                "condition": "unsupported_ee",
                "migrations": True,
            }
        )
        gate.check_migration_layout(apps, self.loader, settings, mapping)
        with override_settings(EE_LICENSE_KEY="update-safety-gate-not-a-license"):
            with self.assertRaisesRegex(
                gate.GateError, "EE pass: ee_shipped presence differs from source"
            ):
                gate.check_migration_layout(
                    apps, self.loader, settings, mapping, inventory="ee"
                )

    def test_ee_inventory_lints_a_loaded_ee_only_data_migration(self):
        self.mapping["apps"][0]["condition"] = "unsupported_ee"
        with self.assertRaisesRegex(gate.GateError, "reviewed declaration required"):
            gate.lint_migrations(
                self.loader,
                ["update_gate_fixture/migrations/0002_backfill.py"],
                self.root,
                REGISTRY,
                self.mapping,
                inventory="ee",
                deferred=[],
            )

    def test_registry_excuses_an_absent_ee_only_app_only_in_oss(self):
        from django.apps import apps

        registry = copy.deepcopy(REGISTRY)
        registry["tables"][0].update(app_label="ee_only", model="Event")
        gate.check_registry_models(apps, registry, self.ee_mapping())
        with self.assertRaisesRegex(gate.GateError, "no longer exists"):
            gate.check_registry_models(
                apps, registry, self.ee_mapping(), inventory="ee"
            )

    def test_django_gate_requires_the_ee_pass_to_lint_exactly_the_deferred(self):
        from unittest.mock import patch

        row = {
            "path": self.EE_PATH,
            "tables": ["postgres:ee_table"],
            "risk_classes": ["data_migration"],
            "large_volume_rehearsal": True,
        }
        cases = (
            ([], [self.EE_PATH], None),
            ([self.EE_PATH], [self.EE_PATH], None),
            ([self.EE_PATH], [], "EE loader pass linted"),
            ([self.EE_PATH], [self.EE_PATH, "other.py"], "EE loader pass linted"),
        )
        for paths, linted, error in cases:
            child = {
                "real_django_loader": True,
                "linted": linted,
                "requirements": [row],
            }
            # django_gate's own setup is a no-op here; undo its path/env edits.
            self.addCleanup(sys.path.remove, str(self.root / "futureagi"))
            with (
                self.subTest(paths=paths, linted=linted),
                patch.dict(os.environ),
                patch("django.setup"),
                patch.object(gate, "loader_child", return_value=child) as launch,
            ):
                mapping = self.ee_mapping()
                if error:
                    with self.assertRaisesRegex(gate.GateError, error):
                        gate.django_gate(self.root, paths, mapping, REGISTRY)
                else:
                    self.assertEqual(
                        gate.django_gate(self.root, paths, mapping, REGISTRY),
                        [row] if paths else [],
                    )
                if paths:
                    launch.assert_called_once_with(
                        self.root,
                        "ee",
                        paths,
                        self.ee_mapping(),
                        REGISTRY,
                        strict=True,
                        timeout=180,
                    )
                else:
                    launch.assert_not_called()

    def test_wrong_basename_label_fails(self):
        from django.apps import apps
        from django.conf import settings

        self.mapping["apps"][0]["label"] = "update_gate_fixture"
        with self.assertRaisesRegex(
            gate.GateError, "unknown label/module fixed_label.*migration-apps.json"
        ):
            gate.check_migration_layout(apps, self.loader, settings, self.mapping)

    def test_custom_migration_modules_fails(self):
        from django.apps import apps
        from django.conf import settings

        with override_settings(
            MIGRATION_MODULES={"fixed_label": "different.migrations"}
        ):
            with self.assertRaisesRegex(gate.GateError, "custom MIGRATION_MODULES"):
                gate.check_migration_layout(apps, self.loader, settings, self.mapping)

    def test_squashed_migration_fails(self):
        from django.apps import apps
        from django.conf import settings

        self.loader.disk_migrations[("fixed_label", "0002_backfill")].replaces = [
            ("fixed_label", "old")
        ]
        with self.assertRaisesRegex(gate.GateError, "squashed/replaces"):
            gate.check_migration_layout(apps, self.loader, settings, self.mapping)

    def test_type_change_fails_without_review(self):
        risks = self.risks(
            migrations.AlterField("event", "value", models.IntegerField(null=True))
        )
        self.assertEqual({r["risk_class"] for r in risks}, {"type_change"})
        with self.assertRaisesRegex(gate.GateError, "safe patterns"):
            gate.validate_declaration(None, risks, REGISTRY, "0003.py")

    def load_candidate(self, name, source):
        import importlib

        path = self.package / "migrations" / (name + ".py")
        path.write_text(source)
        importlib.invalidate_caches()
        self.addCleanup(path.unlink)
        self.addCleanup(sys.modules.pop, "update_gate_fixture.migrations." + name, None)
        return MigrationLoader(None, replace_migrations=False), path.relative_to(
            self.root
        ).as_posix()

    def foreign_key_state(self):
        state = self.state.clone()
        for operation in (
            migrations.CreateModel(
                "Parent",
                [
                    ("id", models.IntegerField(primary_key=True)),
                    ("code", models.CharField(max_length=32, unique=True)),
                ],
            ),
            migrations.AddField(
                "event",
                "parent",
                models.ForeignKey(
                    "fixed_label.Parent",
                    null=True,
                    db_index=False,
                    db_constraint=False,
                    on_delete=models.CASCADE,
                ),
            ),
        ):
            operation.state_forwards("fixed_label", state)
        return state

    def test_unmanaged_existing_table_alias_does_not_exempt_backfill(self):
        source = """from django.db import migrations, models

def forward(apps, schema_editor):
    apps.get_model("fixed_label", "ExistingEvent").objects.all().update(value="rewritten")

class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.CreateModel("ExistingEvent", [
        ("id", models.AutoField(primary_key=True)),
        ("value", models.CharField(max_length=20, null=True)),
    ], options={"db_table": "hot_events", "managed": False}),
    migrations.RunPython(forward, migrations.RunPython.noop)]
"""
        loader, relative = self.load_candidate("0003_existing_alias", source)
        with self.assertRaisesRegex(gate.GateError, "data_migration"):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)

    def test_same_type_foreign_key_retarget_still_requires_validation_scan(self):
        state = self.state.clone()
        for operation in (
            migrations.CreateModel(
                "Parent",
                [
                    ("id", models.IntegerField(primary_key=True)),
                    ("code", models.IntegerField(unique=True)),
                ],
            ),
            migrations.AddField(
                "event",
                "parent",
                models.ForeignKey(
                    "fixed_label.Parent",
                    null=True,
                    db_index=False,
                    db_constraint=True,
                    on_delete=models.CASCADE,
                ),
            ),
        ):
            operation.state_forwards("fixed_label", state)
        operation = migrations.AlterField(
            "event",
            "parent",
            models.ForeignKey(
                "fixed_label.Parent",
                to_field="code",
                null=True,
                db_index=False,
                db_constraint=True,
                on_delete=models.CASCADE,
            ),
        )
        self.assertIn(
            "constraint",
            {
                r["risk_class"]
                for r in gate.operation_risks(operation, "fixed_label", state, REGISTRY)
            },
        )

    def test_foreign_key_target_storage_type_change_requires_declaration(self):
        from django.db import connection
        from unittest.mock import patch

        state = self.foreign_key_state()
        operation = migrations.AlterField(
            "event",
            "parent",
            models.ForeignKey(
                "fixed_label.Parent",
                to_field="code",
                null=True,
                db_index=False,
                db_constraint=False,
                on_delete=models.CASCADE,
            ),
        )
        after = state.clone()
        operation.state_forwards("fixed_label", after)
        old = state.apps.get_model("fixed_label", "Event")._meta.get_field("parent")
        new = after.apps.get_model("fixed_label", "Event")._meta.get_field("parent")
        self.assertEqual(old.get_internal_type(), new.get_internal_type())
        self.assertNotEqual(old.db_type(connection), new.db_type(connection))
        with patch.object(
            connection,
            "cursor",
            side_effect=AssertionError("type inspection must not query the database"),
        ):
            risks = gate.operation_risks(operation, "fixed_label", state, REGISTRY)
        self.assertEqual(
            {r["risk_class"] for r in risks}, {"type_change", "constraint"}
        )
        with self.assertRaisesRegex(gate.GateError, "type_change.*hot_events"):
            gate.validate_declaration(None, risks, REGISTRY, "0003_fk_type.py")

    def test_loader_requires_review_when_existing_foreign_key_becomes_nullable(self):
        from django.db.backends.postgresql.base import DatabaseWrapper
        from unittest.mock import patch

        historical = """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.AddField("event", "parent", models.ForeignKey(
        "fixed_label.ColdEvent", db_index=False, on_delete=models.CASCADE))]
"""
        # This is an already-applied parent migration, not part of the new plan:
        # its AddField risk must not mask the new AlterField regression.
        self.load_candidate("0003_existing_fk", historical)
        source = """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0003_existing_fk")]
    operations = [migrations.AlterField("event", "parent", models.ForeignKey(
        "fixed_label.ColdEvent", null=True, db_index=False, on_delete=models.CASCADE))]
"""
        loader, relative = self.load_candidate("0004_nullable_fk", source)
        # Exercise the production classifier with an unconnected PostgreSQL
        # backend: no cached server version or SQL-composition stub is needed.
        backend = DatabaseWrapper(
            {"ENGINE": "django.db.backends.postgresql", "NAME": "fixture"}
        )
        with (
            patch("django.db.connection", backend),
            patch.object(
                backend,
                "cursor",
                side_effect=AssertionError(
                    "risk classification must not query PostgreSQL"
                ),
            ),
            patch.object(
                backend,
                "ensure_connection",
                side_effect=AssertionError("risk classification must not connect"),
            ),
        ):
            with self.assertRaisesRegex(gate.GateError, "constraint.*hot_events"):
                gate.lint_migrations(loader, [relative], self.root, REGISTRY)
            value = reviewed(
                [{"table": "postgres:hot_events", "risk_class": "constraint"}]
            )
            (self.root / relative).write_text(
                source + "\nUPDATE_SAFETY = " + repr(value) + "\n"
            )
            self.assertEqual(
                gate.lint_migrations(loader, [relative], self.root, REGISTRY),
                [
                    {
                        "path": relative,
                        "tables": ["postgres:hot_events"],
                        "risk_classes": ["constraint"],
                        "large_volume_rehearsal": True,
                    }
                ],
            )

    def test_postgresql_nullable_fk_alter_recreates_validating_constraint(self):
        from django.db.backends.postgresql.base import DatabaseWrapper
        from unittest.mock import patch

        backend = DatabaseWrapper(
            {"ENGINE": "django.db.backends.postgresql", "NAME": "fixture"}
        )
        backend.pg_version = 160000
        state = self.state.clone()
        migrations.AddField(
            "event",
            "parent",
            models.ForeignKey(
                "fixed_label.ColdEvent", db_index=False, on_delete=models.CASCADE
            ),
        ).state_forwards("fixed_label", state)
        operation = migrations.AlterField(
            "event",
            "parent",
            models.ForeignKey(
                "fixed_label.ColdEvent",
                null=True,
                db_index=False,
                on_delete=models.CASCADE,
            ),
        )
        after = state.clone()
        operation.state_forwards("fixed_label", after)
        old = state.apps.get_model("fixed_label", "Event")._meta.get_field("parent")
        model = after.apps.get_model("fixed_label", "Event")
        new = model._meta.get_field("parent")

        def compose_parameter_free_sql(sql, params):
            # psycopg 3's mogrify opens a cursor even for empty params. This
            # DDL has no interpolation: retain Django's SQL and stub only that
            # driver boundary, failing if the fixture ever needs adaptation.
            self.assertIn(params, ((), []))
            self.assertNotIn("%", sql)
            return sql

        with patch.object(
            backend,
            "cursor",
            side_effect=AssertionError("SQL collection must not contact PostgreSQL"),
        ):
            with patch.object(
                backend.ops, "compose_sql", side_effect=compose_parameter_free_sql
            ) as compose:
                with backend.schema_editor(collect_sql=True, atomic=False) as editor:
                    # Catalog names are a fixture; Django still emits all DDL.
                    with patch.object(
                        editor,
                        "_constraint_names",
                        return_value=["hot_events_parent_fk"],
                    ) as names:
                        editor.alter_field(model, old, new)
                    names.assert_called_once_with(
                        model, ["parent_id"], foreign_key=True
                    )
                compose.assert_called()
            sql = "\n".join(editor.collected_sql)
            self.assertIn("DROP CONSTRAINT", sql)
            self.assertIn("DROP NOT NULL", sql)
            self.assertIn("FOREIGN KEY", sql)
            self.assertIn('REFERENCES "cold_events"', sql)
            self.assertNotIn("NOT VALID", sql)
            # The production classifier must work without the composition stub.
            with patch("django.db.connection", backend):
                risks = gate.operation_risks(operation, "fixed_label", state, REGISTRY)
                self.assertEqual({r["risk_class"] for r in risks}, {"constraint"})
                with self.assertRaisesRegex(gate.GateError, "constraint.*hot_events"):
                    gate.validate_declaration(
                        None, risks, REGISTRY, "0004_nullable_fk.py"
                    )

    def test_existing_constrained_fk_schema_changes_require_review_but_metadata_does_not(
        self,
    ):
        from django.db import connection
        from unittest.mock import patch

        state = self.state.clone()
        original = {"null": False, "db_index": False, "on_delete": models.CASCADE}
        migrations.AddField(
            "event", "parent", models.ForeignKey("fixed_label.ColdEvent", **original)
        ).state_forwards("fixed_label", state)
        for change in (
            {"null": True},
            {"default": 1},
            {"db_default": 1},
            {"db_index": True},
            {"unique": True},
            {"db_column": "owner_id"},
        ):
            operation = migrations.AlterField(
                "event",
                "parent",
                models.ForeignKey("fixed_label.ColdEvent", **{**original, **change}),
            )
            with (
                self.subTest(change=change),
                patch.object(
                    connection,
                    "cursor",
                    side_effect=AssertionError(
                        "risk classification must not query the database"
                    ),
                ),
            ):
                risks = gate.operation_risks(operation, "fixed_label", state, REGISTRY)
                self.assertIn("constraint", {r["risk_class"] for r in risks})
                with self.assertRaisesRegex(gate.GateError, "hot_events"):
                    gate.validate_declaration(
                        None, risks, REGISTRY, "0004_fk_change.py"
                    )
        for change in (
            {"help_text": "Documentation only"},
            {"blank": True},
            {"related_name": "events"},
            {"on_delete": models.PROTECT},
            {"db_comment": "Column documentation"},
        ):
            operation = migrations.AlterField(
                "event",
                "parent",
                models.ForeignKey("fixed_label.ColdEvent", **{**original, **change}),
            )
            with self.subTest(metadata=change):
                self.assertEqual(
                    gate.operation_risks(operation, "fixed_label", state, REGISTRY), []
                )

    def test_small_target_pk_type_change_flags_high_volume_inbound_fk(self):
        state = self.foreign_key_state()
        operation = migrations.AlterField(
            "parent", "id", models.BigIntegerField(primary_key=True)
        )
        risks = gate.operation_risks(operation, "fixed_label", state, REGISTRY)
        self.assertEqual(
            {(r["table"], r["risk_class"]) for r in risks},
            {("postgres:hot_events", "type_change")},
        )

    def test_backend_type_resolution_errors_fail_closed(self):
        from unittest.mock import patch

        operation = migrations.AlterField(
            "event", "value", models.CharField(max_length=20, null=True)
        )
        with patch.object(
            models.CharField,
            "db_parameters",
            side_effect=ValueError("unresolvable custom type"),
        ):
            with self.assertRaisesRegex(
                gate.GateError, "cannot resolve historical backend column type"
            ):
                self.risks(operation)

    def test_foreign_key_same_storage_metadata_change_is_safe(self):
        state = self.foreign_key_state()
        operation = migrations.AlterField(
            "event",
            "parent",
            models.ForeignKey(
                "fixed_label.Parent",
                null=True,
                db_index=False,
                db_constraint=False,
                on_delete=models.CASCADE,
                help_text="Documentation only",
            ),
        )
        self.assertEqual(
            gate.operation_risks(operation, "fixed_label", state, REGISTRY), []
        )

    def test_loader_rejects_undeclared_fk_type_then_requires_reviewed_rehearsal(self):
        source = """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [
        migrations.CreateModel("Parent", [("id", models.IntegerField(primary_key=True)),
            ("code", models.CharField(max_length=32, unique=True))]),
        migrations.AddField("event", "parent", models.ForeignKey("fixed_label.Parent", null=True,
            db_index=False, db_constraint=False, on_delete=models.CASCADE)),
        migrations.AlterField("event", "parent", models.ForeignKey("fixed_label.Parent", to_field="code",
            null=True, db_index=False, db_constraint=False, on_delete=models.CASCADE))]
"""
        loader, relative = self.load_candidate("0003_fk_type", source)
        with self.assertRaisesRegex(gate.GateError, "type_change.*hot_events"):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)
        value = reviewed(
            [
                {"table": "postgres:hot_events", "risk_class": risk}
                for risk in ("type_change", "constraint")
            ]
        )
        (self.root / relative).write_text(
            source + "\nUPDATE_SAFETY = " + repr(value) + "\n"
        )
        rows = gate.lint_migrations(loader, [relative], self.root, REGISTRY)
        self.assertEqual(
            rows,
            [
                {
                    "path": relative,
                    "tables": ["postgres:hot_events"],
                    "risk_classes": ["constraint", "type_change"],
                    "large_volume_rehearsal": True,
                }
            ],
        )

    def test_not_null_and_index_scan_detected(self):
        operations = [
            migrations.AlterField("event", "value", models.CharField(max_length=20)),
            migrations.AddIndex(
                "event", models.Index(fields=["value"], name="hot_value")
            ),
            migrations.AddConstraint(
                "event", models.UniqueConstraint(fields=["value"], name="hot_unique")
            ),
        ]
        self.assertEqual(
            [{r["risk_class"] for r in self.risks(op)} for op in operations],
            [{"not_null"}, {"index"}, {"constraint"}],
        )

    def test_callable_and_volatile_db_default_detected(self):
        from django.db.models.functions import Now

        for field in (
            models.IntegerField(default=lambda: 1),
            models.DateTimeField(db_default=Now()),
        ):
            with self.subTest(field=field):
                self.assertIn(
                    "volatile_default",
                    {
                        r["risk_class"]
                        for r in self.risks(
                            migrations.AddField("event", "extra", field)
                        )
                    },
                )

    def test_nullable_and_constant_db_default_are_safe(self):
        for field in (
            models.CharField(max_length=20, null=True),
            models.IntegerField(db_default=0),
        ):
            with self.subTest(field=field):
                self.assertEqual(
                    self.risks(migrations.AddField("event", "extra", field)), []
                )

    def test_positive_integer_addfield_requires_backend_check_constraint_review(self):
        from django.db import connection
        from unittest.mock import patch

        for field_type in (
            models.PositiveSmallIntegerField,
            models.PositiveIntegerField,
            models.PositiveBigIntegerField,
        ):
            for options in ({"null": True}, {"db_default": 0}):
                operation = migrations.AddField(
                    "event", "positive_count", field_type(**options)
                )
                after = self.state.clone()
                operation.state_forwards("fixed_label", after)
                rendered = after.apps.get_model("fixed_label", "Event")._meta.get_field(
                    "positive_count"
                )
                self.assertTrue(rendered.db_parameters(connection)["check"])
                with (
                    self.subTest(field=field_type.__name__, options=options),
                    patch.object(
                        connection,
                        "cursor",
                        side_effect=AssertionError(
                            "constraint inspection must not query the database"
                        ),
                    ),
                ):
                    risks = self.risks(operation)
                    self.assertIn("constraint", {r["risk_class"] for r in risks})
                    with self.assertRaisesRegex(
                        gate.GateError, "constraint.*hot_events"
                    ):
                        gate.validate_declaration(
                            None, risks, REGISTRY, "0003_positive_count.py"
                        )

    def test_postgresql_backend_emits_the_nullable_positive_field_check_without_database_io(
        self,
    ):
        from django.db.backends.postgresql.base import DatabaseWrapper
        from unittest.mock import patch

        backend = DatabaseWrapper(
            {"ENGINE": "django.db.backends.postgresql", "NAME": "fixture"}
        )
        backend.pg_version = 160000
        operation = migrations.AddField(
            "event", "positive_count", models.PositiveIntegerField(null=True)
        )
        after = self.state.clone()
        operation.state_forwards("fixed_label", after)
        model = after.apps.get_model("fixed_label", "Event")
        field = model._meta.get_field("positive_count")
        with patch.object(
            backend,
            "cursor",
            side_effect=AssertionError("SQL collection must not contact PostgreSQL"),
        ):
            with backend.schema_editor(collect_sql=True, atomic=False) as editor:
                editor.add_field(model, field)
            self.assertTrue(
                any(
                    "CHECK" in sql and "positive_count" in sql and ">= 0" in sql
                    for sql in editor.collected_sql
                ),
                editor.collected_sql,
            )
            with patch("django.db.connection", backend):
                self.assertIn(
                    "constraint", {r["risk_class"] for r in self.risks(operation)}
                )

    def test_loader_requires_declaration_for_nullable_positive_integer_check(self):
        source = """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.AddField("event", "positive_count", models.PositiveIntegerField(null=True))]
"""
        loader, relative = self.load_candidate("0003_positive_check", source)
        with self.assertRaisesRegex(gate.GateError, "constraint.*hot_events"):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)
        (self.root / relative).write_text(
            source
            + "\nUPDATE_SAFETY = "
            + repr(
                reviewed([{"table": "postgres:hot_events", "risk_class": "constraint"}])
            )
            + "\n"
        )
        self.assertEqual(
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)[0][
                "risk_classes"
            ],
            ["constraint"],
        )

    def test_alterfield_backend_check_addition_requires_constraint_review(self):
        state = self.state.clone()
        migrations.AddField(
            "event", "count", models.IntegerField(null=True)
        ).state_forwards("fixed_label", state)
        operation = migrations.AlterField(
            "event", "count", models.PositiveIntegerField(null=True)
        )
        risks = gate.operation_risks(operation, "fixed_label", state, REGISTRY)
        self.assertIn("constraint", {r["risk_class"] for r in risks})

    def test_existing_positive_field_help_text_does_not_add_a_check(self):
        state = self.state.clone()
        migrations.AddField(
            "event", "count", models.PositiveIntegerField(null=True)
        ).state_forwards("fixed_label", state)
        self.assertEqual(
            gate.operation_risks(
                migrations.AlterField(
                    "event",
                    "count",
                    models.PositiveIntegerField(
                        null=True, help_text="Documentation only"
                    ),
                ),
                "fixed_label",
                state,
                REGISTRY,
            ),
            [],
        )

    def test_postgres_constraint_addition_and_validation_are_classified(self):
        from django.contrib.postgres.operations import (
            AddConstraintNotValid,
            ValidateConstraint,
        )

        constraint = models.CheckConstraint(
            condition=models.Q(value__isnull=False), name="hot_value_check"
        )
        for operation in (
            AddConstraintNotValid("event", constraint),
            ValidateConstraint("event", "hot_value_check"),
        ):
            with self.subTest(operation=operation):
                self.assertEqual(
                    {r["risk_class"] for r in self.risks(operation)}, {"constraint"}
                )

    def test_metadata_only_change_is_safe(self):
        self.assertEqual(
            self.risks(
                migrations.AlterField(
                    "event",
                    "value",
                    models.CharField(max_length=20, null=True, help_text="new docs"),
                )
            ),
            [],
        )

    def test_runpython_requires_review_without_claiming_inferred_tables(self):
        operation = self.loader.disk_migrations[
            ("fixed_label", "0002_backfill")
        ].operations[0]
        self.assertEqual(
            self.risks(operation),
            [{"risk_class": "data_migration", "operation": "RunPython"}],
        )
        gate.validate_declaration(
            reviewed(self.risks(operation)), self.risks(operation), REGISTRY, "0002.py"
        )

    def test_known_small_table_and_pure_utilities_still_require_review(self):
        import importlib

        module = importlib.import_module("update_gate_fixture.migrations.0002_backfill")
        self.assertEqual(
            self.risks(migrations.RunPython(module.cold_seed)),
            [{"risk_class": "data_migration", "operation": "RunPython"}],
        )
        self.assertEqual(
            self.risks(migrations.RunSQL("UPDATE cold_events SET value=1")),
            [{"risk_class": "data_migration", "operation": "RunSQL"}],
        )
        source = """from django.db import migrations
from django.utils import timezone
from django.utils.timezone import now as current
import uuid as identities

def forward(apps, schema_editor):
    Cold = apps.get_model("fixed_label", "ColdEvent")
    Cold.objects.count()
    timezone.now()
    current()
    identities.uuid4()
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
"""
        loader, relative = self.load_candidate("0003_pure_utilities", source)
        with self.assertRaisesRegex(gate.GateError, "data_migration"):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)

    def test_imported_hidden_database_helper_is_not_trusted(self):
        import importlib

        module = importlib.import_module("update_gate_fixture.migrations.0002_backfill")
        self.assertTrue(self.risks(migrations.RunPython(module.hidden_backfill)))

    def test_module_scope_imported_backfills_fail_with_real_loader(self):
        # The entrypoint's explicit model is small; only the imported module
        # writes hot_events. Cover both import syntaxes, aliases, and a chain.
        helper = self.package / "backfill.py"
        helper.write_text(
            'def run(apps, schema_editor):\n    Event = apps.get_model("fixed_label", "Event")\n    Event.objects.all().update(value=None)\n'
        )
        self.addCleanup(helper.unlink)
        self.addCleanup(sys.modules.pop, "update_gate_fixture.backfill", None)
        variants = [
            ("from update_gate_fixture import backfill", "backfill.run", ""),
            ("from update_gate_fixture import backfill as work", "work.run", ""),
            ("import update_gate_fixture.backfill as work", "work.run", ""),
            (
                "import update_gate_fixture.backfill",
                "update_gate_fixture.backfill.run",
                "",
            ),
            (
                "from update_gate_fixture import backfill",
                "bridge",
                "def bridge(apps, schema_editor):\n    backfill.run(apps, schema_editor)\n",
            ),
            (
                "import os as process",
                "bridge",
                "def bridge(apps, schema_editor):\n    process.system('python backfill.py')\n",
            ),
            (
                "from os import system as invoke",
                "bridge",
                "def bridge(apps, schema_editor):\n    invoke('python backfill.py')\n",
            ),
            (
                "from django.utils.module_loading import import_string",
                "bridge",
                "def bridge(apps, schema_editor):\n    import_string('update_gate_fixture.backfill.run')(apps, schema_editor)\n",
            ),
        ]
        for index, (imports, call, bridge) in enumerate(variants):
            with self.subTest(imports=imports, call=call):
                source = """from django.db import migrations
{imports}
{bridge}
def forward(apps, schema_editor):
    Cold = apps.get_model("fixed_label", "ColdEvent")
    Cold.objects.count()
    {call}(apps, schema_editor)
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
""".format(imports=imports, bridge=bridge, call=call)
                loader, relative = self.load_candidate(
                    "0003_hidden_" + str(index), source
                )
                operation = loader.disk_migrations[
                    ("fixed_label", Path(relative).stem)
                ].operations[0]
                risks = self.risks(operation)
                self.assertEqual(
                    risks, [{"risk_class": "data_migration", "operation": "RunPython"}]
                )
                with self.assertRaisesRegex(gate.GateError, "data_migration"):
                    gate.lint_migrations(loader, [relative], self.root, REGISTRY)
                (self.root / relative).write_text(
                    source + "\nUPDATE_SAFETY = " + repr(reviewed(risks)) + "\n"
                )
                rows = gate.lint_migrations(loader, [relative], self.root, REGISTRY)
                self.assertEqual(rows[0]["tables"], ["postgres:hot_events"])
                self.assertTrue(rows[0]["large_volume_rehearsal"])

    def test_callable_aliases_and_dynamic_factories_cannot_hide_backfills(self):
        helper = self.package / "backfill.py"
        helper.write_text(
            'def run(apps, schema_editor):\n    apps.get_model("fixed_label", "Event").objects.update(value="rewritten")\n'
        )
        self.addCleanup(helper.unlink)
        self.addCleanup(sys.modules.pop, "update_gate_fixture.backfill", None)
        variants = [
            ("", "work = backfill.run\n    work(apps, schema_editor)"),
            ("work = backfill.run", "work(apps, schema_editor)"),
            (
                "bridge = backfill",
                "work = bridge.run\n    again = work\n    again(apps, schema_editor)",
            ),
            ("", 'getattr(backfill, "run")(apps, schema_editor)'),
            ("", 'work = getattr(backfill, "run")\n    work(apps, schema_editor)'),
            ("", 'message = f"{backfill.run(apps, schema_editor)}"'),
            (
                "",
                'getattr(apps, "get_model")("fixed_label", "Event").objects.update(value="rewritten")',
            ),
            (
                "",
                'lookup = apps.get_model\n    lookup("fixed_label", "Event").objects.update(value="rewritten")',
            ),
        ]
        for index, (global_alias, call) in enumerate(variants):
            with self.subTest(call=call, global_alias=global_alias):
                source = """from django.db import migrations
from update_gate_fixture import backfill
{global_alias}
def forward(apps, schema_editor):
    Cold = apps.get_model("fixed_label", "ColdEvent")
    Cold.objects.count()
    {call}
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
""".format(global_alias=global_alias, call=call)
                loader, relative = self.load_candidate(
                    "0003_callable_alias_" + str(index), source
                )
                with self.assertRaisesRegex(gate.GateError, "data_migration"):
                    gate.lint_migrations(loader, [relative], self.root, REGISTRY)
                value = reviewed(
                    [{"table": "postgres:hot_events", "risk_class": "data_migration"}]
                )
                (self.root / relative).write_text(
                    source + "\nUPDATE_SAFETY = " + repr(value) + "\n"
                )
                self.assertEqual(
                    gate.lint_migrations(loader, [relative], self.root, REGISTRY),
                    [
                        {
                            "path": relative,
                            "tables": ["postgres:hot_events"],
                            "risk_classes": ["data_migration"],
                            "large_volume_rehearsal": True,
                        }
                    ],
                )

    def test_runpython_global_and_assembled_sql_require_hot_table_review(self):
        variants = [
            (
                "SQL = \"UPDATE hot_events SET value='rewritten'\"",
                "schema_editor.execute(SQL)",
            ),
            (
                "SQL = \"UPDATE hot_events SET value='rewritten'\"\nQUERY = SQL",
                "schema_editor.execute(QUERY)",
            ),
            (
                "SQL = \"UPDATE hot_events SET value='rewritten'\"",
                "execute = schema_editor.execute\n    execute(SQL)",
            ),
            (
                'PREFIX = "UPDATE hot_events"',
                "query = PREFIX\n    query += \" SET value='rewritten'\"\n    schema_editor.execute(query)",
            ),
            (
                "",
                'schema_editor.execute(" ".join(["UPDATE", "hot_events", "SET value=\'rewritten\'"]))',
            ),
            (
                "SQL = \"DO $$ BEGIN EXECUTE 'UPDATE hot_' || 'events SET value=NULL'; END $$;\"",
                "schema_editor.execute(SQL)",
            ),
            ("", "schema_editor.execute(build_unknown_sql())"),
        ]
        for index, (globals_source, body) in enumerate(variants):
            with self.subTest(body=body, globals_source=globals_source):
                source = """from django.db import migrations
{globals_source}
def forward(apps, schema_editor):
    Cold = apps.get_model("fixed_label", "ColdEvent")
    Cold.objects.count()
    {body}
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
""".format(globals_source=globals_source, body=body)
                loader, relative = self.load_candidate(
                    "0003_global_sql_" + str(index), source
                )
                with self.assertRaisesRegex(gate.GateError, "data_migration"):
                    gate.lint_migrations(loader, [relative], self.root, REGISTRY)

    def test_runsql_all_statement_forms_and_comments_require_review(self):
        variants = [
            "SELECT 1; -- cold_events\nDO $$ BEGIN EXECUTE 'UPDATE hot_' || 'events SET value=NULL'; END $$;",
            "UPDATE cold_events SET id=id; DO $body$ BEGIN EXECUTE 'UPDATE hot_' || 'events SET value=NULL'; END $body$;",
            "UPDATE cold_events SET id=id; CALL unknown_backfill();",
            "UPDATE cold_events SET id=id; UPDATE unregistered_table SET value=1;",
            [
                "UPDATE cold_events SET id=id;",
                ("UPDATE hot_events SET value=%s", ["rewritten"]),
            ],
        ]
        for index, sql in enumerate(variants):
            with self.subTest(sql=sql):
                source = (
                    'from django.db import migrations\nclass Migration(migrations.Migration):\n    dependencies=[("fixed_label", "0002_backfill")]\n    operations=[migrations.RunSQL('
                    + repr(sql)
                    + ")]\n"
                )
                loader, relative = self.load_candidate(
                    "0003_sql_statements_" + str(index), source
                )
                with self.assertRaisesRegex(gate.GateError, "data_migration"):
                    gate.lint_migrations(loader, [relative], self.root, REGISTRY)
                value = reviewed(
                    [{"table": "postgres:hot_events", "risk_class": "data_migration"}]
                )
                (self.root / relative).write_text(
                    source + "\nUPDATE_SAFETY = " + repr(value) + "\n"
                )
                self.assertTrue(
                    gate.lint_migrations(loader, [relative], self.root, REGISTRY)[0][
                        "large_volume_rehearsal"
                    ]
                )
        for sql in (
            "-- hot_events unchanged\nUPDATE cold_events SET id=id;",
            '/* hot_events; /* nested comment */ */ UPDATE "cold_events" SET id=id;',
            "UPDATE cold_events SET value='hot_events; -- literal'; SELECT 1;",
            "SELECT 1; -- cold_events",
            "-- comment only hot_events",
            "SELECT 'hot_events';",
        ):
            with self.subTest(safe_sql=sql):
                self.assertEqual(
                    self.risks(migrations.RunSQL(sql)),
                    [{"risk_class": "data_migration", "operation": "RunSQL"}],
                )

    def test_runsql_comments_do_not_erase_actual_hot_statement(self):
        for sql in (
            "SELECT '--literal'; UPDATE hot_events SET value=NULL;",
            "/* cold_events */ UPDATE hot_events SET value=NULL;",
            'UPDATE cold_events SET id=id; UPDATE "public"."hot_events" SET value=NULL;',
        ):
            with self.subTest(sql=sql):
                self.assertEqual(
                    self.risks(migrations.RunSQL(sql)),
                    [{"risk_class": "data_migration", "operation": "RunSQL"}],
                )

    def test_runsql_small_statements_still_require_review(self):
        for sql in (
            "INSERT INTO cold_events (id) VALUES (1);",
            "SELECT COUNT(*) FROM cold_events;",
            "CREATE INDEX cold_id_idx ON cold_events (id);",
            ["SELECT 1;", ("UPDATE cold_events SET id=%s WHERE id=%s;", [2, 1])],
        ):
            with self.subTest(sql=sql):
                self.assertEqual(
                    self.risks(migrations.RunSQL(sql)),
                    [{"risk_class": "data_migration", "operation": "RunSQL"}],
                )

    def test_runsql_relation_lists_require_review(self):
        for sql in (
            "SELECT * FROM cold_events c, hot_events h;",
            "TRUNCATE cold_events, hot_events;",
            "DELETE FROM cold_events USING hot_events WHERE cold_events.id=hot_events.id;",
            "INSERT INTO cold_events (id) SELECT id FROM hot_events;",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(
                    self.risks(migrations.RunSQL(sql)),
                    [{"risk_class": "data_migration", "operation": "RunSQL"}],
                )

    def test_runpython_even_bounded_alias_requires_review(self):
        source = """from django.db import migrations
SQL = "-- hot_events is only a comment\\nUPDATE cold_events SET id=id;"
def seed(apps, schema_editor):
    Cold = apps.get_model("fixed_label", "ColdEvent")
    Cold.objects.count()
def forward(apps, schema_editor):
    work = seed
    work(apps, schema_editor)
    schema_editor.execute(SQL)
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
"""
        loader, relative = self.load_candidate("0003_bounded_alias", source)
        with self.assertRaisesRegex(gate.GateError, "data_migration"):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)

    def test_loader_linter_accepts_reviewed_backfill_and_outputs_rehearsal(self):
        path = self.package / "migrations/0002_backfill.py"
        previous = path.read_text()
        operation = self.loader.disk_migrations[
            ("fixed_label", "0002_backfill")
        ].operations[0]
        try:
            path.write_text(
                previous
                + "\nUPDATE_SAFETY = "
                + repr(reviewed(self.risks(operation)))
                + "\n"
            )
            rows = gate.lint_migrations(
                self.loader,
                ["update_gate_fixture/migrations/0002_backfill.py"],
                self.root,
                REGISTRY,
            )
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["large_volume_rehearsal"])
        finally:
            path.write_text(previous)

    def test_runsql_hot_table_fails_and_noop_passes(self):
        self.assertTrue(
            self.risks(migrations.RunSQL('UPDATE "hot_events" SET value=NULL'))
        )
        self.assertEqual(
            self.risks(
                migrations.RunSQL(migrations.RunSQL.noop, migrations.RunSQL.noop)
            ),
            [],
        )

    def test_foreign_key_without_index_still_requires_constraint_review(self):
        risks = self.risks(
            migrations.AddField(
                "event",
                "parent",
                models.ForeignKey(
                    "fixed_label.ColdEvent",
                    null=True,
                    db_index=False,
                    on_delete=models.CASCADE,
                ),
            )
        )
        self.assertEqual({r["risk_class"] for r in risks}, {"constraint"})

    def event_link_fixture(self):
        state = self.state.clone()

        def fk(target, *, db_constraint=True):
            return models.ForeignKey(
                target,
                on_delete=models.CASCADE,
                related_name="+",
                db_constraint=db_constraint,
            )

        migrations.CreateModel(
            "Batch",
            [("id", models.AutoField(primary_key=True))],
            options={"db_table": "event_batches"},
        ).state_forwards("fixed_label", state)
        migrations.CreateModel(
            "EventLink",
            [
                ("id", models.AutoField(primary_key=True)),
                ("event", fk("fixed_label.Event")),
                ("other_event", fk("fixed_label.Event")),
                ("batch", fk("fixed_label.Batch")),
                ("cold_event", fk("fixed_label.ColdEvent")),
                ("unconstrained_event", fk("fixed_label.Event", db_constraint=False)),
            ],
            options={"db_table": "event_links"},
        ).state_forwards("fixed_label", state)
        registry = copy.deepcopy(REGISTRY)
        registry["tables"].append(dict(registry["tables"][0], table="event_batches"))
        return state, registry

    def test_remove_field_reports_only_removed_fk_parent(self):
        state, registry = self.event_link_fixture()
        remove_event = migrations.RemoveField("eventlink", "event")
        self.assertEqual(
            gate.operation_risks(remove_event, "fixed_label", state, registry),
            [
                {
                    "table": "postgres:hot_events",
                    "risk_class": "constraint",
                    "operation": "RemoveField",
                }
            ],
        )
        remove = migrations.RemoveField("eventlink", "unconstrained_event")
        risks = gate.operation_risks(remove, "fixed_label", state, registry)
        self.assertEqual(risks, [])

    def test_delete_model_reports_each_distinct_fk_parent(self):
        state, registry = self.event_link_fixture()
        registry["tables"].append(dict(registry["tables"][0], table="event_links"))
        risks = gate.operation_risks(
            migrations.DeleteModel("EventLink"), "fixed_label", state, registry
        )
        self.assertCountEqual(
            [(row["table"], row["risk_class"], row["operation"]) for row in risks],
            [
                ("postgres:event_links", "table_rewrite", "DeleteModel"),
                ("postgres:hot_events", "constraint", "DeleteModel"),
                ("postgres:event_batches", "constraint", "DeleteModel"),
            ],
        )

    def test_many_to_many_drops_report_both_implicit_join_parents(self):
        migrations.AddField(
            "coldevent", "events", models.ManyToManyField("fixed_label.Event")
        ).state_forwards("fixed_label", self.state)
        registry = copy.deepcopy(REGISTRY)
        registry["tables"].append(dict(registry["tables"][0], table="cold_events"))
        for operation in (
            migrations.RemoveField("coldevent", "events"),
            migrations.DeleteModel("ColdEvent"),
        ):
            kind = type(operation).__name__
            with self.subTest(operation=kind):
                risks = gate.operation_risks(
                    operation, "fixed_label", self.state, registry
                )
                self.assertCountEqual(
                    [(r["table"], r["risk_class"], r["operation"]) for r in risks],
                    [
                        ("postgres:cold_events", "table_rewrite", kind),
                        ("postgres:cold_events", "constraint", kind),
                        ("postgres:hot_events", "constraint", kind),
                    ],
                )

    def test_many_to_many_drops_skip_explicit_and_unconstrained_joins(self):
        for options in (
            {
                "through": "fixed_label.EventLink",
                "through_fields": ("cold_event", "event"),
            },
            {"db_constraint": False},
        ):
            state, registry = self.event_link_fixture()
            migrations.AddField(
                "coldevent",
                "events",
                models.ManyToManyField("fixed_label.Event", **options),
            ).state_forwards("fixed_label", state)
            for operation in (
                migrations.RemoveField("coldevent", "events"),
                migrations.DeleteModel("ColdEvent"),
            ):
                with self.subTest(options=options, operation=type(operation).__name__):
                    risks = gate.operation_risks(
                        operation, "fixed_label", state, registry
                    )
                    self.assertEqual(risks, [])

    def test_unmanaged_model_drops_report_no_parent_constraint(self):
        migrations.CreateModel(
            "EventLink",
            [
                ("id", models.AutoField(primary_key=True)),
                ("event", models.ForeignKey("fixed_label.Event", models.CASCADE)),
            ],
            options={"db_table": "event_links", "managed": False},
        ).state_forwards("fixed_label", self.state)
        for operation in (
            migrations.RemoveField("eventlink", "event"),
            migrations.DeleteModel("EventLink"),
        ):
            with self.subTest(operation=type(operation).__name__):
                self.assertEqual(self.risks(operation), [])

    def test_taking_management_records_the_existing_tables_declared_fks(self):
        migrations.CreateModel(
            "EventLink",
            [
                ("id", models.AutoField(primary_key=True)),
                ("event", self.event_fk()),
            ],
            options={"managed": False},
        ).state_forwards("fixed_label", self.state)
        adopt = migrations.AlterModelOptions("eventlink", {"managed": True})
        for operation in (
            adopt,
            migrations.SeparateDatabaseAndState(state_operations=[adopt]),
        ):
            with self.subTest(operation=type(operation).__name__):
                steps = self.migration_steps(
                    operation,
                    migrations.RemoveField("eventlink", "event"),
                )
                self.assertEqual(
                    steps[-1],
                    [("postgres:hot_events", "constraint", "RemoveField")],
                )

    def test_drops_report_parent_constraints_for_postgresql_models_only(self):
        registry = copy.deepcopy(REGISTRY)
        registry["tables"].append(dict(registry["tables"][0], table="event_links"))
        for options, eligible in (
            ({"required_db_vendor": "mysql"}, False),
            ({"required_db_vendor": "postgresql"}, True),
            ({"required_db_features": ["supports_virtual_generated_columns"]}, False),
        ):
            state = self.state.clone()
            migrations.CreateModel(
                "EventLink",
                [
                    ("id", models.AutoField(primary_key=True)),
                    ("event", models.ForeignKey("fixed_label.Event", models.CASCADE)),
                ],
                options={"db_table": "event_links", **options},
            ).state_forwards("fixed_label", state)
            for operation in (
                migrations.RemoveField("eventlink", "event"),
                migrations.DeleteModel("EventLink"),
            ):
                kind = type(operation).__name__
                with self.subTest(options=options, operation=kind):
                    rows = gate.operation_risks(
                        operation, "fixed_label", state, registry
                    )
                    expected = [("postgres:event_links", "table_rewrite", kind)]
                    if eligible:
                        expected.append(("postgres:hot_events", "constraint", kind))
                    self.assertCountEqual(
                        [(r["table"], r["risk_class"], r["operation"]) for r in rows],
                        expected,
                    )

    def test_drops_distinguish_queued_and_installed_foreign_keys(self):
        source = """from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.CreateModel("EventLink", [
        ("id", models.AutoField(primary_key=True)),
        ("event", models.ForeignKey("fixed_label.Event", models.CASCADE)),
    ])]
"""
        self.load_candidate("0003_event_link", source)
        for suffix, drop in (
            ("field", 'migrations.RemoveField("eventlink", "event")'),
            ("model", 'migrations.DeleteModel("EventLink")'),
        ):
            with self.subTest(drop=suffix, creation="prior migration"):
                loader, relative = self.load_candidate(
                    f"0004_drop_{suffix}",
                    f"""from django.db import migrations
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0003_event_link")]
    operations = [{drop}]
""",
                )
                # Only the drop migration is linted, so the creation's own
                # parent lock in 0003 cannot stand in for the drop's row.
                with self.assertRaisesRegex(
                    gate.GateError, f"0004_drop_{suffix}.*constraint.*hot_events"
                ):
                    gate.lint_migrations(loader, [relative], self.root, REGISTRY)
        # Within one migration the creation also reports its parent lock, so
        # each drop step is checked on its own.
        for drop in (
            migrations.RemoveField("eventlink", "event"),
            migrations.DeleteModel("EventLink"),
        ):
            kind = type(drop).__name__
            installed = [("postgres:hot_events", "constraint", kind)]
            for creation, changes, expected in (
                ("queued", [], []),
                (
                    "inline",
                    [
                        migrations.RemoveField("eventlink", "event"),
                        migrations.AddField("eventlink", "event", self.event_fk()),
                    ],
                    installed,
                ),
                (
                    "alter",
                    [
                        migrations.AlterField(
                            "eventlink", "event", self.event_fk(db_constraint=enabled)
                        )
                        for enabled in (False, True)
                    ],
                    installed,
                ),
            ):
                with self.subTest(drop=kind, creation=creation):
                    steps = self.migration_steps(
                        self.new_event_link(event=self.event_fk()), *changes, drop
                    )
                    self.assertEqual(steps[-1], expected)
                    if creation == "inline":
                        # Removing the still-queued FK reports no parent.
                        self.assertEqual(steps[1], [])

    def migration_steps(self, *operations, registry=REGISTRY):
        state = self.state.clone()
        fresh, fks = set(), gate.MigrationFKs(state)
        steps = []
        for operation in operations:
            rows = gate.operation_risks(
                operation, "fixed_label", state, registry, fresh, fks
            )
            steps.append(
                [(r.get("table"), r["risk_class"], r["operation"]) for r in rows]
            )
            operation.state_forwards("fixed_label", state)
        return steps

    def new_event_link(self, **fields):
        return migrations.CreateModel(
            "EventLink", [("id", models.AutoField(primary_key=True)), *fields.items()]
        )

    def event_fk(self, **kwargs):
        return models.ForeignKey(
            "fixed_label.Event", models.CASCADE, related_name="+", **kwargs
        )

    def test_table_drop_reports_installed_fk_after_state_only_field_removal(self):
        self.new_event_link(event=self.event_fk()).state_forwards(
            "fixed_label", self.state
        )
        remove = migrations.RemoveField("eventlink", "event")
        for wrapper in (
            migrations.SeparateDatabaseAndState(state_operations=[remove]),
            migrations.RunSQL(
                migrations.RunSQL.noop,
                migrations.RunSQL.noop,
                state_operations=[remove],
            ),
        ):
            with self.subTest(wrapper=type(wrapper).__name__):
                steps = self.migration_steps(
                    wrapper, migrations.DeleteModel("EventLink")
                )
                self.assertEqual(
                    steps, [[], [("postgres:hot_events", "constraint", "DeleteModel")]]
                )

    def test_loader_retains_installed_fk_across_state_only_removal(self):
        self.load_candidate(
            "0003_link_state",
            """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [
        migrations.AddField(
            "coldevent",
            "event",
            models.ForeignKey("fixed_label.Event", models.CASCADE),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField("coldevent", "event")]
        ),
    ]
""",
        )
        loader, relative = self.load_candidate(
            "0004_drop_child",
            """from django.db import migrations
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0003_link_state")]
    operations = [migrations.DeleteModel("ColdEvent")]
""",
        )
        with self.assertRaisesRegex(
            gate.GateError,
            "0004_drop_child.*constraint.*postgres:hot_events",
        ):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)

    def test_loader_records_fks_when_a_dependency_adopts_a_table(self):
        self.load_candidate(
            "0003_adopt_link",
            """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [
        migrations.CreateModel(
            "EventLink",
            [
                ("id", models.AutoField(primary_key=True)),
                ("event", models.ForeignKey("fixed_label.Event", models.CASCADE)),
            ],
            options={"managed": False},
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterModelOptions("eventlink", {"managed": True}),
            ],
        ),
    ]
""",
        )
        loader, relative = self.load_candidate(
            "0004_remove_event",
            """from django.db import migrations
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0003_adopt_link")]
    operations = [migrations.RemoveField("eventlink", "event")]
""",
        )
        with self.assertRaisesRegex(gate.GateError, "constraint.*postgres:hot_events"):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)

    def test_loader_resolves_a_dependency_rename_to_the_registered_name(self):
        self.load_candidate(
            "0003_borrow_name",
            """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [
        migrations.CreateModel(
            "EventLink",
            [
                ("id", models.AutoField(primary_key=True)),
                ("cold", models.ForeignKey("fixed_label.ColdEvent", models.CASCADE)),
            ],
        ),
        migrations.AlterModelTable("event", "archive_events"),
        migrations.AlterModelTable("coldevent", "hot_events"),
    ]
""",
        )
        loader, relative = self.load_candidate(
            "0004_remove_cold",
            """from django.db import migrations
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0003_borrow_name")]
    operations = [migrations.RemoveField("eventlink", "cold")]
""",
        )
        with self.assertRaisesRegex(gate.GateError, "constraint.*postgres:hot_events"):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)

    def test_loader_reports_fk_declared_beside_a_later_through_model(self):
        # Child's M2M names a through model created after it, so the gate
        # renders Child without that field; its plain FK is still queued.
        self.load_candidate(
            "0003_child_through",
            """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [
        migrations.CreateModel("Child", [
            ("id", models.AutoField(primary_key=True)),
            ("event", models.ForeignKey(
                "fixed_label.Event", models.CASCADE, related_name="+")),
            ("events", models.ManyToManyField(
                "fixed_label.Event", through="fixed_label.Membership",
                related_name="+")),
        ]),
        migrations.CreateModel("Membership", [
            ("id", models.AutoField(primary_key=True)),
            ("child", models.ForeignKey("fixed_label.Child", models.CASCADE)),
            ("event", models.ForeignKey("fixed_label.Event", models.CASCADE)),
        ]),
    ]
""",
        )
        loader, relative = self.load_candidate(
            "0004_drop_child_event",
            """from django.db import migrations
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0003_child_through")]
    operations = [migrations.RemoveField("child", "event")]
""",
        )
        with self.assertRaisesRegex(
            gate.GateError, "0004_drop_child_event.*constraint.*postgres:hot_events"
        ):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)

    def test_skipped_creation_preserves_review_for_the_existing_parent(self):
        steps = self.migration_steps(
            migrations.SeparateDatabaseAndState(
                state_operations=[migrations.DeleteModel("Event")]
            ),
            migrations.CreateModel(
                "Event",
                [("id", models.AutoField(primary_key=True))],
                options={"db_table": "hot_events", "required_db_vendor": "mysql"},
            ),
            migrations.AddField("coldevent", "event", self.event_fk()),
            migrations.RemoveField("coldevent", "event"),
        )
        self.assertEqual(
            steps[-1],
            [("postgres:hot_events", "constraint", "RemoveField")],
        )

    def test_reused_table_name_reports_the_installed_parent(self):
        temporary = migrations.CreateModel(
            "Temporary",
            [("id", models.AutoField(primary_key=True))],
            options={"db_table": "hot_events"},
        )
        for retire in (
            migrations.DeleteModel("Temporary"),
            migrations.AlterModelTable("temporary", "temporary_events"),
        ):
            with self.subTest(retire=type(retire).__name__):
                steps = self.migration_steps(
                    migrations.AddField("coldevent", "event", self.event_fk()),
                    migrations.AlterModelTable("event", "archive_events"),
                    temporary,
                    migrations.AddField(
                        "coldevent",
                        "temporary",
                        models.ForeignKey("fixed_label.Temporary", models.CASCADE),
                    ),
                    migrations.RemoveField("coldevent", "temporary"),
                    migrations.RemoveField("coldevent", "event"),
                    migrations.AddField("coldevent", "event", self.event_fk()),
                    retire,
                    migrations.AlterModelTable("event", "hot_events"),
                    migrations.RemoveField("coldevent", "event"),
                )
                expected = [("postgres:hot_events", "constraint", "RemoveField")]
                self.assertEqual(steps[4], [])
                self.assertEqual(steps[5], expected)
                self.assertEqual(steps[-1], expected)

    def test_round_trip_rename_preserves_the_unregistered_parent(self):
        restore = (
            migrations.AlterModelTable("coldevent", "cold_events"),
            migrations.AlterModelTable("event", "hot_events"),
        )
        for changes in ((), restore, (migrations.DeleteModel("Event"),)):
            with self.subTest(changes=changes):
                steps = self.migration_steps(
                    self.new_event_link(),
                    migrations.AddField(
                        "eventlink",
                        "cold",
                        models.ForeignKey("fixed_label.ColdEvent", models.CASCADE),
                    ),
                    migrations.AlterModelTable("event", "archive_events"),
                    migrations.AlterModelTable("coldevent", "hot_events"),
                    *changes,
                    migrations.RemoveField("eventlink", "cold"),
                )
                self.assertEqual(steps[-1], [])

    def test_fresh_parent_exemption_follows_the_physical_rename(self):
        steps = self.migration_steps(
            migrations.AlterModelTable("event", "archive_events"),
            self.new_event_link(),
            migrations.AlterModelTable("eventlink", "hot_events"),
            migrations.AddField(
                "coldevent",
                "link",
                models.ForeignKey("fixed_label.EventLink", models.CASCADE),
            ),
            migrations.RemoveField("coldevent", "link"),
        )
        self.assertEqual(steps[-1], [])

    def test_retargeted_deferred_fk_is_canceled_when_its_source_is_removed(self):
        registry = copy.deepcopy(REGISTRY)
        registry["tables"].append(dict(registry["tables"][0], table="cold_events"))

        def cold_fk():
            return models.ForeignKey("fixed_label.ColdEvent", models.CASCADE)

        for drop, recreate in (
            (migrations.RemoveField("eventlink", "event"), []),
            (migrations.DeleteModel("EventLink"), [self.new_event_link()]),
        ):
            with self.subTest(drop=type(drop).__name__):
                steps = self.migration_steps(
                    self.new_event_link(event=self.event_fk()),
                    migrations.AlterField("eventlink", "event", cold_fk()),
                    drop,
                    *recreate,
                    migrations.AddField("eventlink", "event", cold_fk()),
                    migrations.RunSQL("SELECT 1"),
                    migrations.RemoveField("eventlink", "event"),
                    registry=registry,
                )
                self.assertEqual(steps[2], [])
                self.assertEqual(
                    steps[-1], [("postgres:cold_events", "constraint", "RemoveField")]
                )

    def test_select_requires_review_and_leaves_table_creation_fks_queued(self):
        rename = migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RenameField("eventlink", "event", "saved")]
        )
        for sql in ("SELECT 1", "SELECT 1; -- note"):
            select = migrations.RunSQL(sql)
            for operations in ((select,), (rename, select), (select, rename)):
                with self.subTest(sql=sql, operations=operations):
                    steps = self.migration_steps(
                        self.new_event_link(event=self.event_fk()),
                        *operations,
                        migrations.DeleteModel("EventLink"),
                    )
                    self.assertEqual(
                        steps[1 + operations.index(select)],
                        [(None, "data_migration", "RunSQL")],
                    )
                    self.assertEqual(steps[-1], [])

    def test_child_drop_reports_an_sql_installed_fk_on_a_queued_column(self):
        registry = copy.deepcopy(REGISTRY)
        registry["tables"].append(dict(registry["tables"][0], table="cold_events"))
        alter = "ALTER TABLE fixed_label_eventlink "
        fk = " FOREIGN KEY (event_id) REFERENCES hot_events (id)"
        add = "ADD CONSTRAINT event_link_fk" + fk
        install = alter + add
        mixed = alter + "ALTER COLUMN event_id DROP NOT NULL, " + add
        drop = alter + "DROP CONSTRAINT event_link_fk"
        other_drop = "ALTER TABLE cold_events DROP CONSTRAINT IF EXISTS event_link_fk"
        parent = [("postgres:hot_events", "constraint", "DeleteModel")]
        review = [(None, "data_migration", "RunSQL")]
        for statements, expected in (
            ((install,), parent),
            ((mixed,), parent),
            ((install, drop), []),
            ((install, alter + "ADD CONSTRAINT other_fk" + fk, drop), parent),
            ((install, other_drop), parent),
            ((install + " NOT DEFERRABLE",), parent),
            ((install + " DEFERRABLE",), parent),
            ((install + " DEFERRABLE INITIALLY DEFERRED",), parent),
            ((install + " INITIALLY IMMEDIATE",), parent),
            ((install + " NOT DEFERRABLE NOT VALID",), parent),
            ((mixed + " NOT DEFERRABLE",), parent),
            ((install + " NOT DEFERRABLE", drop), []),
        ):
            with self.subTest(statements=statements):
                steps = self.migration_steps(
                    self.new_event_link(
                        event=self.event_fk(),
                        cold=models.ForeignKey("fixed_label.ColdEvent", models.CASCADE),
                    ),
                    *(migrations.RunSQL(sql) for sql in statements),
                    migrations.DeleteModel("EventLink"),
                    registry=registry,
                )
                self.assertEqual(steps[1:-1], [review] * len(statements))
                self.assertEqual(steps[-1], expected)

    def test_dropping_the_named_constraint_leaves_no_parent_after_a_state_rename(self):
        alter = "ALTER TABLE fixed_label_eventlink "
        install = (
            alter + "ADD CONSTRAINT event_link_fk "
            "FOREIGN KEY (event_id) REFERENCES hot_events (id)"
        )
        drop = alter + "DROP CONSTRAINT event_link_fk"
        steps = self.migration_steps(
            self.new_event_link(event=self.event_fk()),
            migrations.RunSQL(install),
            migrations.SeparateDatabaseAndState(
                state_operations=[migrations.RenameField("eventlink", "event", "saved")]
            ),
            migrations.RunSQL(drop),
            migrations.DeleteModel("EventLink"),
        )
        review = [(None, "data_migration", "RunSQL")]
        self.assertEqual(steps[1], review)
        self.assertEqual(steps[3], review)
        self.assertEqual(steps[-1], [])

    def test_sql_declared_fk_remains_installed_after_state_only_removal(self):
        sql = "ALTER TABLE cold_events ADD COLUMN event_id int REFERENCES hot_events"
        add = migrations.AddField("coldevent", "event", self.event_fk(null=True))
        for operations in (
            [migrations.RunSQL(sql, state_operations=[add])],
            [
                migrations.SeparateDatabaseAndState(
                    database_operations=[migrations.RunSQL(sql)],
                    state_operations=[add],
                ),
            ],
            [
                migrations.SeparateDatabaseAndState(state_operations=[add]),
                migrations.RunSQL(sql),
            ],
        ):
            with self.subTest(operations=operations):
                steps = self.migration_steps(
                    *operations,
                    migrations.SeparateDatabaseAndState(
                        state_operations=[migrations.RemoveField("coldevent", "event")]
                    ),
                    migrations.DeleteModel("ColdEvent"),
                )
                self.assertEqual(
                    steps[-3:],
                    [
                        [(None, "data_migration", "RunSQL")],
                        [],
                        [("postgres:hot_events", "constraint", "DeleteModel")],
                    ],
                )

    def test_empty_sql_sequences_require_review_and_preserve_deferred_fks(self):
        for sql in ([], ()):
            with self.subTest(sql=sql):
                steps = self.migration_steps(
                    self.new_event_link(event=self.event_fk()),
                    migrations.RunSQL(sql, migrations.RunSQL.noop),
                    migrations.RemoveField("eventlink", "event"),
                )
                self.assertEqual(steps[1:], [[(None, "data_migration", "RunSQL")], []])

    def test_fk_column_rename_installs_the_parent_from_rendered_state(self):
        for column in (None, "parent_id"):
            with self.subTest(column=column):
                steps = self.migration_steps(
                    self.new_event_link(),
                    migrations.AddField(
                        "eventlink",
                        "parent",
                        models.ForeignKey(
                            "fixed_label.ColdEvent",
                            models.CASCADE,
                            db_column=column,
                        ),
                    ),
                    migrations.SeparateDatabaseAndState(
                        state_operations=[
                            migrations.AlterField(
                                "eventlink",
                                "parent",
                                self.event_fk(db_column=column),
                            ),
                        ],
                    ),
                    migrations.RenameField("eventlink", "parent", "saved"),
                    migrations.RemoveField("eventlink", "saved"),
                )
                expected = [("postgres:hot_events", "constraint", "RemoveField")]
                self.assertEqual(steps[-1], expected if column is None else [])

    def test_drops_follow_physical_fk_column_renames(self):
        fk = self.event_fk
        for changes, installed, queued in (
            (
                [
                    migrations.RenameField("eventlink", "event", "saved"),
                    migrations.RenameField("eventlink", "other", "event"),
                ],
                "event",
                "saved",
            ),
            (
                [
                    migrations.AlterField("eventlink", "event", fk(db_column="saved")),
                    migrations.AlterField(
                        "eventlink", "other", fk(db_column="event_id")
                    ),
                ],
                "other",
                "event",
            ),
        ):
            with self.subTest(change=type(changes[0]).__name__):
                steps = self.migration_steps(
                    self.new_event_link(event=fk()),
                    migrations.AddField("eventlink", "other", fk()),
                    *changes,
                    migrations.RemoveField("eventlink", installed),
                    migrations.RemoveField("eventlink", queued),
                )
                self.assertEqual(
                    steps[-2:],
                    [[("postgres:hot_events", "constraint", "RemoveField")], []],
                )

    def test_deferred_references_follow_physical_table_renames(self):
        steps = self.migration_steps(
            migrations.AlterModelTable("event", "event_archive"),
            self.new_event_link(event=self.event_fk()),
            migrations.AddField("coldevent", "event", self.event_fk()),
            migrations.RenameModel("EventLink", "SavedLink"),
            migrations.AlterModelTable("savedlink", "saved_links"),
            migrations.AlterModelTable("event", "hot_events"),
            migrations.AlterModelTable("coldevent", "fixed_label_eventlink"),
            migrations.DeleteModel("ColdEvent"),
            migrations.DeleteModel("SavedLink"),
        )
        self.assertEqual(
            steps[-2:], [[("postgres:hot_events", "constraint", "DeleteModel")], []]
        )

    def test_create_and_add_queue_implicit_join_fks(self):
        def events(**kwargs):
            return models.ManyToManyField("fixed_label.Event", **kwargs)

        for model, create in (
            ("eventlink", self.new_event_link(events=events())),
            ("coldevent", migrations.AddField("coldevent", "events", events())),
        ):
            for alter in (False, True):
                with self.subTest(model=model, alter=alter):
                    operations = [create]
                    if alter:
                        operations.append(
                            migrations.AlterField(model, "events", events(blank=True))
                        )
                    steps = self.migration_steps(
                        *operations, migrations.RemoveField(model, "events")
                    )
                    self.assertEqual(steps[-1], [])

    def test_implicit_join_fks_follow_endpoint_and_table_renames(self):
        steps = self.migration_steps(
            migrations.AddField(
                "coldevent", "events", models.ManyToManyField("fixed_label.Event")
            ),
            migrations.RenameModel("Event", "Record"),
            migrations.AlterModelTable("coldevent", "event_archive"),
            migrations.RenameField("coldevent", "events", "records"),
            migrations.RemoveField("coldevent", "records"),
        )
        self.assertEqual(steps[-1], [])

    def test_unrelated_unique_column_preserves_queued_fk(self):
        steps = self.migration_steps(
            self.new_event_link(event=self.event_fk()),
            migrations.AlterField(
                "event",
                "value",
                models.CharField(max_length=20, null=True, unique=True),
            ),
            migrations.RemoveField("eventlink", "event"),
        )
        self.assertEqual(
            steps[-2:], [[("postgres:hot_events", "index", "AlterField")], []]
        )

    def test_altered_key_installs_only_fks_referencing_that_column(self):
        steps = self.migration_steps(
            migrations.AlterField(
                "event",
                "value",
                models.CharField(max_length=20, null=True, unique=True),
            ),
            self.new_event_link(
                event=self.event_fk(), value=self.event_fk(to_field="value")
            ),
            migrations.AlterField(
                "event", "value", models.IntegerField(null=True, unique=True)
            ),
            migrations.RemoveField("eventlink", "event"),
            migrations.RemoveField("eventlink", "value"),
        )
        self.assertEqual(
            steps[-2:], [[], [("postgres:hot_events", "constraint", "RemoveField")]]
        )

    def test_state_only_child_can_be_declared_before_its_parent(self):
        declarations = [
            self.new_event_link(
                batch=models.ForeignKey("fixed_label.Batch", models.CASCADE)
            ),
            migrations.CreateModel(
                "Batch", [("id", models.AutoField(primary_key=True))]
            ),
        ]
        for operation in (
            migrations.SeparateDatabaseAndState(state_operations=declarations),
            migrations.RunSQL(
                migrations.RunSQL.noop,
                migrations.RunSQL.noop,
                state_operations=declarations,
            ),
        ):
            with self.subTest(operation=type(operation).__name__):
                self.assertEqual(self.risks(operation), [])

    def test_forward_noop_preserves_queue_while_reverse_requires_review(self):
        for operation in (
            migrations.RunPython(migrations.RunPython.noop, lambda apps, editor: None),
            migrations.RunSQL(migrations.RunSQL.noop, "SELECT 1"),
        ):
            kind = type(operation).__name__
            with self.subTest(operation=kind):
                steps = self.migration_steps(
                    self.new_event_link(event=self.event_fk()),
                    operation,
                    migrations.RemoveField("eventlink", "event"),
                )
                self.assertEqual(steps[-2:], [[(None, "data_migration", kind)], []])

    @override_settings(EVENT_LINK_MODEL="fixed_label.ColdEvent")
    def test_swapped_model_drops_report_only_child_rewrite(self):
        migrations.CreateModel(
            "EventLink",
            [
                ("id", models.AutoField(primary_key=True)),
                ("event", models.ForeignKey("fixed_label.Event", models.CASCADE)),
                ("events", models.ManyToManyField("fixed_label.Event")),
            ],
            options={"db_table": "event_links", "swappable": "EVENT_LINK_MODEL"},
        ).state_forwards("fixed_label", self.state)
        registry = copy.deepcopy(REGISTRY)
        registry["tables"].append(dict(registry["tables"][0], table="event_links"))
        for operation in (
            migrations.RemoveField("eventlink", "events"),
            migrations.DeleteModel("EventLink"),
        ):
            kind = type(operation).__name__
            with self.subTest(operation=kind):
                risks = gate.operation_risks(
                    operation, "fixed_label", self.state, registry
                )
                self.assertEqual(
                    risks,
                    [
                        {
                            "table": "postgres:event_links",
                            "risk_class": "table_rewrite",
                            "operation": kind,
                        }
                    ],
                )

    def test_table_rewrite_and_separate_state_database_detected(self):
        self.assertTrue(self.risks(migrations.RenameModel("Event", "RenamedEvent")))
        self.assertTrue(self.risks(migrations.RemoveField("event", "value")))
        operation = migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL("UPDATE hot_events SET value=NULL")],
            state_operations=[],
        )
        self.assertTrue(self.risks(operation))

    def test_existing_table_alias_is_not_fresh(self):
        fresh = set()
        state = self.state.clone()
        operation = migrations.CreateModel(
            "NewEvent",
            [("id", models.AutoField(primary_key=True))],
            options={"db_table": "hot_events"},
        )
        self.assertEqual(
            gate.operation_risks(operation, "fixed_label", state, REGISTRY, fresh), []
        )
        operation.state_forwards("fixed_label", state)
        self.assertEqual(
            gate.operation_risks(
                migrations.AddIndex(
                    "newevent", models.Index(fields=["id"], name="new_index")
                ),
                "fixed_label",
                state,
                REGISTRY,
                fresh,
            ),
            [
                dict(
                    table="postgres:hot_events",
                    risk_class="index",
                    operation="AddIndex",
                )
            ],
        )

    def test_genuinely_new_physical_table_is_fresh(self):
        fresh = set()
        state = self.state.clone()
        migrations.DeleteModel("Event").state_forwards("fixed_label", state)
        operation = migrations.CreateModel(
            "NewEvent",
            [("id", models.AutoField(primary_key=True))],
            options={"db_table": "hot_events"},
        )
        self.assertEqual(
            gate.operation_risks(operation, "fixed_label", state, REGISTRY, fresh), []
        )
        operation.state_forwards("fixed_label", state)
        self.assertEqual(
            gate.operation_risks(
                migrations.AddIndex(
                    "newevent", models.Index(fields=["id"], name="new_index")
                ),
                "fixed_label",
                state,
                REGISTRY,
                fresh,
            ),
            [],
        )

    def child_model(self, *fields, **options):
        return migrations.CreateModel(
            "Child",
            [("id", models.AutoField(primary_key=True)), *fields],
            options=options,
        )

    def test_create_model_fk_reports_registered_parent_lock(self):
        operation = self.child_model(
            ("event", models.ForeignKey("fixed_label.Event", on_delete=models.CASCADE))
        )
        self.assertEqual(
            self.risks(operation),
            [hot_parent_lock("CreateModel", "postgres:fixed_label_child")],
        )

    def test_create_model_one_to_one_primary_key_reports_parent_lock(self):
        operation = migrations.CreateModel(
            "Child",
            [
                (
                    "event",
                    models.OneToOneField(
                        "fixed_label.Event",
                        primary_key=True,
                        serialize=False,
                        on_delete=models.CASCADE,
                    ),
                )
            ],
        )
        self.assertEqual(
            self.risks(operation),
            [hot_parent_lock("CreateModel", "postgres:fixed_label_child")],
        )

    def test_create_model_without_constrained_existing_registered_parent_adds_nothing(
        self,
    ):
        def fk(to, **extra):
            return (
                "parent",
                models.ForeignKey(to, null=True, on_delete=models.CASCADE, **extra),
            )

        # Control: the same field shape against the registered parent is reported.
        self.assertEqual(
            self.risks(self.child_model(fk("fixed_label.Event"))),
            [hot_parent_lock("CreateModel", "postgres:fixed_label_child")],
        )
        for operation in (
            self.child_model(fk("fixed_label.Event", db_constraint=False)),
            self.child_model(fk("fixed_label.Event"), managed=False),
            self.child_model(fk("fixed_label.ColdEvent")),
            self.child_model(fk("self")),
        ):
            with self.subTest(operation=operation):
                self.assertEqual(self.risks(operation), [])
        state = self.state.clone()
        migrations.DeleteModel("Event").state_forwards("fixed_label", state)
        new_parent = migrations.CreateModel(
            "NewEvent",
            [("id", models.AutoField(primary_key=True))],
            options={"db_table": "hot_events"},
        )
        fresh = set()
        self.assertEqual(
            gate.operation_risks(new_parent, "fixed_label", state, REGISTRY, fresh), []
        )
        new_parent.state_forwards("fixed_label", state)
        child = self.child_model(fk("fixed_label.NewEvent"))
        # Control: without this migration's fresh set the parent counts as existing.
        self.assertEqual(
            gate.operation_risks(child, "fixed_label", state, REGISTRY),
            [hot_parent_lock("CreateModel", "postgres:fixed_label_child")],
        )
        self.assertEqual(
            gate.operation_risks(child, "fixed_label", state, REGISTRY, fresh), []
        )

    def test_add_field_fk_on_small_table_reports_registered_parent_lock(self):
        operation = migrations.AddField(
            "coldevent",
            "event",
            models.ForeignKey("fixed_label.Event", null=True, on_delete=models.CASCADE),
        )
        self.assertEqual(
            self.risks(operation), [hot_parent_lock("AddField", "postgres:cold_events")]
        )

    def test_add_field_fk_on_unmanaged_model_reports_no_parent_lock(self):
        # Django runs no DDL for an unmanaged model, so its new FK locks nothing;
        # the managed control proves the same field otherwise reports the lock.
        for managed in (False, True):
            with self.subTest(managed=managed):
                state = self.state.clone()
                migrations.CreateModel(
                    "Outside",
                    [("id", models.AutoField(primary_key=True))],
                    options={"managed": managed, "db_table": "outside_rows"},
                ).state_forwards("fixed_label", state)
                operation = migrations.AddField(
                    "outside",
                    "event",
                    models.ForeignKey(
                        "fixed_label.Event", null=True, on_delete=models.CASCADE
                    ),
                )
                locks = [
                    row
                    for row in gate.operation_risks(
                        operation, "fixed_label", state, REGISTRY
                    )
                    if "lock" in row
                ]
                expected = (
                    [hot_parent_lock("AddField", "postgres:outside_rows")]
                    if managed
                    else []
                )
                self.assertEqual(locks, expected)

    def test_add_field_self_fk_reports_child_constraint_and_parent_lock(self):
        operation = migrations.AddField(
            "event",
            "parent",
            models.ForeignKey(
                "self", null=True, db_index=False, on_delete=models.CASCADE
            ),
        )
        self.assertEqual(
            self.risks(operation),
            [
                {
                    "table": "postgres:hot_events",
                    "risk_class": "constraint",
                    "operation": "AddField",
                },
                hot_parent_lock("AddField", "postgres:hot_events"),
            ],
        )

    def test_auto_created_m2m_reports_parent_lock_and_explicit_through_defers(self):
        self.assertEqual(
            self.risks(
                self.child_model(
                    ("events", models.ManyToManyField("fixed_label.Event"))
                )
            ),
            [hot_parent_lock("CreateModel", "postgres:fixed_label_child_events")],
        )
        # The owner side of an auto-created through table is the existing table.
        self.assertIn(
            hot_parent_lock("AddField", "postgres:hot_events_tags"),
            self.risks(
                migrations.AddField(
                    "event", "tags", models.ManyToManyField("fixed_label.ColdEvent")
                )
            ),
        )
        state = self.state.clone()
        fresh = set()
        child = self.child_model(
            (
                "events",
                models.ManyToManyField(
                    "fixed_label.Event", through="fixed_label.Membership"
                ),
            )
        )
        self.assertEqual(
            gate.operation_risks(child, "fixed_label", state, REGISTRY, fresh), []
        )
        child.state_forwards("fixed_label", state)
        # An explicit through model's own CreateModel reports its FKs instead.
        membership = migrations.CreateModel(
            "Membership",
            [
                ("id", models.AutoField(primary_key=True)),
                (
                    "child",
                    models.ForeignKey("fixed_label.Child", on_delete=models.CASCADE),
                ),
                (
                    "event",
                    models.ForeignKey("fixed_label.Event", on_delete=models.CASCADE),
                ),
            ],
        )
        self.assertEqual(
            gate.operation_risks(membership, "fixed_label", state, REGISTRY, fresh),
            [hot_parent_lock("CreateModel", "postgres:fixed_label_membership")],
        )

    def test_unresolvable_or_proxy_fk_target_fails_closed(self):
        with self.assertRaisesRegex(gate.GateError, "cannot resolve historical model"):
            self.risks(
                self.child_model(
                    (
                        "event",
                        models.ForeignKey(
                            "fixed_label.Missing", on_delete=models.CASCADE
                        ),
                    )
                )
            )
        state = self.state.clone()
        migrations.CreateModel(
            "EventProxy", [], options={"proxy": True}, bases=("fixed_label.event",)
        ).state_forwards("fixed_label", state)
        # The proxy's own table is unregistered: the check must not rely on add().
        with self.assertRaisesRegex(gate.GateError, "foreign key to proxy model"):
            gate.operation_risks(
                self.child_model(
                    (
                        "event",
                        models.ForeignKey(
                            "fixed_label.EventProxy", on_delete=models.CASCADE
                        ),
                    )
                ),
                "fixed_label",
                state,
                REGISTRY,
            )

    def test_loader_requires_review_naming_parent_lock_for_new_child_fk(self):
        source = """from django.db import migrations, models
class Migration(migrations.Migration):
    dependencies = [("fixed_label", "0002_backfill")]
    operations = [migrations.CreateModel("Child", [
        ("id", models.AutoField(primary_key=True)),
        ("event", models.ForeignKey("fixed_label.Event", on_delete=models.CASCADE)),
    ])]
"""
        loader, relative = self.load_candidate("0003_child_fk", source)
        with self.assertRaisesRegex(
            gate.GateError,
            "reviewed declaration required.*constraint.*hot_events.*SHARE ROW EXCLUSIVE",
        ):
            gate.lint_migrations(loader, [relative], self.root, REGISTRY)
        value = reviewed([{"table": "postgres:hot_events", "risk_class": "constraint"}])
        (self.root / relative).write_text(
            source + "\nUPDATE_SAFETY = " + repr(value) + "\n"
        )
        self.assertEqual(
            gate.lint_migrations(loader, [relative], self.root, REGISTRY),
            [
                {
                    "path": relative,
                    "tables": ["postgres:hot_events"],
                    "risk_classes": ["constraint"],
                    "large_volume_rehearsal": True,
                }
            ],
        )

    def test_loader_linter_rejects_new_backfill_without_declaration(self):
        with self.assertRaisesRegex(gate.GateError, "data_migration.*safe patterns"):
            gate.lint_migrations(
                self.loader,
                ["update_gate_fixture/migrations/0002_backfill.py"],
                self.root,
                REGISTRY,
            )

    def test_only_exact_noop_pairs_are_exempt(self):
        noop = migrations.RunPython.noop
        sql_noop = migrations.RunSQL.noop
        for op in (
            migrations.RunPython(noop, noop),
            migrations.RunSQL(sql_noop, sql_noop),
        ):
            self.assertEqual(self.risks(op), [])
        for op in (
            migrations.RunPython(noop),
            migrations.RunPython(noop, lambda apps, editor: None),
            migrations.RunPython(lambda apps, editor: None, noop),
            migrations.RunSQL(sql_noop),
            migrations.RunSQL(sql_noop, "DELETE FROM cold_events"),
            migrations.RunSQL("SELECT 1", sql_noop),
        ):
            with self.subTest(operation=op):
                self.assertEqual(self.risks(op)[0]["risk_class"], "data_migration")

        class HiddenOperation(migrations.RunPython):
            pass

        self.assertEqual(
            self.risks(HiddenOperation(noop, noop))[0]["risk_class"], "data_migration"
        )

    def test_runsql_noop_requires_plain_string_identity_and_checks_nested_state(self):
        class MisleadingSQL(str):
            def __eq__(self, other):
                return True

        op = migrations.RunSQL(
            MisleadingSQL("UPDATE hot_events SET value=NULL"), migrations.RunSQL.noop
        )
        self.assertEqual(
            self.risks(op), [{"risk_class": "data_migration", "operation": "RunSQL"}]
        )
        op = migrations.RunSQL(
            migrations.RunSQL.noop,
            migrations.RunSQL.noop,
            state_operations=[
                migrations.AddField("event", "extra", models.IntegerField(default=0))
            ],
        )
        self.assertIn("not_null", {row["risk_class"] for row in self.risks(op)})

    def test_state_only_created_alias_does_not_certify_an_empty_physical_table(self):
        state = self.state.clone()
        migrations.DeleteModel("Event").state_forwards("fixed_label", state)
        aliases = [
            migrations.CreateModel(
                "Alias",
                [("id", models.AutoField(primary_key=True))],
                options={"db_table": "hot_events"},
            ),
            migrations.AddIndex(
                "alias", models.Index(fields=["id"], name="state_alias_index")
            ),
        ]
        for wrapper in (
            migrations.RunSQL(
                migrations.RunSQL.noop, migrations.RunSQL.noop, state_operations=aliases
            ),
            migrations.SeparateDatabaseAndState(state_operations=aliases),
        ):
            with self.subTest(wrapper=wrapper):
                self.assertEqual(
                    gate.operation_risks(wrapper, "fixed_label", state, REGISTRY),
                    [
                        {
                            "table": "postgres:hot_events",
                            "risk_class": "index",
                            "operation": "AddIndex",
                        }
                    ],
                )

    def test_custom_schema_operations_are_not_implicitly_classified(self):
        class HiddenAlterField(migrations.AlterField):
            pass

        with self.assertRaisesRegex(
            gate.GateError, "unclassified custom migration operation"
        ):
            self.risks(
                HiddenAlterField(
                    "event", "value", models.CharField(max_length=20, null=True)
                )
            )

    def test_arbitrary_data_operation_payload_is_never_inspected_or_executed(self):
        from unittest.mock import patch

        with patch.object(
            gate.inspect,
            "getsource",
            side_effect=AssertionError("arbitrary code must not be inspected"),
        ):
            self.assertEqual(
                self.risks(migrations.RunPython(print, migrations.RunPython.noop)),
                [{"risk_class": "data_migration", "operation": "RunPython"}],
            )
            self.assertEqual(
                self.risks(migrations.RunSQL("not even valid SQL")),
                [{"risk_class": "data_migration", "operation": "RunSQL"}],
            )

    def test_separate_state_operations_are_not_a_data_operation_exemption(self):
        op = migrations.SeparateDatabaseAndState(
            database_operations=[], state_operations=[migrations.RunSQL("SELECT 1")]
        )
        self.assertEqual(
            self.risks(op), [{"risk_class": "data_migration", "operation": "RunSQL"}]
        )

    def test_index_and_constraint_changes_require_high_volume_review(self):
        for op in (
            migrations.RemoveIndex("event", "existing"),
            migrations.RenameIndex("event", "new", old_name="old"),
            migrations.RemoveConstraint("event", "existing"),
        ):
            with self.subTest(operation=op):
                self.assertTrue(self.risks(op))

    def test_alter_field_tightening_to_not_null_flagged_on_low_volume_table(self):
        state = self.state.clone()
        for op in (
            migrations.CreateModel(
                "ColdConfig",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("label", models.CharField(max_length=20, null=True)),
                ],
                options={"db_table": "cold_config"},
            ),
        ):
            op.state_forwards("fixed_label", state)
        risks = gate.operation_risks(
            migrations.AlterField(
                "coldconfig", "label", models.CharField(max_length=20, default="")
            ),
            "fixed_label",
            state,
            REGISTRY,
        )
        self.assertIn("not_null", {r["risk_class"] for r in risks})

    def test_alter_field_dropping_db_default_on_not_null_flagged_on_low_volume_table(
        self,
    ):
        state = self.state.clone()
        for op in (
            migrations.CreateModel(
                "ColdConfig",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    (
                        "label",
                        models.CharField(max_length=20, default="", db_default=""),
                    ),
                ],
                options={"db_table": "cold_config"},
            ),
        ):
            op.state_forwards("fixed_label", state)
        risks = gate.operation_risks(
            migrations.AlterField(
                "coldconfig", "label", models.CharField(max_length=20, default="")
            ),
            "fixed_label",
            state,
            REGISTRY,
        )
        self.assertIn("not_null", {r["risk_class"] for r in risks})

        safe_risks = gate.operation_risks(
            migrations.AlterField(
                "coldconfig",
                "label",
                models.CharField(max_length=20, default="a", db_default="a"),
            ),
            "fixed_label",
            state,
            REGISTRY,
        )
        self.assertNotIn("not_null", {r["risk_class"] for r in safe_risks})

    def test_not_null_python_default_without_db_default_requires_review(self):
        for field in (
            models.IntegerField(),
            models.IntegerField(default=0),
            models.IntegerField(default=lambda: 0),
        ):
            with self.subTest(field=field):
                self.assertIn(
                    "not_null",
                    {
                        r["risk_class"]
                        for r in self.risks(
                            migrations.AddField("event", "extra", field)
                        )
                    },
                )

    def test_unmanaged_schema_alias_is_resolved_to_registered_physical_table(self):
        state = self.state.clone()
        migrations.CreateModel(
            "Alias",
            [
                ("id", models.AutoField(primary_key=True)),
                ("value", models.CharField(max_length=20, null=True)),
            ],
            options={"managed": False, "db_table": "hot_events"},
        ).state_forwards("fixed_label", state)
        for operation in (
            migrations.AlterField("alias", "value", models.IntegerField(null=True)),
            migrations.AddIndex(
                "alias", models.Index(fields=["value"], name="alias_idx")
            ),
        ):
            with self.subTest(operation=operation):
                risks = gate.operation_risks(operation, "fixed_label", state, REGISTRY)
                self.assertTrue(risks)
                self.assertEqual({r["table"] for r in risks}, {"postgres:hot_events"})

    def test_column_storage_name_change_requires_review(self):
        risks = self.risks(
            migrations.AlterField(
                "event",
                "value",
                models.CharField(max_length=20, null=True, db_column="renamed_value"),
            )
        )
        self.assertIn("table_rewrite", {r["risk_class"] for r in risks})

    def test_real_makemigrations_command_fails_on_unmigrated_model(self):
        # Two fresh processes avoid the app/model and bytecode import caches.
        runner = """import os,sys
sys.path.insert(0,sys.argv[1])
from django.conf import settings
settings.configure(INSTALLED_APPS=["update_gate_fixture.apps.FixtureConfig"], DATABASES={"default":{"ENGINE":"django.db.backends.sqlite3","NAME":":memory:"}}, SECRET_KEY="fixture", DEFAULT_AUTO_FIELD="django.db.models.AutoField")
import django; django.setup()
from django.core.management import call_command
call_command("makemigrations",check=True,dry_run=True,verbosity=0)
"""
        # The existing second migration has no state changes, so this is clean.
        command = [sys.executable, "-I", "-B", "-c", runner, str(self.root)]
        clean = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        model = self.package / "models.py"
        previous = model.read_text()
        try:
            model.write_text(
                previous.replace(
                    "class Event(models.Model):",
                    "class Event(models.Model):\n    extra=models.IntegerField(null=True)",
                )
            )
            changed = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(changed.returncode, 1, changed.stdout + changed.stderr)
        finally:
            model.write_text(previous)


class TestProductionOSSRegistry(unittest.TestCase):
    def test_actual_installed_apps_and_migration_loader_match_reviewed_mapping(self):
        runner = """import sys
sys.path.insert(0,sys.argv[1])
import importlib.util
from pathlib import Path
root=Path(sys.argv[2]); spec=importlib.util.spec_from_file_location("gate",root/"scripts/check_update_safety.py")
gate=importlib.util.module_from_spec(spec);spec.loader.exec_module(gate)
gate.django_gate(root,[],gate.document(root/"deploy/update/migration-apps.json"),gate.document(root/"deploy/update/high-volume-tables.json"))
"""
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tfc.settings.settings",
            "EE_LICENSE_KEY": "",
            "ENV_TYPE": "local",
            "LITELLM_MODE": "PRODUCTION",
            "NO_STARTUP_DB_MUTATIONS": "true",
            "FI_SKIP_CH25_MIGRATION": "1",
        }
        process = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                runner,
                str(ROOT / "futureagi"),
                str(ROOT),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)


@unittest.skipUnless(
    (ROOT / "futureagi/ee/falcon_ai").is_dir(), "needs the enterprise ee/ package"
)
class TestProductionEERegistry(unittest.TestCase):
    """The EE loader pass in the gate's own locked env (uv sync --no-dev)."""

    FALCON = "futureagi/ee/falcon_ai/migrations/0009_resync_builtin_skills.py"

    def documents(self):
        return (
            gate.document(ROOT / "deploy/update/migration-apps.json"),
            gate.document(ROOT / "deploy/update/high-volume-tables.json"),
        )

    def test_ee_child_installs_falcon_and_checks_the_registry(self):
        # Runs on every job, so EE setup and the EE registry check never go stale.
        result = gate.loader_child(ROOT, "ee", [], *self.documents(), strict=True)
        self.assertIn("falcon_ai", result["installed"])
        self.assertEqual(result["linted"], [])

    def test_oss_child_defers_falcon_instead_of_passing_it(self):
        result = gate.loader_child(
            ROOT, "oss", [self.FALCON], *self.documents(), strict=False
        )
        self.assertTrue(result["real_django_loader"], result.get("loader_error"))
        self.assertNotIn("falcon_ai", result["installed"])
        self.assertEqual(result["deferred_ee"], [self.FALCON])
        self.assertEqual(
            [row["status"] for row in result["migrations"]], ["deferred_ee"]
        )

    def test_django_gate_lints_a_falcon_data_migration_in_the_ee_pass(self):
        runner = """import sys
sys.path.insert(0,sys.argv[1])
import importlib.util
from pathlib import Path
root=Path(sys.argv[2]); spec=importlib.util.spec_from_file_location("gate",root/"scripts/check_update_safety.py")
gate=importlib.util.module_from_spec(spec);spec.loader.exec_module(gate)
try:
    gate.django_gate(root,[sys.argv[3]],gate.document(root/"deploy/update/migration-apps.json"),gate.document(root/"deploy/update/high-volume-tables.json"))
except gate.GateError as exc:
    print(exc); sys.exit(3)
"""
        process = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                runner,
                str(ROOT / "futureagi"),
                str(ROOT),
                self.FALCON,
            ],
            env=gate.gate_env("oss"),
            capture_output=True,
            text=True,
            timeout=420,  # The OSS setup plus the EE child's own 180 s limit.
        )
        self.assertEqual(process.returncode, 3, process.stdout + process.stderr)
        self.assertIn("EE loader child", process.stdout)
        self.assertIn(self.FALCON, process.stdout)
        self.assertIn(
            "reviewed declaration required for ['data_migration']", process.stdout
        )

    def test_ee_child_env_has_no_license_or_telemetry_egress(self):
        # The real URL getters, after EE-mode django.setup(), in a fresh process.
        runner = """import socket, sys
from urllib.parse import urlsplit
sys.path.insert(0, sys.argv[1])
import django; django.setup()
from django.conf import settings
assert settings.EE_LICENSE_KEY == "update-safety-gate-not-a-license", "license key"
assert not getattr(settings, "CLOUD_DEPLOYMENT", ""), "cloud deployment"
from ee.licensing.activation_client import get_activation_url
from ee.licensing.heartbeat import get_heartbeat_url
from tfc.deployment_telemetry.config import get_telemetry_url
from agentcc.services.gateway_client import resolve_gateway_internal_url
for url in (get_activation_url(), get_heartbeat_url(), get_telemetry_url(),
            resolve_gateway_internal_url(), settings.FUTUREAGI_CLOUD_GATEWAY_URL):
    parts = urlsplit(url)
    assert (parts.hostname, parts.port) == ("127.0.0.1", 9), url
    try:
        socket.create_connection((parts.hostname, parts.port), timeout=5).close()
    except OSError:
        continue
    sys.exit("connected to " + url)
print("no egress")
"""
        from unittest.mock import patch

        parent = {
            "CLOUD_DEPLOYMENT": "US",
            "EE_LICENSE_KEY": "parent-license",
            "FUTURE_AGI_LICENSE_URL": "https://license.example",
            "FUTURE_AGI_TELEMETRY_URL": "https://telemetry.example",
            "FUTUREAGI_CLOUD_GATEWAY_URL": "https://gateway.example",
            "AGENTCC_GATEWAY_INTERNAL_URL": "http://gw.internal",
            "AGENTCC_GATEWAY_URL": "https://gw.example",
        }
        with patch.dict(os.environ, parent):
            env = gate.gate_env("ee")
        process = subprocess.run(
            [sys.executable, "-I", "-B", "-c", runner, str(ROOT / "futureagi")],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertIn("no egress", process.stdout)

    def test_no_placeholder_update_safety_attestations_in_migrations(self):
        placeholders = (
            "<actual-github-login>",
            "<actual-PR-review-discussion-permalink>",
        )
        offending = []
        for path in sorted((ROOT / "futureagi").glob("*/migrations/*.py")):
            text = path.read_text(encoding="utf-8", errors="ignore")
            for token in placeholders:
                if token in text:
                    offending.append(f"{path.relative_to(ROOT)}: {token}")
        self.assertEqual(
            offending, [], f"Placeholder UPDATE_SAFETY tokens found: {offending}"
        )

        # Verify the gate itself refuses placeholder reviewer/review declarations.
        bad_decl = {
            "schema_version": 1,
            "risk_classes": ["data_migration"],
            "tables": ["postgres:hot_events"],
            "mitigation": "Batched cursor backfill.",
            "review": "<actual-PR-review-discussion-permalink>",
            "reviewer": "<actual-github-login>",
            "large_volume_rehearsal": True,
        }
        with self.assertRaises(gate.GateError):
            gate.validate_declaration(
                bad_decl,
                [{"table": "postgres:hot_events", "risk_class": "data_migration"}],
                REGISTRY,
                "0003_placeholder.py",
            )

    def _cold_child_state(
        self,
        *,
        db_constraint: bool,
        target: str = "fixed_label.Event",
        managed: bool = True,
    ):
        from django.db import migrations, models
        from django.db.migrations.state import ProjectState

        state = ProjectState()
        for op in (
            migrations.CreateModel(
                "Event",
                [("id", models.AutoField(primary_key=True))],
                options={"db_table": "hot_events"},
            ),
            migrations.CreateModel(
                "OtherParent",
                [("id", models.AutoField(primary_key=True))],
                options={"db_table": "other_hot_parent"},
            ),
            migrations.CreateModel(
                "ColdTarget",
                [("id", models.AutoField(primary_key=True))],
                options={"db_table": "cold_target"},
            ),
            migrations.CreateModel(
                "Child",
                [
                    ("id", models.AutoField(primary_key=True)),
                    (
                        "ref",
                        models.ForeignKey(
                            target,
                            null=True,
                            db_index=False,
                            db_constraint=db_constraint,
                            on_delete=models.CASCADE,
                        ),
                    ),
                ],
                options={"db_table": "cold_child", "managed": managed},
            ),
        ):
            op.state_forwards("fixed_label", state)
        return state

    def test_alter_field_enabling_db_constraint_reports_parent_lock(self):
        from django.db import migrations, models

        state = self._cold_child_state(db_constraint=False)
        op = migrations.AlterField(
            "child",
            "ref",
            models.ForeignKey(
                "fixed_label.Event",
                null=True,
                db_index=False,
                db_constraint=True,
                on_delete=models.CASCADE,
            ),
        )
        risks = gate.operation_risks(op, "fixed_label", state, REGISTRY)
        self.assertIn(hot_parent_lock("AlterField", "postgres:cold_child"), risks)

    def test_alter_field_disabling_db_constraint_reports_parent_lock(self):
        from django.db import migrations, models

        state = self._cold_child_state(db_constraint=True)
        op = migrations.AlterField(
            "child",
            "ref",
            models.ForeignKey(
                "fixed_label.Event",
                null=True,
                db_index=False,
                db_constraint=False,
                on_delete=models.CASCADE,
            ),
        )
        risks = gate.operation_risks(op, "fixed_label", state, REGISTRY)
        self.assertIn(hot_parent_lock("AlterField", "postgres:cold_child"), risks)

    def test_alter_field_retargeting_fk_reports_both_old_and_new_parent_locks(self):
        from django.db import migrations, models

        registry = {
            **REGISTRY,
            "tables": [
                *REGISTRY["tables"],
                {
                    "database": "postgres",
                    "table": "other_hot_parent",
                    "reason": "test",
                    "source": "test",
                },
            ],
        }
        state = self._cold_child_state(db_constraint=True, target="fixed_label.Event")
        op = migrations.AlterField(
            "child",
            "ref",
            models.ForeignKey(
                "fixed_label.OtherParent",
                null=True,
                db_index=False,
                db_constraint=True,
                on_delete=models.CASCADE,
            ),
        )
        risks = gate.operation_risks(op, "fixed_label", state, registry)
        self.assertIn(hot_parent_lock("AlterField", "postgres:cold_child"), risks)
        self.assertIn(
            {
                "table": "postgres:other_hot_parent",
                "risk_class": "constraint",
                "operation": "AlterField",
                "lock": "SHARE ROW EXCLUSIVE",
                "via": "postgres:cold_child",
            },
            risks,
        )

    def test_alter_field_unmanaged_model_reports_no_parent_lock(self):
        from django.db import migrations, models

        state = self._cold_child_state(db_constraint=False, managed=False)
        op = migrations.AlterField(
            "child",
            "ref",
            models.ForeignKey(
                "fixed_label.Event",
                null=True,
                db_index=False,
                db_constraint=True,
                on_delete=models.CASCADE,
            ),
        )
        risks = gate.operation_risks(op, "fixed_label", state, REGISTRY)
        self.assertEqual(risks, [])


if __name__ == "__main__":
    # Local fixture invocation explicitly names TestLoaderFixtures. Running this
    # entire module still requires the complete backend env, just like pytest.
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            INSTALLED_APPS=[],
            SECRET_KEY="fixture",
            DEFAULT_AUTO_FIELD="django.db.models.AutoField",
            DATABASES={
                "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
            },
        )
        import django

        django.setup()
    unittest.main()
