"""Run the existing parameterized regression's fixture path without app boot.

The real migration's destination constraint is evaluated by Django against SQLite
before the serializer spy can be called. Project/queue creation alone is stubbed.
"""
import ast
import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import TestCase, main
from unittest.mock import Mock, patch
import sys
import uuid

import django
from django.conf import settings
from django.db import models

settings.configure(DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}, INSTALLED_APPS=[])
django.setup()
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("actions_migration", ROOT / "migrations/0169_automation_rule_actions.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)
CONSTRAINT = next(op.constraint for op in migration.Migration.operations if getattr(getattr(op, "constraint", None), "name", None) == "automation_destination_present")


class QueueFixtureTests(TestCase):
    def setUp(self):
        self.created_rules = []
        def create_rule(**values):
            queue = values.get("queue")
            dataset = values.get("dataset")
            valid = CONSTRAINT.condition.check({
                "destination": values["destination"],
                "queue": models.Value(str(queue.pk) if queue else None, output_field=models.CharField()),
                "dataset": models.Value(str(dataset.pk) if dataset else None, output_field=models.CharField()),
            })
            self.assertTrue(valid, "fixture violates automation_destination_present before serializer validation")
            rule = SimpleNamespace(**values, refresh_from_db=lambda: None)
            self.created_rules.append(rule)
            return rule

        def model():
            return SimpleNamespace(no_workspace_objects=SimpleNamespace(create=lambda **kw: SimpleNamespace(pk=uuid.uuid4(), **kw)))
        self.namespace = {
            "SimpleNamespace": SimpleNamespace, "uuid": uuid,
            "Project": model(), "Dataset": model(), "Column": model(),
            "AnnotationQueue": model(),
            "AutomationRule": SimpleNamespace(no_workspace_objects=SimpleNamespace(create=create_rule)),
        }
        tree = ast.parse((ROOT / "tests/test_automation_rule_destinations.py").read_text())
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in {"world", "make_rule", "test_queue_endpoint_cannot_rebind_project_rule"}]
        for function in functions:
            function.decorator_list = []
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(ROOT / "tests/test_automation_rule_destinations.py"), "exec"), self.namespace)
        self.world = self.namespace["world"](object(), object(), object())
        self.serializer = Mock(return_value=SimpleNamespace(is_valid=lambda: False, errors={"conditions": "Project is locked"}))
        serializers = ModuleType("model_hub.serializers.annotation_queues")
        serializers.AutomationRuleSerializer = self.serializer
        self.patcher = patch.dict(sys.modules, {"model_hub.serializers.annotation_queues": serializers})
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def run_destination(self, destination):
        self.namespace["test_queue_endpoint_cannot_rebind_project_rule"](self.world, destination)
        self.serializer.assert_called_once()
        return self.created_rules[0]

    def test_queue_parameter_has_valid_same_project_queue_before_serializer(self):
        rule = self.run_destination("queue")
        self.assertIs(rule.queue.project, self.world.project)
        self.assertIs(rule.queue.organization, self.world.organization)
        self.assertIs(rule.queue.workspace, self.world.workspace)
        self.assertIs(rule.queue.created_by, self.world.user)

    def test_dataset_parameter_remains_queue_independent(self):
        rule = self.run_destination("dataset")
        self.assertIsNone(getattr(rule, "queue", None))
        self.assertIs(rule.dataset, self.world.dataset)


if __name__ == "__main__":
    main()
