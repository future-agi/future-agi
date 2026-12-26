"""Service-free regression tests for the owned-session JUnit acceptance gate."""

import ast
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

    def test_conftest_collects_exactly_the_manifest_modules(self):
        # Every other pytest run leaves these modules uncollected (root
        # conftest), so the manifest and that list must name the same files.
        manifest = Path(__file__).with_name("owned-session-modules.txt")
        conftest = Path(__file__).resolve().parent.parent / "conftest.py"
        (value,) = [
            node.value
            for node in ast.parse(conftest.read_text()).body
            if isinstance(node, ast.Assign)
            and [getattr(t, "id", None) for t in node.targets]
            == ["OWNED_SESSION_MODULES"]
        ]
        self.assertEqual(
            set(ast.literal_eval(value.args[0])),
            set(manifest.read_text().splitlines()),
        )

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

    def assert_check_error(self, suite, expected):
        with self.assertRaises(ValueError) as ctx:
            check(suite)
        self.assertEqual(str(ctx.exception), expected)

    def test_deficit_only(self):
        module, count = next(iter(EXPECTED.items()))
        suite = passing_report()
        suite.remove(suite[0])
        self.assert_check_error(
            suite, f"{module}: expected {count} passed cases, got {count - 1}"
        )

    def test_surplus_only(self):
        module, count = list(EXPECTED.items())[-1]
        suite = passing_report()
        ET.SubElement(
            suite, "testcase", classname=module + ".TestSuite", name="test_extra"
        )
        self.assert_check_error(
            suite, f"{module}: expected {count} passed cases, got {count + 1}"
        )

    def test_module_absent(self):
        for module, count in EXPECTED.items():
            with self.subTest(module=module):
                suite = passing_report()
                for case in list(suite):
                    if case.get("classname").startswith(module + "."):
                        suite.remove(case)
                self.assert_check_error(
                    suite, f"{module}: expected {count} passed cases, got 0"
                )

    def test_empty_suite(self):
        module, count = next(iter(EXPECTED.items()))
        self.assert_check_error(
            ET.Element("testsuite"),
            f"{module}: expected {count} passed cases, got 0",
        )

    def test_bad_classname(self):
        module = next(iter(EXPECTED))
        for classname, name in (
            ("tracer.tests.test_unlisted", "test_0"),
            # Shares a manifest module's prefix but not its dotted boundary.
            (module + "X.TestSuite", "test_0"),
            (module.rsplit(".", 1)[0], "test_0"),
            ("", "test_0"),
            (module + ".TestSuite", ""),
        ):
            with self.subTest(classname=classname, name=name):
                suite = passing_report()
                ET.SubElement(suite, "testcase", classname=classname, name=name)
                self.assert_check_error(
                    suite, f"Unexpected session case: {classname}::{name}"
                )


if __name__ == "__main__":
    unittest.main()
