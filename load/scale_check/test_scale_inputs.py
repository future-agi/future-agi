"""The run bundle is read strictly: a file in the wrong shape stops the check with a named code
instead of letting a missing number pass as zero."""

import json
import pathlib
import tempfile
import unittest

import scale_fixtures as fx
import scale_inputs as inputs


class LoadBundle(unittest.TestCase):
    def roundtrip(self, b):
        with tempfile.TemporaryDirectory() as tmp:
            fx.write_bundle(tmp, b)
            return inputs.load_bundle(tmp)

    def test_a_complete_bundle_for_every_journey_loads(self):
        for journey in fx.JOURNEYS:
            with self.subTest(journey=journey):
                got = self.roundtrip(fx.bundle(journey))
                self.assertEqual(got["run"]["journey"], journey)
                self.assertEqual(got["drain"]["journey"], journey)

    def code(self, b, **kw):
        with self.assertRaises(inputs.InputError) as caught:
            if kw.get("raw"):
                with tempfile.TemporaryDirectory() as tmp:
                    fx.write_bundle(tmp, b)
                    for name, text in kw["raw"].items():
                        (pathlib.Path(tmp) / name).write_text(text)
                    inputs.load_bundle(tmp)
            else:
                self.roundtrip(b)
        return caught.exception.code

    def test_a_missing_file_names_the_file(self):
        b = fx.bundle("j1")
        del b["load"]
        with self.assertRaises(inputs.InputError) as caught:
            self.roundtrip(b)
        self.assertEqual(caught.exception.code, "missing_file")
        self.assertIn("load.json", str(caught.exception))

    def test_a_missing_probe_file_is_allowed(self):
        b = fx.bundle("j1")
        del b["probes"]
        self.assertIsNone(self.roundtrip(b).get("probes"))

    def test_json_that_does_not_parse_is_refused(self):
        self.assertEqual(
            self.code(fx.bundle("j1"), raw={"load.json": "{not json"}), "bad_json"
        )

    def test_a_wrong_schema_version_is_refused(self):
        self.assertEqual(
            self.code(fx.mutate(fx.bundle("j1"), "load.schema", "scale-load/2")),
            "bad_schema",
        )

    def test_an_unknown_journey_is_refused(self):
        b = fx.bundle("j1")
        for part in ("run", "load", "drain"):
            b[part]["journey"] = "j9"
        self.assertEqual(self.code(b), "unknown_journey")

    def test_files_that_disagree_on_the_journey_are_refused(self):
        self.assertEqual(
            self.code(fx.mutate(fx.bundle("j1"), "drain.journey", "j2")),
            "journey_mismatch",
        )

    def test_numbers_must_be_numbers_not_strings(self):
        self.assertEqual(
            self.code(
                fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.0.p95_ms", "200")
            ),
            "bad_value",
        )

    def test_a_negative_count_is_refused(self):
        self.assertEqual(
            self.code(
                fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.0.count", -1)
            ),
            "bad_value",
        )

    def test_a_boolean_is_not_a_number(self):
        self.assertEqual(
            self.code(fx.mutate(fx.bundle("j1"), "drain.in_flight", True)), "bad_value"
        )

    def test_a_row_without_a_known_class_is_refused(self):
        self.assertEqual(
            self.code(
                fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.0.class", "fast")
            ),
            "bad_value",
        )

    def test_a_run_outcome_must_be_known(self):
        self.assertEqual(
            self.code(fx.mutate(fx.bundle("j1"), "run.outcome", "sort of done")),
            "bad_value",
        )

    def test_a_missing_required_key_names_the_key(self):
        b = fx.bundle("j1")
        del b["resources"]["postgres"]["total_connections_peak"]
        with self.assertRaises(inputs.InputError) as caught:
            self.roundtrip(b)
        self.assertEqual(caught.exception.code, "bad_value")
        self.assertIn("total_connections_peak", str(caught.exception))

    def test_every_drain_count_is_required(self):
        for field in ("in_flight", "failed_count", "reaped_count", "total_terminal"):
            with self.subTest(field=field):
                b = fx.bundle("j1")
                del b["drain"][field]
                with self.assertRaises(inputs.InputError) as caught:
                    self.roundtrip(b)
                self.assertEqual(caught.exception.code, "bad_value")
                self.assertIn(field, str(caught.exception))

    def test_an_old_drain_file_that_names_failed_unexpected_is_refused(self):
        b = fx.bundle("j1")
        b["drain"]["failed_unexpected"] = b["drain"].pop("failed_count")
        with self.assertRaises(inputs.InputError) as caught:
            self.roundtrip(b)
        self.assertIn("failed_count", str(caught.exception))

    def test_an_interrupted_run_needs_only_the_run_file(self):
        b = fx.bundle("j1")
        b["run"]["outcome"] = "interrupted"
        b["run"]["exit_code"] = 75
        with tempfile.TemporaryDirectory() as tmp:
            fx.write_bundle(tmp, {"run": b["run"]})
            got = inputs.load_bundle(tmp)
        self.assertEqual(got["run"]["outcome"], "interrupted")
        self.assertNotIn("load", got)

    def test_exit_code_75_with_a_completed_outcome_is_refused(self):
        self.assertEqual(
            self.code(fx.mutate(fx.bundle("j1"), "run.exit_code", 75)), "bad_value"
        )

    def test_a_failed_run_needs_only_the_run_file_and_accepts_partial_files(self):
        b = fx.bundle("j1")
        b["run"]["outcome"] = "failed"
        b["run"]["exit_code"] = 3
        b["run"]["reason"] = (
            "locust exited 2 (failed stop checks: j1_completed_job_required)"
        )
        with tempfile.TemporaryDirectory() as tmp:
            fx.write_bundle(tmp, {"run": b["run"]})
            got = inputs.load_bundle(tmp)
        self.assertEqual(got["run"]["outcome"], "failed")
        self.assertEqual(got["run"]["exit_code"], 3)
        self.assertNotIn("load", got)
        self.assertNotIn("drain", got)

        with tempfile.TemporaryDirectory() as tmp:
            fx.write_bundle(tmp, {"run": b["run"], "load": b["load"]})
            got_partial = inputs.load_bundle(tmp)
        self.assertIn("load", got_partial)
        self.assertNotIn("drain", got_partial)

    def test_failed_outcome_requires_nonzero_non_interrupted_exit_code(self):
        for bad_code in (0, 75):
            with self.subTest(exit_code=bad_code):
                b = fx.bundle("j1")
                b["run"]["outcome"] = "failed"
                b["run"]["exit_code"] = bad_code
                self.assertEqual(self.code(b), "bad_value")

    def test_failed_run_rejects_non_string_reason_and_partial_journey_mismatch(self):
        b = fx.bundle("j1")
        b["run"]["outcome"] = "failed"
        b["run"]["exit_code"] = 3
        b["run"]["reason"] = 123
        self.assertEqual(self.code({"run": b["run"]}), "bad_value")

        b2 = fx.bundle("j1")
        b2["run"]["outcome"] = "failed"
        b2["run"]["exit_code"] = 3
        b2["run"]["reason"] = None
        with tempfile.TemporaryDirectory() as tmp:
            fx.write_bundle(tmp, {"run": b2["run"]})
            got = inputs.load_bundle(tmp)
        self.assertIsNone(got["run"]["reason"])

        b3 = fx.bundle("j1")
        b3["run"]["outcome"] = "failed"
        b3["run"]["exit_code"] = 3
        b3["load"]["journey"] = "j2"
        with tempfile.TemporaryDirectory() as tmp:
            fx.write_bundle(tmp, {"run": b3["run"], "load": b3["load"]})
            with self.assertRaises(inputs.InputError) as caught:
                inputs.load_bundle(tmp)
        self.assertEqual(caught.exception.code, "journey_mismatch")

    def test_the_bundle_folder_must_exist(self):
        with self.assertRaises(inputs.InputError) as caught:
            inputs.load_bundle("/nonexistent/scale/run")
        self.assertEqual(caught.exception.code, "missing_file")

    def test_the_error_text_never_echoes_file_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx.write_bundle(tmp, fx.bundle("j1"))
            (pathlib.Path(tmp) / "load.json").write_text(
                json.dumps({"schema": "scale-load/1", "secret": "tok-123"})
            )
            with self.assertRaises(inputs.InputError) as caught:
                inputs.load_bundle(tmp)
        self.assertNotIn("tok-123", str(caught.exception))


class Edges(unittest.TestCase):
    def roundtrip(self, b):
        with tempfile.TemporaryDirectory() as tmp:
            fx.write_bundle(tmp, b)
            return inputs.load_bundle(tmp)

    def code(self, b):
        with self.assertRaises(inputs.InputError) as caught:
            self.roundtrip(b)
        return caught.exception.code

    def test_an_empty_run_folder_says_the_run_file_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(inputs.InputError) as caught:
                inputs.load_bundle(tmp)
        self.assertEqual(caught.exception.code, "missing_file")

    def test_unlabelled_runs_still_load_so_a_lock_can_name_the_problem(self):
        b = fx.bundle("j1")
        for key in ("head", "implementation", "version"):
            b["run"][key] = ""
        self.assertEqual(self.roundtrip(b)["run"]["implementation"], "")

    def test_names_and_routes_may_not_be_empty(self):
        self.assertEqual(
            self.code(fx.mutate(fx.bundle("j1"), "run.run_id", "")), "bad_value"
        )
        self.assertEqual(
            self.code(fx.mutate(fx.bundle("j1"), "probes.route", "")), "bad_value"
        )

    def test_numbers_must_be_finite_and_not_negative(self):
        self.assertEqual(
            self.code(
                fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.0.p95_ms", -1.0)
            ),
            "bad_value",
        )
        self.assertEqual(
            self.code(
                fx.mutate(
                    fx.bundle("j1"), "load.phases.hold.requests.0.p95_ms", float("nan")
                )
            ),
            "bad_value",
        )
        self.assertEqual(
            self.code(
                fx.mutate(
                    fx.bundle("j1"), "load.phases.hold.requests.0.p95_ms", float("inf")
                )
            ),
            "bad_value",
        )


if __name__ == "__main__":
    unittest.main()
