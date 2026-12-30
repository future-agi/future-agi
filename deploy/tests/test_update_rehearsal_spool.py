"""Daemon-free tests for the collector dead-letter (`shared_files`) witness."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.update_rehearsal_spool import (
    DEAD_LETTER_FILE, MAX_RECORD_BYTES, MAX_RECORDS, NAMESPACE_KEY, SCAN_PROGRAM, UNENCODABLE_KEY,
    DeadLetterWitness, DeadLetterWitnessError, undeliverable_spans,
)

NAMESPACE = "fagi-upd-e2e-driver-m1-source-0123456789ab"
TRACE = "22222222-2222-4222-8222-222222222222"
OTHER_TRACE = "33333333-3333-4333-8333-333333333333"
SPAN = "2222222222222222"
PROJECT = "11049f35-c7de-4504-a195-7bcc42f00ee8"
ORGANIZATION = "00000000-0000-4000-8000-000000000001"


def record(**changes):
    """One line as fi-collector wrote it for undeliverable_spans() against TrajectDB v1.14.2."""
    row = {
        "_dead_letter_reason": "unencodable: non-finite number or unsupported value replaced with null in resource_attrs",
        "_version": 1798610345081519000, "attributes": {}, "attributes_extra": {}, "attrs_bool": {},
        "attrs_number": {}, "attrs_string": {NAMESPACE_KEY: NAMESPACE}, "end_time": "2026-12-30 05:59:05.050000",
        "end_user_id": None, "environment": "default", "events": [], "id": SPAN, "is_deleted": 0,
        "latency_ms": 50, "name": NAMESPACE, "org_id": ORGANIZATION, "project_id": PROJECT,
        "resource_attrs": {"fi.org_id": ORGANIZATION, "fi.project_id": PROJECT, "project_name": NAMESPACE,
                           "project_type": "observe", UNENCODABLE_KEY: None, "service.name": NAMESPACE},
        "service_name": NAMESPACE, "start_time": "2026-12-30 05:59:05.000000", "status": "OK", "trace_id": TRACE,
    }
    row.update(changes)
    return json.dumps(row, separators=(",", ":")).encode() + b"\n"


class FakeDriver:
    project = "fagi-upd-e2e-driver-m1-aaaaaaaaaaaa"

    def __init__(self, *lines):
        self.lines = list(lines)
        self.stored = 0
        self.scans = []
        self.queries = []

    def app_python(self, source, argument):
        if source != SCAN_PROGRAM:
            raise AssertionError("unexpected product operation")
        self.scans.append(argument)
        needle = argument["trace_id"].encode()
        return [base64.b64encode(line).decode("ascii") for line in self.lines if needle in line]

    def trajectdb(self, sql, *, params=None):
        self.queries.append((sql, params))
        # TrajectDB quotes 64-bit integers in JSON.
        return [{"spans": str(self.stored)}]


def capture(witness, label="source", **changes):
    values = dict(namespace=NAMESPACE, trace_id=TRACE, span_id=SPAN, project_id=PROJECT)
    values.update(changes)
    return witness.capture(label, **values)


def scan(root, trace_id=TRACE):
    """Run the shipped program itself; only its fixed path points into a private directory."""
    source = SCAN_PROGRAM.replace(DEAD_LETTER_FILE, str(root / "dead_letter.jsonl"))
    return subprocess.run([sys.executable, "-I", "-c", source], input=json.dumps({"trace_id": trace_id}),
                          capture_output=True, text=True, timeout=30, check=False)


class DeadLetterWitnessTests(unittest.TestCase):
    def test_witness_is_the_collectors_exact_record_and_only_that_span(self):
        raw = record()
        driver = FakeDriver(record(trace_id=OTHER_TRACE), raw)
        witness = DeadLetterWitness(driver)
        expected = {"domain": "shared_files", "origin": "collector_dead_letter",
                    "identity": DEAD_LETTER_FILE + "#" + TRACE + "/" + SPAN,
                    "payload_sha256": hashlib.sha256(raw).hexdigest()}
        self.assertEqual(capture(witness), expected)
        # Later records of other spans and a grown file do not change the evidence.
        driver.lines.append(record(trace_id=OTHER_TRACE, _dead_letter_reason=None))
        self.assertEqual(witness.read("source"), expected)
        self.assertEqual({row["trace_id"] for row in driver.scans}, {TRACE})
        self.assertEqual({params["trace"] for _, params in driver.queries}, {TRACE})

    def test_a_record_of_another_tenant_span_or_reason_is_not_the_witness(self):
        changes = (
            dict(attrs_string={NAMESPACE_KEY: "other-tenant"}), dict(attrs_string=None), dict(id="3" * 16),
            dict(project_id=OTHER_TRACE), dict(_dead_letter_reason=None), dict(_dead_letter_reason=7),
            # An unreachable store leaves records without this reason. They are replayed, not kept.
            dict(_dead_letter_reason="connection refused"),
        )
        for change in changes:
            with self.subTest(change=change), \
                 self.assertRaisesRegex(DeadLetterWitnessError, "not the collector's"):
                capture(DeadLetterWitness(FakeDriver(record(**change))))
        for raw in (b"{" + TRACE.encode() + b"\n", record()[:-2] + b',"id":"' + SPAN.encode() + b'"}\n',
                    b"\xff" + record(), b"[" + record()[:-1] + b"]\n",
                    record(name="x" * MAX_RECORD_BYTES)):
            with self.subTest(raw=raw[:24]), self.assertRaisesRegex(DeadLetterWitnessError, "not the collector's"):
                capture(DeadLetterWitness(FakeDriver(raw)))

    def test_capture_waits_for_the_collectors_batch_and_then_refuses(self):
        driver = FakeDriver()
        witness = DeadLetterWitness(driver)

        def arrive(_seconds):
            driver.lines.append(record())

        with patch("scripts.update_rehearsal_spool.time.sleep", side_effect=arrive) as sleep:
            capture(witness)
        sleep.assert_called_once()
        with patch("scripts.update_rehearsal_spool.time.monotonic", side_effect=[0, 0, 61]), \
             patch("scripts.update_rehearsal_spool.time.sleep"), \
             self.assertRaisesRegex(DeadLetterWitnessError, "span is missing"):
            capture(DeadLetterWitness(FakeDriver()))

    def test_loss_change_and_duplication_after_capture_are_distinct_refusals(self):
        for lines, detail in (([], "span is missing"), ([record(status="ERROR")], "record changed"),
                              ([record(), record()], "ambiguous")):
            driver = FakeDriver(record())
            witness = DeadLetterWitness(driver)
            capture(witness)
            driver.lines = lines
            with self.subTest(detail=detail), self.assertRaisesRegex(DeadLetterWitnessError, detail):
                witness.read("source")
        with self.assertRaisesRegex(DeadLetterWitnessError, "ambiguous"):
            capture(DeadLetterWitness(FakeDriver(record(), record())))

    def test_a_span_that_trajectdb_also_holds_proves_nothing_about_app_data(self):
        driver = FakeDriver(record())
        driver.stored = 1
        with self.assertRaisesRegex(DeadLetterWitnessError, "also reached TrajectDB"):
            capture(DeadLetterWitness(driver))

    def test_an_unanswered_question_is_never_an_absence(self):
        def fails(*_args, **_kwargs):
            raise RuntimeError("PRIVATE RESPONSE")

        for method, answers, detail in (
                ("app_python", (fails, lambda *_a: None, lambda *_a: [1], lambda *_a: ["not base64!"],
                                lambda *_a: [""] * (MAX_RECORDS + 1)), "unavailable or unsupported"),
                ("trajectdb", (fails, lambda *_a, **_k: [], lambda *_a, **_k: [{"other": "0"}],
                               lambda *_a, **_k: [{"spans": None}]), "could not be asked")):
            for index, answer in enumerate(answers):
                driver = FakeDriver(record())
                witness = DeadLetterWitness(driver)
                capture(witness, "target")
                driver.lines = []
                with self.subTest(method=method, index=index), patch.object(driver, method, answer), \
                     self.assertRaisesRegex(DeadLetterWitnessError, detail) as caught:
                    witness.assert_absent("target")
                self.assertNotIn("PRIVATE", str(caught.exception))

    def test_absence_needs_both_the_file_and_trajectdb(self):
        for lines, stored, absent in (([record()], 0, False), ([], 1, False), ([], 0, True)):
            driver = FakeDriver(record())
            witness = DeadLetterWitness(driver)
            capture(witness, "target")
            driver.lines, driver.stored = lines, stored
            with self.subTest(lines=len(lines), stored=stored):
                self.assertIs(witness.assert_absent("target"), absent)

    def test_labels_and_identities_are_bounded_before_any_product_operation(self):
        driver = FakeDriver(record())
        witness = DeadLetterWitness(driver)
        for changes in (dict(namespace=""), dict(namespace="n" * 256), dict(namespace=1),
                        dict(trace_id=TRACE.replace("-", "")), dict(trace_id=None), dict(trace_id="*"),
                        dict(span_id="2" * 15), dict(span_id="Z" * 16), dict(project_id="default")):
            with self.subTest(changes=changes), self.assertRaisesRegex(DeadLetterWitnessError, "invalid"):
                capture(witness, **changes)
        for label in ("", "a b", 1, "x" * 65):
            with self.subTest(label=label), self.assertRaisesRegex(DeadLetterWitnessError, "label"):
                capture(witness, label)
        self.assertEqual((driver.scans, driver.queries), ([], []))
        capture(witness)
        with self.assertRaisesRegex(DeadLetterWitnessError, "duplicate"):
            capture(witness)
        for operation in (witness.read, witness.assert_absent):
            with self.assertRaisesRegex(DeadLetterWitnessError, "unknown"):
                operation("target")

    def test_only_an_owned_disposable_project_is_read(self):
        for project in ("futureagi", "fagi-upd-e2e-driver-m1-", None, "fagi-upd-e2e-other-aaaaaaaa"):
            driver = FakeDriver()
            driver.project = project
            with self.subTest(project=project), self.assertRaisesRegex(DeadLetterWitnessError, "disposable"):
                DeadLetterWitness(driver)
        driver = FakeDriver()
        driver.trajectdb = None
        with self.assertRaisesRegex(DeadLetterWitnessError, "fixed product operations"):
            DeadLetterWitness(driver)

    def test_the_request_differs_from_a_storable_span_only_in_one_resource_number(self):
        start = 1798610345000000000
        payload = undeliverable_spans(NAMESPACE, TRACE.replace("-", ""), SPAN, start)
        self.assertEqual(json.loads(json.dumps(payload, allow_nan=False)), payload)
        resource = payload["resourceSpans"][0]["resource"]["attributes"]
        numbers = [row for row in resource if "stringValue" not in row["value"]]
        self.assertEqual(numbers, [{"key": UNENCODABLE_KEY, "value": {"doubleValue": "NaN"}}])
        span, = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual((span["traceId"], span["spanId"], span["startTimeUnixNano"]),
                         (TRACE.replace("-", ""), SPAN, str(start)))
        self.assertEqual(span["attributes"], [{"key": NAMESPACE_KEY, "value": {"stringValue": NAMESPACE}}])

    def test_shipped_program_returns_whole_matching_lines(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(json.loads(scan(root).stdout), [])  # a collector that never failed has no file
            path = root / "dead_letter.jsonl"
            path.write_bytes(record(trace_id=OTHER_TRACE) + record())
            path.chmod(0o600)
            rows = json.loads(scan(root).stdout)
            self.assertEqual([base64.b64decode(row) for row in rows], [record()])

    def test_shipped_program_refuses_an_unsupported_file_and_an_unbounded_answer(self):
        def plain(path):
            path.write_bytes(record())
            path.chmod(0o600)

        def linked(path):
            plain(path.with_name("real"))
            path.symlink_to(path.with_name("real"))

        def hardlinked(path):
            plain(path)
            os.link(path, path.with_name("second"))

        def open_to_others(path):
            plain(path)
            path.chmod(0o644)

        def many(path):
            path.write_bytes(record() * (MAX_RECORDS + 1))
            path.chmod(0o600)

        def long(path):
            path.write_bytes(record(name="x" * MAX_RECORD_BYTES))
            path.chmod(0o600)

        def torn(path):
            path.write_bytes(record()[:-1])
            path.chmod(0o600)

        for prepare in (linked, hardlinked, open_to_others, Path.mkdir, os.mkfifo, many, long, torn):
            with self.subTest(prepare=prepare.__name__), tempfile.TemporaryDirectory() as temporary:
                prepare(Path(temporary) / "dead_letter.jsonl")
                done = scan(Path(temporary))
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(done.stdout, "")

    def test_reading_never_changes_the_captured_evidence(self):
        driver = FakeDriver(record())
        witness = DeadLetterWitness(driver)
        first = capture(witness)
        before = copy.deepcopy(witness._captures)
        witness.read("source")["payload_sha256"] = "changed"
        self.assertEqual(witness._captures, before)
        self.assertEqual(witness.read("source"), first)


if __name__ == "__main__":
    unittest.main()
