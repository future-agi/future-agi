"""Exercise the actual 0169 operations against disposable in-memory SQLite.

Run directly with a Python environment containing Django; no project settings,
services, or secrets are loaded. The minimal historical schema models just the
foreign-key graph needed to test forwards/backwards data and constraint behavior.
"""
import importlib.util
from pathlib import Path
from unittest import TestCase, main

import django
from django.conf import settings
from django.db import connection, models, IntegrityError, transaction
from django.db.migrations.state import ModelState, ProjectState

settings.configure(DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}, INSTALLED_APPS=[])
django.setup()

PATH = Path(__file__).resolve().parents[1] / "migrations/0169_automation_rule_actions.py"
spec = importlib.util.spec_from_file_location("automation_migration", PATH)
migration_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration_module)


def initial_state():
    state = ProjectState()
    for app, name in [("tracer", "Project"), ("model_hub", "Dataset"), ("model_hub", "AnnotationQueue")]:
        state.add_model(ModelState(app, name, [("id", models.AutoField(primary_key=True))]))
    state.add_model(ModelState("model_hub", "AutomationRule", [
        ("id", models.AutoField(primary_key=True)),
        ("queue", models.ForeignKey("model_hub.AnnotationQueue", on_delete=models.CASCADE, related_name="automation_rules")),
        ("enabled", models.BooleanField(default=True)),
    ]))
    state.add_model(ModelState("model_hub", "AutomationRuleReceipt", [
        ("id", models.AutoField(primary_key=True)),
        ("rule", models.ForeignKey("model_hub.AutomationRule", on_delete=models.CASCADE)),
    ]))
    return state


class MigrationRollbackTests(TestCase):
    def setUp(self):
        self.before = initial_state()
        self.migration = migration_module.Migration("0169_automation_rule_actions", "model_hub")
        with connection.schema_editor() as editor:
            for model in self.before.apps.get_models():
                editor.create_model(model)
        self.addCleanup(self.drop_tables)
        self.queue_id = self.before.apps.get_model("model_hub", "AnnotationQueue").objects.create().pk
        self.dataset_id = self.before.apps.get_model("model_hub", "Dataset").objects.create().pk
        self.legacy_id = self.before.apps.get_model("model_hub", "AutomationRule").objects.create(queue_id=self.queue_id).pk
        with connection.schema_editor() as editor:
            self.after = self.migration.apply(self.before.clone(), editor)

    def drop_tables(self):
        with connection.constraint_checks_disabled(), connection.cursor() as cursor:
            for table in reversed(connection.introspection.table_names()):
                cursor.execute(f'DROP TABLE IF EXISTS "{table}"')

    def reverse(self):
        with connection.schema_editor() as editor:
            self.migration.unapply(self.before.clone(), editor)

    def test_forward_preserves_legacy_queue_and_accepts_dataset_only(self):
        Rule = self.after.apps.get_model("model_hub", "AutomationRule")
        self.assertEqual(Rule.objects.get(pk=self.legacy_id).destination, "queue")
        dataset_rule = Rule.objects.create(destination="dataset", dataset_id=self.dataset_id)
        self.assertIsNone(dataset_rule.queue_id)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Rule.objects.create(destination="queue", queue_id=None)

    def test_reverse_removes_queue_less_rules_and_receipts_before_not_null(self):
        Rule = self.after.apps.get_model("model_hub", "AutomationRule")
        Receipt = self.after.apps.get_model("model_hub", "AutomationRuleReceipt")
        dataset_rule = Rule.objects.create(destination="dataset", dataset_id=self.dataset_id)
        Receipt.objects.create(rule=dataset_rule)
        legacy_receipt = Receipt.objects.create(rule_id=self.legacy_id)
        # An attached rule keeps its legacy queue binding but is disabled.
        attached = Rule.objects.create(destination="dataset", dataset_id=self.dataset_id, queue_id=self.queue_id)
        self.reverse()
        LegacyRule = self.before.apps.get_model("model_hub", "AutomationRule")
        LegacyReceipt = self.before.apps.get_model("model_hub", "AutomationRuleReceipt")
        self.assertEqual(set(LegacyRule.objects.values_list("pk", flat=True)), {self.legacy_id, attached.pk})
        # The legacy schema would run it as a queue rule, so rollback disables it.
        self.assertIs(LegacyRule.objects.get(pk=attached.pk).enabled, False)
        self.assertIs(LegacyRule.objects.get(pk=self.legacy_id).enabled, True)
        self.assertEqual(list(LegacyReceipt.objects.values_list("pk", flat=True)), [legacy_receipt.pk])
        self.assertTrue(self.before.apps.get_model("model_hub", "Dataset").objects.filter(pk=self.dataset_id).exists())
        with self.assertRaises(IntegrityError), transaction.atomic():
            LegacyRule.objects.create(queue_id=None)

    def test_reverse_without_dataset_rules_preserves_queue_data(self):
        self.reverse()
        self.assertEqual(self.before.apps.get_model("model_hub", "AutomationRule").objects.get().pk, self.legacy_id)


if __name__ == "__main__":
    main()
