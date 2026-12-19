"""A failed seed program names its own assert, in words of that program only.

Public diagnostics carry closed values. The assertion recorded for a failed
product operation is matched against the program that ran and copied from it,
never from the process output.
"""

import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from scripts import rehearse_update_compatibility as rehearsal
from scripts import update_rehearsal_shipping as shipping

PROGRAM = """
Group=apps.get_model('tracer','TraceErrorGroup')
assert rows, 'demo_reference: parent rows missing'
for model in (Group,):
    assert ok, 'demo_reference: field inventory drift '+model.__name__
assert ok, "demo_reference: missing index " + name + '.' + column
"""


def failed_operation(source, stderr, code=1):
    driver = object.__new__(shipping.ShippingRehearsal)
    driver.root = rehearsal.ROOT
    driver.installation = SimpleNamespace(
        containers=lambda: [{"id": "app-id", "service": "app"}],
        docker=["docker"],
        subprocess_env=dict,
    )
    driver.runner = mock.Mock(
        return_value=subprocess.CompletedProcess([], code, b"", stderr)
    )
    driver._diagnostic_data = {"product_operations": []}
    driver._collect_diagnostics = mock.Mock()
    driver.cleanup_verified = True
    with unittest.TestCase().assertRaises(RuntimeError):
        driver.app_python(source, {})
    return driver


def traceback_ending(line):
    return (
        'Traceback (most recent call last):\n  File "<string>", line 3, in <module>\n'
        + line
        + "\n"
    ).encode()


class ReferenceAssertionTests(unittest.TestCase):
    def recorded(self, stderr, source=PROGRAM):
        (entry,) = failed_operation(source, stderr).diagnostics()["product_operations"]
        self.assertEqual(entry["exit_code"], 1)
        return entry.get("assertion")

    def test_matching_line_records_the_literal_from_the_program(self):
        self.assertEqual(
            self.recorded(
                traceback_ending("AssertionError: demo_reference: parent rows missing")
            ),
            "demo_reference: parent rows missing",
        )

    def test_suffix_made_of_the_programs_words_is_kept(self):
        stderr = traceback_ending(
            "AssertionError: demo_reference: field inventory drift TraceErrorGroup"
        )
        self.assertEqual(
            self.recorded(stderr),
            "demo_reference: field inventory drift TraceErrorGroup",
        )
        stderr = traceback_ending(
            "AssertionError: demo_reference: missing index model.column"
        )
        self.assertEqual(
            self.recorded(stderr), "demo_reference: missing index model.column"
        )

    def test_suffix_with_any_other_word_records_the_literal_only(self):
        for suffix in (
            "10.0.0.5",
            "sk-live-0123",
            "TraceErrorGroup leaked",
            "TraceErrorGroup.password",
            "/etc/futureagi/secret",
            "TraceErrorGroup.",
            ".TraceErrorGroup",
            " TraceErrorGroup",
        ):
            with self.subTest(suffix=suffix):
                stderr = traceback_ending(
                    "AssertionError: demo_reference: field inventory drift " + suffix
                )
                self.assertEqual(
                    self.recorded(stderr), "demo_reference: field inventory drift"
                )

    def test_a_line_that_only_resembles_a_message_records_nothing(self):
        for stderr in (
            traceback_ending("AssertionError: demo_reference: parent rows gone"),
            traceback_ending("AssertionError: other_reference: parent rows missing"),
            traceback_ending("ValueError: demo_reference: parent rows missing"),
            traceback_ending("AssertionError: demo_reference: parent rows missing")
            + b"Fatal: later line\n",
            traceback_ending("AssertionError: "),
            b"",
            b"\xff\xfe AssertionError: demo_reference: parent rows missing",
        ):
            with self.subTest(stderr=stderr):
                self.assertIsNone(self.recorded(stderr))

    def test_the_failed_error_feed_drift_assert_names_its_model(self):
        stderr = traceback_ending(
            "AssertionError: error_feed_reference: field inventory drift TraceErrorGroup"
        )
        self.assertEqual(
            self.recorded(stderr, shipping.ERROR_FEED_REFERENCE_PREPARE),
            "error_feed_reference: field inventory drift TraceErrorGroup",
        )

    def test_publication_drops_an_assertion_the_program_cannot_produce(self):
        driver = failed_operation(
            PROGRAM,
            traceback_ending("AssertionError: demo_reference: parent rows missing"),
        )
        (entry,) = driver._diagnostic_data["product_operations"]
        self.assertEqual(entry["assertion"], "demo_reference: parent rows missing")
        for forged in (
            "demo_reference: parent rows missing 10.0.0.5",
            "free text",
            7,
            None,
            "demo_reference: field inventory drift sk-live",
        ):
            with self.subTest(forged=forged):
                entry["assertion"] = forged
                (published,) = driver.diagnostics()["product_operations"]
                self.assertNotIn("assertion", published)
                self.assertEqual(published["stderr_class"], "other")


if __name__ == "__main__":
    unittest.main()
