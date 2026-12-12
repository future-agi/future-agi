"""Standalone ADD110 value and predicate-shape tests; no framework bootstrap.

Run this file with Python's unittest runner or directly. The ORM shape tests
use expression recorders, not Django or a database; they do not prove SQL
compilation or database execution. Database parity remains an integration gate.
"""

import importlib.util
import json
import re
import unittest
from collections import UserDict
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_HELPER_PATH = Path(__file__).resolve().parents[1] / "utils" / "late_span.py"
_SPEC = importlib.util.spec_from_file_location("_add110_late_span", _HELPER_PATH)
late_span = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(late_span)

_KEY = "fi.trial.after_deadline"
# STORAGE.json fixtureRecipe.requiredControls.accept/reject, in source order.
# Bound census sha256: 8d126c15253d1a9046f8a1f2f75a4db70c53387d3c5d14d66a2c4b1ccb2b633c.
_STORAGE_VALUES = (
    (True, True),
    ("true", True),
    (False, False),
    (None, False),
    (0, False),
    (1, False),
    (2, False),
    ("1", False),
    ("True", False),
    ("TRUE", False),
    (" true ", False),
    ("false", False),
    ([], False),
    ([True], False),
    ({}, False),
    ({"nested": True}, False),
)
_VALUES = _STORAGE_VALUES + (
    (-1, False),
    (1.0, False),
    ("true\n", False),
    ("", False),
    (b"true", False),
)


class _BrokenMapping(UserDict):
    def get(self, key, default=None):
        raise ValueError("unreadable attribute mapping")


class _BrokenSpan:
    @property
    def span_attributes(self):
        raise ValueError("unavailable span attributes")


class _TruthyValue:
    def __bool__(self):
        raise AssertionError("must not coerce attribute truthiness")

    def __eq__(self, other):
        raise AssertionError("must not compare an arbitrary attribute")


class _StringSubclass(str):
    def __eq__(self, other):
        raise AssertionError("must not invoke overridden string comparison")


class IsLateTests(unittest.TestCase):
    def test_contract_constants_and_public_names(self):
        self.assertEqual(late_span.LATE_SPAN_KEY, _KEY)
        self.assertEqual(late_span.SKIP_REASON, _KEY)
        self.assertEqual(
            set(late_span.__all__),
            {
                "LATE_SPAN_KEY",
                "SKIP_REASON",
                "is_late",
                "ch_late_predicate",
                "ch_not_late_predicate",
                "pg_late_q",
                "pg_not_late_q",
            },
        )

    def test_full_stored_value_matrix(self):
        for value, expected in _VALUES:
            with self.subTest(value=value):
                self.assertIs(late_span.is_late({_KEY: value}), expected)
                self.assertIs(late_span.is_late(UserDict({_KEY: value})), expected)

    def test_absent_and_non_mapping_inputs_never_raise(self):
        for attrs in ({}, None, True, 1, "true", [], object(), _BrokenMapping()):
            with self.subTest(kind=type(attrs).__name__):
                self.assertIs(late_span.is_late(attrs), False)
        self.assertIs(late_span.is_late(_BrokenSpan()), False)
        self.assertIs(late_span.is_late({_KEY: _TruthyValue()}), False)
        self.assertIs(late_span.is_late({_KEY: _StringSubclass("true")}), False)

    def test_only_literal_top_level_span_attribute(self):
        for field in (
            "metadata",
            "resource_attributes",
            "resource_attrs",
            "events",
            "span_events",
            "input.value",
            "output.value",
            "input",
            "output",
            "eval_attributes",
            "span_attributes",
            "attributes_extra",
            "attrs_bool",
        ):
            with self.subTest(field=field):
                self.assertIs(late_span.is_late({field: {_KEY: True}}), False)
        self.assertIs(
            late_span.is_late({"fi": {"trial": {"after_deadline": True}}}), False
        )

    def test_span_objects_read_only_canonical_bag(self):
        for value, expected in _VALUES:
            with self.subTest(value=value):
                self.assertIs(
                    late_span.is_late(
                        SimpleNamespace(
                            span_attributes={_KEY: value},
                            eval_attributes={_KEY: True},
                        )
                    ),
                    expected,
                )
                for row in (
                    {"eval_attributes": {_KEY: value}},
                    {"span_attributes": {}, "eval_attributes": {_KEY: value}},
                    {"span_attributes": None, "eval_attributes": {_KEY: value}},
                ):
                    self.assertIs(late_span.is_late(SimpleNamespace(**row)), False)
                    self.assertIs(late_span.is_late(row), False)

    def test_deprecated_object_property_is_never_accessed(self):
        class Span:
            legacy_reads = 0

            @property
            def eval_attributes(self):
                self.legacy_reads += 1
                return {_KEY: True}

        missing = Span()
        self.assertIs(late_span.is_late(missing), False)
        self.assertEqual(missing.legacy_reads, 0)
        for canonical in ({}, None, [], {_KEY: False}, {_KEY: True}):
            with self.subTest(canonical=canonical):
                span = Span()
                span.span_attributes = canonical
                expected = canonical == {_KEY: True}
                self.assertIs(late_span.is_late(span), expected)
                self.assertEqual(span.legacy_reads, 0)

    def test_populated_or_malformed_canonical_bag_blocks_legacy_marker(self):
        for canonical in ({_KEY: False}, {_KEY: None}, {"other": 1}, [], "{}", 0):
            with self.subTest(canonical=canonical):
                self.assertIs(
                    late_span.is_late(
                        SimpleNamespace(
                            span_attributes=canonical, eval_attributes={_KEY: True}
                        )
                    ),
                    False,
                )

    def test_no_input_mutation_or_sibling_substitution(self):
        root, late_child, sibling = {}, {_KEY: True}, {_KEY: False}
        self.assertEqual(
            [late_span.is_late(bag) for bag in (root, late_child, sibling)],
            [False, True, False],
        )
        self.assertEqual((root, late_child, sibling), ({}, {_KEY: True}, {_KEY: False}))


class ClickHouseShapeTests(unittest.TestCase):
    def test_v2_default_uses_only_canonical_typed_maps(self):
        sql, params = late_span.ch_late_predicate("s")
        self.assertEqual(
            sql,
            "COALESCE(((mapContains(`s`.attrs_bool, %(late_key)s) "
            "AND `s`.attrs_bool[%(late_key)s] = %(late_bool_one)s) OR "
            "(mapContains(`s`.attrs_string, %(late_key)s) "
            "AND `s`.attrs_string[%(late_key)s] = %(late_string_true)s)), 0)",
        )
        self.assertEqual(
            params,
            {"late_key": _KEY, "late_bool_one": 1, "late_string_true": "true"},
        )
        self.assertNotIn(_KEY, sql)
        for forbidden in (
            "attrs_number",
            "metadata",
            "resource_attrs",
            "attributes_extra",
            "eval_attributes",
            "span_attr_bool",
        ):
            self.assertNotIn(forbidden, sql)

    def test_explicit_v1_generation_never_references_v2_columns(self):
        sql, _ = late_span.ch_late_predicate(("s", "v1"))
        self.assertIn("mapContains(`s`.span_attr_bool, %(late_key)s)", sql)
        self.assertIn("`s`.span_attr_bool[%(late_key)s] = %(late_bool_one)s", sql)
        self.assertIn("mapContains(`s`.span_attr_str, %(late_key)s)", sql)
        self.assertIn("`s`.span_attr_str[%(late_key)s] = %(late_string_true)s", sql)
        self.assertNotIn("attrs_bool", sql)
        self.assertNotIn("attrs_string", sql)
        self.assertNotIn("span_attr_num", sql)

    def test_raw_v1_and_cdc_are_type_guarded_literal_key_lookups(self):
        for schema, column in (
            ("v1_raw", "span_attributes_raw"),
            ("cdc", "span_attributes"),
        ):
            with self.subTest(schema=schema):
                sql, params = late_span.ch_late_predicate(("s", schema))
                path = f"`s`.{column}, %(late_key)s"
                self.assertIn(f"JSONType({path}) = %(late_bool_type)s", sql)
                self.assertIn(f"JSONExtractBool({path}) = %(late_bool_one)s", sql)
                self.assertIn(f"JSONType({path}) = %(late_string_type)s", sql)
                self.assertIn(f"JSONExtractString({path}) = %(late_string_true)s", sql)
                self.assertEqual(params["late_bool_type"], "Bool")
                self.assertEqual(params["late_string_type"], "String")
                self.assertNotIn("eval_attributes", sql)
                self.assertNotIn("attributes_extra", sql)

    def test_all_schemas_bind_values_and_have_null_safe_complements(self):
        for schema in ("v2", "v1", "v1_raw", "cdc"):
            for alias in ("", "s", "spans_2"):
                with self.subTest(schema=schema, alias=alias):
                    source = (alias, schema)
                    sql, params = late_span.ch_late_predicate(source)
                    negative, negative_params = late_span.ch_not_late_predicate(source)
                    self.assertTrue(sql.startswith("COALESCE("))
                    self.assertTrue(sql.endswith(", 0)"))
                    self.assertEqual(negative, f"(NOT {sql})")
                    self.assertEqual(params, negative_params)
                    self.assertIsNot(params, negative_params)
                    self.assertEqual(set(re.findall(r"%\((\w+)\)s", sql)), set(params))
                    self.assertEqual(params["late_key"], _KEY)
                    self.assertNotIn(_KEY, sql)
                    self.assertNotIn("'true'", sql)

    def test_rejects_invalid_identifiers_and_unknown_storage_selectors(self):
        for alias in (
            None,
            1,
            "s; SELECT 1",
            "s--",
            "s.x",
            "s`",
            "s\n",
            " s",
            ("s", "unknown"),
            ("s", None),
            ("s", "v2", "extra"),
        ):
            with self.subTest(alias=alias):
                with self.assertRaises(ValueError):
                    late_span.ch_late_predicate(alias)
                with self.assertRaises(ValueError):
                    late_span.ch_not_late_predicate(alias)


class _Q:
    """Record Q composition without importing or emulating Django internals."""

    def __init__(self, *args, **kwargs):
        self.children = [*args, *sorted(kwargs.items())]
        self.connector = "AND"
        self.negated = False

    def _combine(self, other, connector):
        combined = _Q(self, other)
        combined.connector = connector
        return combined

    def __and__(self, other):
        return self._combine(other, "AND")

    def __or__(self, other):
        return self._combine(other, "OR")

    def __invert__(self):
        inverted = _Q(*self.children)
        inverted.connector = self.connector
        inverted.negated = not self.negated
        return inverted


class _Expression:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


class _Case(_Expression):
    pass


class _When(_Expression):
    pass


class _Value(_Expression):
    pass


class _BooleanField(_Expression):
    pass


def _recording_models_import(name, *args, **kwargs):
    if name != "django.db.models":
        raise AssertionError(f"unexpected framework import: {name}")
    return SimpleNamespace(
        Q=_Q, Case=_Case, When=_When, Value=_Value, BooleanField=_BooleanField
    )


def _leaves(node):
    for child in node.children:
        if isinstance(child, _Q):
            yield from _leaves(child)
        else:
            yield child


_MISSING = object()


def _sql_lookup(lookup, expected, row):
    """Small three-valued JSON lookup oracle, NOT an ORM/compiler substitute."""
    *parts, operation = lookup.split("__")
    value = row
    for part in parts:
        value = value.get(part, _MISSING) if isinstance(value, Mapping) else _MISSING
    if operation == "isnull":
        return (value is _MISSING) is expected
    if operation != "exact":
        raise AssertionError(f"unexpected lookup: {operation}")
    if value is _MISSING:
        return None
    return type(value) is type(expected) and value == expected


def _sql_q(node, row):
    values = []
    for child in node.children:
        if isinstance(child, _Q):
            values.append(_sql_q(child, row))
        elif isinstance(child, tuple):
            values.append(_sql_lookup(*child, row))
        else:
            raise AssertionError("only raw lookup Q nodes belong in this oracle")
    if node.connector == "AND":
        result = False if False in values else None if None in values else True
    else:
        result = True if True in values else None if None in values else False
    return (None if result is None else not result) if node.negated else result


def _storage_fixture_rows():
    """Direct stored values, not legacy decoder inputs or database fixtures."""
    for index, (value, expected) in enumerate(_STORAGE_VALUES):
        yield f"stored-value-{index}", {"span_attributes": {_KEY: value}}, expected
    yield "missing-bag", {}, False
    yield "null-bag", {"span_attributes": None}, False
    yield "absent-key", {"span_attributes": {}}, False
    yield (
        "nested-not-literal",
        {"span_attributes": {"fi": {"trial": {"after_deadline": True}}}},
        False,
    )
    for field in (
        "metadata",
        "resource_attributes",
        "resource_attrs",
        "events",
        "input.value",
        "output.value",
        "eval_attributes",
        "attributes_extra",
    ):
        marker = [{"attributes": {_KEY: True}}] if field == "events" else {_KEY: True}
        yield f"only-{field}", {"span_attributes": {}, field: marker}, False
    for index, canonical in enumerate((None, {_KEY: False}, {"other": 1}, [], "{}", 0)):
        yield (
            f"deprecated-with-canonical-{index}",
            {
                "span_attributes": canonical,
                "eval_attributes": {_KEY: True},
            },
            False,
        )
    yield "deprecated-without-canonical", {"eval_attributes": {_KEY: True}}, False
    yield (
        "nested-compatibility-only",
        {
            "span_attributes": {"eval_attributes": {_KEY: True}},
            "attributes_extra": {"eval_attributes": {_KEY: True}},
        },
        False,
    )
    for name, attributes, expected in (
        ("untagged-root", {}, False),
        ("tagged-child", {_KEY: True}, True),
        ("untagged-sibling", {_KEY: False}, False),
        ("ch-only-projection", {_KEY: True}, True),
        ("selected-version-set", {_KEY: True}, True),
        ("selected-version-cleared", {}, False),
        ("legacy-normalized-stored-bool", {_KEY: True}, True),
    ):
        yield name, {"span_attributes": attributes}, expected


def _project_ch_row(row):
    """Model canonical splitting; not the production adapter or latest resolver."""
    bag = row.get("span_attributes")
    bools, strings, numbers, overflow = {}, {}, {}, {}
    for key, value in bag.items() if isinstance(bag, Mapping) else ():
        if type(value) is bool:
            bools[key] = int(value)
        elif type(value) is str:
            strings[key] = value
        elif type(value) in (int, float):
            numbers[key] = value
        else:
            overflow[key] = value
    if "eval_attributes" in row:
        overflow["eval_attributes"] = row["eval_attributes"]
    raw = json.dumps(bag) if "span_attributes" in row else None
    return {
        **row,
        "attrs_bool": bools,
        "attrs_string": strings,
        "attrs_number": numbers,
        "attributes_extra": json.dumps({**row.get("attributes_extra", {}), **overflow}),
        "span_attr_bool": bools,
        "span_attr_str": strings,
        "span_attr_num": numbers,
        "span_attributes_raw": raw,
        "span_attributes": raw,
    }


class PostgresShapeTests(unittest.TestCase):
    def _build(self, function, prefix=""):
        with patch("builtins.__import__", side_effect=_recording_models_import):
            return function(prefix)

    def _condition(self, query):
        self.assertIsInstance(query, _Q)
        self.assertEqual(len(query.children), 1)
        case = query.children[0]
        self.assertIsInstance(case, _Case)
        self.assertIsInstance(case.kwargs["output_field"], _BooleanField)
        self.assertIs(case.kwargs["default"].args[0], False)
        self.assertEqual(len(case.args), 1)
        when = case.args[0]
        self.assertIsInstance(when, _When)
        self.assertIs(when.kwargs["then"].args[0], True)
        return when.args[0]

    def test_exact_json_types_literal_key_and_case_normalization(self):
        query = self._build(late_span.pg_late_q)
        condition = self._condition(query)
        lookups = list(_leaves(condition))
        self.assertEqual(
            lookups,
            [
                (f"span_attributes__{_KEY}__exact", True),
                (f"span_attributes__{_KEY}__exact", "true"),
            ],
        )
        self.assertIs(type(lookups[0][1]), bool)
        self.assertEqual(condition.connector, "OR")
        self.assertFalse(condition.negated)
        self.assertFalse(query.negated)
        self.assertTrue(self._build(late_span.pg_not_late_q).negated)

    def test_prefix_applies_to_every_lookup_and_both_polarities(self):
        for prefix in ("", "observation_span", "observation_span__", "trace__spans__"):
            expected = prefix if not prefix or prefix.endswith("__") else prefix + "__"
            for function in (late_span.pg_late_q, late_span.pg_not_late_q):
                with self.subTest(prefix=prefix, function=function.__name__):
                    condition = self._condition(self._build(function, prefix))
                    for lookup, _ in _leaves(condition):
                        self.assertTrue(lookup.startswith(expected))
                        field = lookup[len(expected) :].split("__")[0]
                        self.assertEqual(field, "span_attributes")

    def test_three_valued_null_matrix_ignores_deprecated_carriers(self):
        positive = self._build(late_span.pg_late_q)
        negative = self._build(late_span.pg_not_late_q)
        cases = [({}, False), ({"eval_attributes": {_KEY: True}}, False)]
        for value, expected in _VALUES:
            cases.append(({"span_attributes": {_KEY: value}}, expected))
            for canonical in ({}, None):
                cases.append(
                    (
                        {
                            "span_attributes": canonical,
                            "eval_attributes": {_KEY: value},
                        },
                        False,
                    )
                )
        for canonical in ({_KEY: False}, {_KEY: None}, {"other": 1}, [], "{}", 0):
            cases.append(
                ({"span_attributes": canonical, "eval_attributes": {_KEY: True}}, False)
            )
        for row, expected in cases:
            with self.subTest(row=row):
                for query in (positive, negative):
                    matched = _sql_q(self._condition(query), row) is True
                    result = not matched if query.negated else matched
                    self.assertIs(result, not expected if query.negated else expected)
                self.assertIs(late_span.is_late(SimpleNamespace(**row)), expected)

    def _ch_result(self, schema, row, negative=False):
        """Finite SQL oracle tied to the complete emitted SQL and parameters.

        This checks the specified predicate semantics, not ClickHouse execution.
        """
        function = (
            late_span.ch_not_late_predicate if negative else late_span.ch_late_predicate
        )
        sql, params = function(("", schema))
        expected_params = {
            "late_key": _KEY,
            "late_bool_one": 1,
            "late_string_true": "true",
        }
        if schema in ("v2", "v1"):
            bool_column, string_column = (
                ("attrs_bool", "attrs_string")
                if schema == "v2"
                else ("span_attr_bool", "span_attr_str")
            )
            predicate = (
                f"((mapContains({bool_column}, %(late_key)s) "
                f"AND {bool_column}[%(late_key)s] = %(late_bool_one)s) OR "
                f"(mapContains({string_column}, %(late_key)s) "
                f"AND {string_column}[%(late_key)s] = %(late_string_true)s))"
            )
            bools, strings = row[bool_column], row[string_column]
            matched = (_KEY in bools and bools[_KEY] == 1) or (
                _KEY in strings and strings[_KEY] == "true"
            )
        else:
            column = "span_attributes_raw" if schema == "v1_raw" else "span_attributes"
            expected_params.update(late_bool_type="Bool", late_string_type="String")
            predicate = (
                f"((JSONType({column}, %(late_key)s) = %(late_bool_type)s "
                f"AND JSONExtractBool({column}, %(late_key)s) = %(late_bool_one)s) OR "
                f"(JSONType({column}, %(late_key)s) = %(late_string_type)s "
                f"AND JSONExtractString({column}, %(late_key)s) = %(late_string_true)s))"
            )
            bag = json.loads(row[column]) if row[column] is not None else None
            value = bag.get(_KEY) if isinstance(bag, Mapping) else None
            matched = value is True or (type(value) is str and value == "true")
        positive = f"COALESCE({predicate}, 0)"
        self.assertEqual(sql, f"(NOT {positive})" if negative else positive)
        self.assertEqual(params, expected_params)
        return not matched if negative else matched

    def test_storage_fixture_backend_parity(self):
        positive = self._build(late_span.pg_late_q)
        negative = self._build(late_span.pg_not_late_q)
        for name, row, expected in _storage_fixture_rows():
            with self.subTest(fixture=name, row=row):
                self.assertIs(late_span.is_late(row.get("span_attributes")), expected)
                self.assertIs(late_span.is_late(SimpleNamespace(**row)), expected)
                # Mapping arguments are selected bags, not recursively searched rows.
                self.assertIs(late_span.is_late(row), False)
                for query in (positive, negative):
                    matched = _sql_q(self._condition(query), row) is True
                    result = not matched if query.negated else matched
                    self.assertIs(result, not expected if query.negated else expected)
                ch_row = _project_ch_row(row)
                for schema in ("v2", "v1", "v1_raw", "cdc"):
                    with self.subTest(schema=schema):
                        self.assertIs(self._ch_result(schema, ch_row), expected)
                        self.assertIs(
                            self._ch_result(schema, ch_row, negative=True), not expected
                        )

    def test_invalid_prefixes_fail_without_building_lookups(self):
        for prefix in (None, 1, "__", "s.x", "s;", "s\n", "s____x"):
            with self.subTest(prefix=prefix):
                with self.assertRaises(ValueError):
                    self._build(late_span.pg_late_q, prefix)


if __name__ == "__main__":
    unittest.main()
