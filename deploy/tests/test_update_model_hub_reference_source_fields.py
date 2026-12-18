"""The model_hub fixtures the shipping rehearsal runs write only source fields.

The fixtures in scripts/update_rehearsal_model_hub_reference.py write Dataset,
Column, Row and Cell rows with the field lists in _MODEL_HUB_SOURCE_FIELDS.
The source release writes those rows before the upgrade, so each list must
match the model as every supported source release declares it. The other
models in that map live in other files and are not checked here.
"""

from __future__ import annotations

import ast
import subprocess
import unittest

from scripts import update_rehearsal_model_hub_reference as reference

# Fields BaseModel declares, which the model classes do not list themselves.
BASE_FIELDS = frozenset({"created_at", "updated_at", "deleted", "deleted_at"})
MODELS_PATH = "futureagi/model_hub/models/develop_dataset.py"
MODELS = ("Dataset", "Column", "Row", "Cell")


def declared_fields(source: str, names) -> dict:
    """The fields each named model class assigns in its own body."""
    found = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.ClassDef) and node.name in names:
            found[node.name] = {
                stmt.targets[0].id
                for stmt in node.body
                if isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            }
    return found


class ModelHubReferenceSourceFieldsTests(unittest.TestCase):
    def test_source_fields_match_supported_release_models(self):
        from deploy.tests.test_update_usage_reference import REVISIONS, ROOT

        expected = {
            name: set(reference._MODEL_HUB_SOURCE_FIELDS[name]) - BASE_FIELDS
            for name in MODELS
        }
        for revision in REVISIONS + ("HEAD",):
            source = subprocess.check_output(
                ["git", "-C", str(ROOT), "show", f"{revision}:{MODELS_PATH}"],
                text=True,
            )
            found = declared_fields(source, expected)
            with self.subTest(revision=revision):
                if revision == "HEAD":
                    # The current release may add fields the source lacks.
                    self.assertEqual(set(found), set(expected))
                    for name, fields in expected.items():
                        self.assertLessEqual(fields, found[name])
                else:
                    self.assertEqual(found, expected)


if __name__ == "__main__":
    unittest.main()
