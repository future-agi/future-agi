"""Service-free regression tests for the owned-session JUnit acceptance gate."""

import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from check_owned_sessions import EXPECTED, check


def passing_report():
    suite = ET.Element("testsuite")
    for module, expected in EXPECTED.items():
        for index in range(expected):
            ET.SubElement(
                suite, "testcase", classname=module + ".TestSuite", name=f"test_{index}"
            )
    return suite


class OwnedSessionAcceptanceTest(unittest.TestCase):
    def test_all_manifest_modules_pass(self):
        manifest = Path(__file__).with_name("owned-session-modules.txt")
        modules = [
            path.removesuffix(".py").replace("/", ".")
            for path in manifest.read_text().splitlines()
        ]
        self.assertCountEqual(EXPECTED, modules)
        check(passing_report())

    def test_missing_case_even_with_unchanged_total(self):
        suite = passing_report()
        suite[0].set("classname", suite[-1].get("classname"))
        suite[0].set("name", "test_extra")
        with self.assertRaisesRegex(ValueError, "expected .* passed cases, got"):
            check(suite)

    def test_nonpassing_case_is_not_counted(self):
        for outcome in ("skipped", "failure", "error"):
            with self.subTest(outcome=outcome):
                suite = passing_report()
                ET.SubElement(suite[0], outcome)
                with self.assertRaisesRegex(ValueError, "did not pass"):
                    check(suite)

    def test_duplicate_cannot_substitute_for_lost_case(self):
        suite = passing_report()
        suite[1].set("name", suite[0].get("name"))
        with self.assertRaisesRegex(ValueError, "Duplicate session case"):
            check(suite)


if __name__ == "__main__":
    unittest.main()
