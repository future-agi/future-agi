"""``webhooks.core.b8intake`` against ``conformance/b8/fixtures.json``: every fixture's raw bytes, answered with the
status, code and field the contract pins. Standard library plus ``jsonschema``; no Django. Run from ``futureagi/``:
    python -m unittest webhooks.core.tests.test_b8intake_conformance
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from webhooks.core import b8intake

CONF = Path(__file__).resolve().parents[1] / "conformance"
FIXTURES = json.loads((CONF / "b8" / "fixtures.json").read_text(encoding="utf-8"))


class B8IntakeConformance(unittest.TestCase):
    def test_fixture_count(self):
        self.assertEqual(len(FIXTURES["fixtures"]), 38)

    def test_every_fixture_gets_its_pinned_answer(self):
        for fixture in FIXTURES["fixtures"]:
            with self.subTest(fixture=fixture["file"], step=fixture["step"]):
                raw = (CONF / fixture["file"]).read_bytes()
                notice, error = b8intake.validate_notice(raw)
                if fixture["expect"]["status"] == 202:
                    self.assertIsNone(error)
                    self.assertIsInstance(notice, dict)
                else:
                    self.assertIsNone(notice)
                    self.assertEqual(error.as_expected(), fixture["expect"])

    def test_errors_never_carry_notice_values(self):
        for fixture in FIXTURES["fixtures"]:
            if fixture["kind"] != "invalid":
                continue
            _, error = b8intake.validate_notice((CONF / fixture["file"]).read_bytes())
            self.assertLessEqual(len(error.message), 500)
            self.assertNotIn("http", error.message)

    def test_trailing_newline_is_not_the_end_of_a_pattern(self):
        raw = (CONF / "b8/valid/run-completed-api-whep.json").read_bytes()
        doc = json.loads(raw)
        doc["run"]["id"] = doc["run"]["id"] + "\n"
        _, error = b8intake.validate_notice(json.dumps(doc).encode())
        self.assertEqual(error.as_expected()["field"], "run.id")


if __name__ == "__main__":
    unittest.main()
