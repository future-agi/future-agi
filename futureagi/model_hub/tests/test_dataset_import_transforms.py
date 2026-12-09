"""Pure transform contract tests; run with unittest without Django setup."""

import copy
import unittest

from model_hub.services.file_import_transforms import (
    transform_records,
    validate_import_options,
)


class ImportOptionsTests(unittest.TestCase):
    def test_defaults_are_explicit_booleans(self):
        self.assertEqual(
            validate_import_options({}), {"flatten": False, "parse_json": False}
        )
        self.assertEqual(
            validate_import_options({"flatten": True}),
            {"flatten": True, "parse_json": False},
        )

    def test_only_objects_with_known_boolean_fields_are_accepted(self):
        for value in (None, [], "{}", 1, True, {"parseJson": True}, {"extra": False}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_import_options(value)
        for key in ("flatten", "parse_json"):
            for value in (None, "true", "false", 0, 1, [], {}):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    validate_import_options({key: value})

    def test_normalization_does_not_mutate_the_request(self):
        options = {"parse_json": True}
        normalized = validate_import_options(options)
        self.assertEqual(options, {"parse_json": True})
        normalized["parse_json"] = False
        self.assertTrue(options["parse_json"])


class TransformRecordsTests(unittest.TestCase):
    def test_options_off_preserve_exact_values(self):
        records = [{"name": "007", "payload": '{"score":2}', "nested": {"ok": True}}]
        self.assertEqual(transform_records(records, {}), records)

    def test_read_json_only_parses_top_level_container_strings(self):
        record = {
            "object": '﻿ {"score":2,"ok":true} ',
            "list": '["007",null]',
            "number": "42",
            "null": "null",
            "boolean": "true",
            "quoted": '"hello"',
            "invalid": "{oops}",
            "constant": "[NaN]",
            "nested": {"text": '["keep"]'},
        }
        self.assertEqual(
            transform_records([record], {"parse_json": True}),
            [{**record, "object": {"score": 2, "ok": True}, "list": ["007", None]}],
        )

    def test_parse_happens_before_unwrap_and_flatten(self):
        self.assertEqual(
            transform_records(
                [{"row": '{"input":{"text":"hello"},"expected":"007","tags":["a"]}'}],
                {"flatten": True, "parse_json": True},
            ),
            [{"input.text": "hello", "expected": "007", "tags": ["a"]}],
        )

    def test_flatten_depth_and_wrapper_limits_match_preview(self):
        record = {
            "row": {"entry": {"value": {"a": {"b": {"c": {"d": 4}}}, "id": "007"}}}
        }
        self.assertEqual(
            transform_records([record], {"flatten": True}),
            [{"a.b.c": {"d": 4}, "id": "007"}],
        )
        self.assertEqual(
            transform_records(
                [{"a": {"b": {"c": {"d": {"e": 5}}}}}], {"flatten": True}
            ),
            [{"e": 5}],
        )

    def test_empty_objects_and_lists_stay_values(self):
        self.assertEqual(
            transform_records(
                [{"empty": {}, "list": [{"a": 1}], "null": None}], {"flatten": True}
            ),
            [{"empty": {}, "list": [{"a": 1}], "null": None}],
        )

    def test_dotted_collisions_follow_preview_assignment_order(self):
        self.assertEqual(
            transform_records(
                [{"a.b": "first", "a": {"b": "last"}}], {"flatten": True}
            ),
            [{"a.b": "last"}],
        )

    def test_numeric_keys_follow_javascript_object_order(self):
        record = {"z": 0, "10": {"v": 10}, "2": {"v": 2}, "01": 1}
        self.assertEqual(
            list(transform_records([record], {"flatten": True})[0]),
            ["2.v", "10.v", "z", "01"],
        )

    def test_preview_toggles_do_not_mutate_source_records(self):
        records = [{"id": "007", "payload": '{"nested":{"score":3}}'}]
        before = copy.deepcopy(records)
        transform_records(records, {"flatten": True, "parse_json": True})
        self.assertEqual(records, before)
        self.assertEqual(transform_records(records, {}), before)

    def test_unsafe_integers_in_decoded_containers_are_refused(self):
        with self.assertRaisesRegex(ValueError, "quotes"):
            transform_records(
                [{"payload": '{"id":9007199254740993}'}], {"parse_json": True}
            )
        self.assertEqual(
            transform_records(
                [{"payload": '{"id":"9007199254740993"}'}], {"parse_json": True}
            ),
            [{"payload": {"id": "9007199254740993"}}],
        )


if __name__ == "__main__":
    unittest.main()
