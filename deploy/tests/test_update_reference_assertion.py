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
from scripts import update_rehearsal_call_snapshot_reference as call_snapshot
from scripts import update_rehearsal_eval_task_reference as eval_task
from scripts import update_rehearsal_investigation_reference as investigation
from scripts import update_rehearsal_shipping as shipping
from scripts import update_rehearsal_test_execution_reference as test_execution
from scripts import update_rehearsal_trace_reference as trace

# (family, the program that runs its shape check, its reviewed inventory)
FAMILY_PROGRAMS = (
    (
        "error_feed",
        shipping.ERROR_FEED_REFERENCE_PREPARE,
        shipping.ERROR_FEED_REFERENCE_INVENTORY,
    ),
    ("eval_task", eval_task.PREPARE, eval_task.EVAL_TASK_REFERENCE_INVENTORY),
    (
        "investigation",
        investigation.PLAIN_PREPARE,
        investigation.INVESTIGATION_REFERENCE_INVENTORY,
    ),
    ("call_snapshot", call_snapshot.PREPARE, call_snapshot.SNAPSHOT_INVENTORY),
    ("test_execution", test_execution.PREPARE, test_execution.TEST_EXECUTION_INVENTORY),
    (
        "call_execution",
        test_execution.CALL_PREPARE,
        test_execution.CALL_EXECUTION_INVENTORY,
    ),
    ("trace", trace.PREPARE, trace.TRACE_REFERENCE_INVENTORY),
)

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

    def test_each_family_shape_check_assert_is_recorded_from_its_program(self):
        # Every family embeds the shared shape check; both of its asserts must be
        # recorded in full from the program that family runs.
        for family, program, models in FAMILY_PROGRAMS:
            name, shapes = next(iter(models.items()))
            field = sorted({n for names in shapes.values() for n in names})[0]
            for message in (
                family + "_reference: field inventory drift " + name,
                family
                + "_reference: unwritten field without default "
                + name
                + "."
                + field,
            ):
                with self.subTest(family=family, message=message):
                    stderr = traceback_ending("AssertionError: " + message)
                    self.assertEqual(self.recorded(stderr, program), message)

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
