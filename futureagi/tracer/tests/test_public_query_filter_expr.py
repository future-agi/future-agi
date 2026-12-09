"""Unit tests for the public Observe query grammar (filter / select / order).

The parser turns a LangSmith-style expression into a flat conjunction; the
translator maps it onto the canonical Observe filter DSL and validates the
result with the same bounded serializers the Observe list endpoints use.
"""

import pytest

from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.services.public_query.expression import (
    MAX_COMPARISONS,
    MAX_DEPTH,
    MAX_EXPRESSION_CHARS,
    MAX_LIST_VALUES,
    Comparison,
    PublicQueryError,
    parse_filter_expression,
)
from tracer.services.public_query.fields import (
    RUN_FIELDS,
    RUNS,
    THREADS,
    TRACES,
    parse_order,
    parse_select,
)
from tracer.services.public_query.translator import (
    compile_public_filter,
    translate_comparisons,
)

SESSION = "3f1c7a52-6c1e-4c39-9f69-7cfc9f3ac4c1"


def _leaf(column_id, filter_type, op, value, col_type="SYSTEM_METRIC"):
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": col_type,
            "filter_type": filter_type,
            "filter_op": op,
            "filter_value": value,
        },
    }


def _error(text, resource=RUNS):
    with pytest.raises(PublicQueryError) as excinfo:
        compile_public_filter(resource, text)
    return excinfo.value


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


class TestParser:
    def test_empty_expression_is_no_filter(self):
        assert parse_filter_expression(None) == []
        assert parse_filter_expression("") == []
        assert parse_filter_expression("   ") == []

    @pytest.mark.parametrize("op", ["eq", "neq", "gt", "gte", "lt", "lte", "contains"])
    def test_every_scalar_operator(self, op):
        assert parse_filter_expression(f'{op}(name, "x")') == [
            Comparison(op, "name", "x")
        ]

    def test_in_takes_a_list(self):
        assert parse_filter_expression('in(status, ["ERROR", "OK"])') == [
            Comparison("in", "status", ["ERROR", "OK"])
        ]

    def test_documented_example_flattens_in_order(self):
        parsed = parse_filter_expression(
            'and(eq(run_type, "llm"), gt(latency, 1000), contains(name, "chat"), '
            'in(status, ["ERROR","OK"]), eq(metadata.customer, "acme"), '
            'gte(start_time, "2026-11-01T00:00:00Z"))'
        )
        assert parsed == [
            Comparison("eq", "run_type", "llm"),
            Comparison("gt", "latency", 1000),
            Comparison("contains", "name", "chat"),
            Comparison("in", "status", ["ERROR", "OK"]),
            Comparison("eq", "metadata.customer", "acme"),
            Comparison("gte", "start_time", "2026-11-01T00:00:00Z"),
        ]

    def test_nested_and_is_flattened(self):
        parsed = parse_filter_expression(
            'and(eq(name, "a"), and(gt(cost, 0.5), and(lt(latency, -1e3))))'
        )
        assert parsed == [
            Comparison("eq", "name", "a"),
            Comparison("gt", "cost", 0.5),
            Comparison("lt", "latency", -1000.0),
        ]

    def test_literals(self):
        parsed = parse_filter_expression(
            "and(eq(error, true), eq(error, false), eq(attributes.k, null), "
            "eq(name, 'single \\'quoted\\''), eq(name, \"tab\\tnl\\n\\u00e9\"))"
        )
        assert [c.value for c in parsed] == [
            True,
            False,
            None,
            "single 'quoted'",
            "tab\tnl\né",
        ]

    def test_operator_names_are_case_insensitive(self):
        assert parse_filter_expression('AND(EQ(name, "x"))') == [
            Comparison("eq", "name", "x")
        ]

    def test_dotted_attribute_keys(self):
        parsed = parse_filter_expression(
            'eq(attributes.gen_ai.request.model, "gpt-4o")'
        )
        assert parsed == [Comparison("eq", "attributes.gen_ai.request.model", "gpt-4o")]

    @pytest.mark.parametrize("name", ["or", "not", "OR"])
    def test_or_and_not_are_rejected_clearly(self, name):
        with pytest.raises(PublicQueryError) as excinfo:
            parse_filter_expression(f'{name}(eq(name, "a"), eq(name, "b"))')
        assert excinfo.value.code == "unsupported_operator"
        assert "is not supported" in excinfo.value.message

    def test_or_nested_inside_and_is_rejected(self):
        with pytest.raises(PublicQueryError) as excinfo:
            parse_filter_expression('and(eq(name, "a"), or(eq(name, "b")))')
        assert excinfo.value.code == "unsupported_operator"

    @pytest.mark.parametrize(
        "text,fragment",
        [
            ('like(name, "a")', "Unknown operator"),
            ("eq(name)", "exactly two arguments"),
            ('eq(name, "a", "b")', "exactly two arguments"),
            ('eq("name", "a")', "must be a field name"),
            ("eq(name, other_field)", "must be a literal"),
            ('eq(name, eq(name, "a"))', "must be a literal"),
            ("in(status, [])", "non-empty list"),
            ('in(status, "OK")', "non-empty list"),
            ('eq(status, ["OK"])', "single value"),
            ('eq(name, "a") eq(name, "b")', "Expected"),
            ('eq(name, "a"', "Expected"),
            ('eq(name, "unterminated)', "Unexpected character"),
            ("eq(name, #)", "Unexpected character"),
            ("name", "Expected"),
            ('"just a string"', "function call"),
            ("and()", "at least one condition"),
            ('and(name, eq(name, "a"))', "must be a condition"),
            ('eq(name, "bad \\q escape")', "Invalid escape"),
            ("in(status, [eq(a, 1)])", "literals"),
        ],
    )
    def test_malformed_expressions(self, text, fragment):
        with pytest.raises(PublicQueryError) as excinfo:
            parse_filter_expression(text)
        assert fragment in excinfo.value.message
        assert excinfo.value.code in {"invalid_filter", "unsupported_operator"}

    def test_length_cap(self):
        text = 'eq(name, "' + "a" * MAX_EXPRESSION_CHARS + '")'
        with pytest.raises(PublicQueryError, match="exceeds"):
            parse_filter_expression(text)

    def test_condition_cap(self):
        text = "and(" + ", ".join(['eq(name, "a")'] * (MAX_COMPARISONS + 1)) + ")"
        with pytest.raises(PublicQueryError, match="at most"):
            parse_filter_expression(text)

    def test_depth_cap(self):
        text = "and(" * (MAX_DEPTH + 1) + 'eq(name, "a")' + ")" * (MAX_DEPTH + 1)
        with pytest.raises(PublicQueryError, match="depth"):
            parse_filter_expression(text)

    def test_list_cap(self):
        values = ", ".join(f'"{i}"' for i in range(MAX_LIST_VALUES + 1))
        with pytest.raises(PublicQueryError, match="more than"):
            parse_filter_expression(f"in(status, [{values}])")

    def test_non_string_input(self):
        with pytest.raises(PublicQueryError):
            parse_filter_expression(123)


# ---------------------------------------------------------------------------
# translation to the canonical Observe DSL
# ---------------------------------------------------------------------------


class TestTranslation:
    def test_documented_example(self):
        items = compile_public_filter(
            RUNS,
            'and(eq(run_type, "llm"), gt(latency, 1000), contains(name, "chat"), '
            'in(status, ["ERROR","OK"]), eq(metadata.customer, "acme"), '
            'gte(start_time, "2026-11-01T00:00:00Z"))',
        )
        assert items == [
            _leaf("observation_type", "text", "equals", "llm"),
            _leaf("latency_ms", "number", "greater_than", 1000),
            _leaf("name", "text", "contains", "chat"),
            _leaf("status", "text", "in", ["ERROR", "OK"]),
            _leaf("metadata.customer", "text", "equals", "acme", "SPAN_ATTRIBUTE"),
            _leaf(
                "start_time",
                "datetime",
                "greater_than_or_equal",
                "2026-11-01T00:00:00Z",
            ),
        ]

    @pytest.mark.parametrize(
        "text,expected",
        [
            (
                'eq(span_kind, "tool")',
                _leaf("observation_type", "text", "equals", "tool"),
            ),
            ('neq(status, "OK")', _leaf("status", "text", "not_equals", "OK")),
            ("eq(error, true)", _leaf("status", "text", "equals", "ERROR")),
            ("eq(error, false)", _leaf("status", "text", "not_equals", "ERROR")),
            ("neq(error, true)", _leaf("status", "text", "not_equals", "ERROR")),
            (
                "gte(latency_ms, 5)",
                _leaf("latency_ms", "number", "greater_than_or_equal", 5),
            ),
            ("lt(tokens, 10)", _leaf("total_tokens", "number", "less_than", 10)),
            (
                "lte(total_tokens, 10)",
                _leaf("total_tokens", "number", "less_than_or_equal", 10),
            ),
            ("eq(prompt_tokens, 3)", _leaf("prompt_tokens", "number", "equals", 3)),
            (
                "neq(completion_tokens, 3)",
                _leaf("completion_tokens", "number", "not_equals", 3),
            ),
            ("gt(cost, 0.25)", _leaf("cost", "number", "greater_than", 0.25)),
            ('contains(tags, "prod")', _leaf("tags", "array", "contains", ["prod"])),
            (
                'contains(tags, ["a", "b"])',
                _leaf("tags", "array", "contains", ["a", "b"]),
            ),
            ('in(model, ["gpt-4o"])', _leaf("model", "text", "in", ["gpt-4o"])),
            (
                'contains(provider, "open")',
                _leaf("provider", "text", "contains", "open"),
            ),
            ('eq(trace_id, "abc")', _leaf("trace_id", "text", "equals", "abc")),
            (
                f'eq(session_id, "{SESSION.upper()}")',
                _leaf("session_id", "text", "equals", SESSION),
            ),
            (
                'lt(end_time, "2026-11-18T10:00:00+02:00")',
                _leaf(
                    "end_time", "datetime", "less_than", "2026-11-18 08:00:00.000000"
                ),
            ),
            (
                'gte(start_time, "2026-11-18T10:00:00")',
                _leaf(
                    "start_time",
                    "datetime",
                    "greater_than_or_equal",
                    "2026-11-18T10:00:00Z",
                ),
            ),
            (
                "gte(attributes.llm.temperature, 0.5)",
                _leaf(
                    "llm.temperature",
                    "number",
                    "greater_than_or_equal",
                    0.5,
                    "SPAN_ATTRIBUTE",
                ),
            ),
            (
                "eq(attributes.cache.hit, true)",
                _leaf("cache.hit", "boolean", "equals", True, "SPAN_ATTRIBUTE"),
            ),
            (
                'in(metadata.tier, ["gold", "silver"])',
                _leaf(
                    "metadata.tier", "text", "in", ["gold", "silver"], "SPAN_ATTRIBUTE"
                ),
            ),
            (
                'contains(metadata.customer, "ac")',
                _leaf("metadata.customer", "text", "contains", "ac", "SPAN_ATTRIBUTE"),
            ),
        ],
    )
    def test_field_mapping(self, text, expected):
        assert compile_public_filter(RUNS, text) == [expected]

    def test_traces_share_the_span_field_set(self):
        assert compile_public_filter(TRACES, 'eq(name, "root")') == [
            _leaf("name", "text", "equals", "root")
        ]

    @pytest.mark.parametrize(
        "text,code,fragment",
        [
            ('eq(nope, "a")', "unknown_field", "Unknown filter field"),
            ('eq(metadata., "a")', "invalid_filter", "Unexpected"),
            ('gt(name, "a")', "invalid_filter", "not supported for field 'name'"),
            ('contains(status, "E")', "invalid_filter", "not supported"),
            ('eq(tags, "a")', "invalid_filter", "not supported"),
            ('gt(latency, "slow")', "invalid_filter", "numeric value"),
            ("gt(latency, true)", "invalid_filter", "numeric value"),
            ("eq(name, 1)", "invalid_filter", "string value"),
            ('eq(error, "yes")', "invalid_filter", "true or false"),
            ('gt(start_time, "yesterday")', "invalid_filter", "ISO-8601"),
            ("gt(start_time, 5)", "invalid_filter", "ISO-8601"),
            ('eq(session_id, "not-a-uuid")', "invalid_filter", "UUID"),
            ('gt(attributes.k, "a")', "invalid_filter", "not supported"),
            ("contains(attributes.k, 1)", "invalid_filter", "not supported"),
            ('in(attributes.k, ["a", 1])', "invalid_filter", "same type"),
            ("eq(attributes.k, null)", "invalid_filter", "string, number or boolean"),
        ],
    )
    def test_rejections(self, text, code, fragment):
        error = _error(text)
        assert error.code == code
        assert fragment in error.message

    def test_threads_support_only_their_subset(self):
        assert compile_public_filter(
            THREADS,
            f'and(gt(cost, 0.1), gte(latency, 1500), eq(id, "{SESSION}"), '
            "gt(trace_count, 1), lt(tokens, 99))",
        ) == [
            _leaf("total_cost", "number", "greater_than", 0.1),
            # Public latency is whole milliseconds, compared against the
            # same agg_latency_ms the thread response returns.
            _leaf("duration", "number", "greater_than_or_equal", 1500),
            _leaf("session_id", "text", "equals", SESSION),
            _leaf("traces_count", "number", "greater_than", 1),
            _leaf("total_tokens", "number", "less_than", 99),
        ]
        for unsupported in ('eq(model, "x")', 'eq(metadata.k, "x")', "eq(error, true)"):
            assert _error(unsupported, THREADS).code == "unknown_field"

    def test_time_range_parameters_become_window_leaves(self):
        from datetime import UTC, datetime

        items = compile_public_filter(
            RUNS,
            None,
            start_time=datetime(2026, 11, 1, tzinfo=UTC),
            end_time=datetime(2026, 11, 2, tzinfo=UTC),
        )
        assert items == [
            _leaf(
                "start_time",
                "datetime",
                "greater_than_or_equal",
                "2026-11-01T00:00:00Z",
            ),
            _leaf("start_time", "datetime", "less_than", "2026-11-02T00:00:00Z"),
        ]

    def test_datetime_complement_passes_the_bounded_validator(self):
        assert compile_public_filter(
            RUNS, 'neq(start_time, "2026-11-01T00:00:00Z")'
        ) == [_leaf("start_time", "datetime", "not_equals", "2026-11-01T00:00:00Z")]

    def test_translate_without_validation_keeps_comparisons_order(self):
        items = translate_comparisons(
            RUNS, [Comparison("eq", "name", "a"), Comparison("gt", "cost", 1)]
        )
        assert [item["column_id"] for item in items] == ["name", "cost"]


# ---------------------------------------------------------------------------
# select / order
# ---------------------------------------------------------------------------


class TestSelectAndOrder:
    def test_default_select_is_every_public_field(self):
        assert parse_select(RUNS, None) == RUN_FIELDS
        assert parse_select(RUNS, "") == RUN_FIELDS

    def test_select_keeps_declaration_order_and_always_id(self):
        assert parse_select(RUNS, "latency_ms, name") == ("id", "name", "latency_ms")

    @pytest.mark.parametrize("raw", ["name,password", "name,,id", "input"])
    def test_select_rejects_unknown_or_empty(self, raw):
        with pytest.raises(PublicQueryError) as excinfo:
            parse_select(RUNS, raw)
        assert excinfo.value.code == "invalid_select"
        assert excinfo.value.param == "select"

    def test_thread_select_is_its_own_field_set(self):
        with pytest.raises(PublicQueryError):
            parse_select(THREADS, "model")
        assert parse_select(THREADS, "trace_count") == ("id", "trace_count")

    def test_order_default_and_aliases(self):
        default = parse_order(RUNS, None)
        assert (default.name, default.descending, default.expression) == (
            "start_time",
            True,
            "start_time",
        )
        assert parse_order(RUNS, "latency_ms").token == "latency"
        assert parse_order(RUNS, "-tokens").token == "-total_tokens"
        assert parse_order(THREADS, "-trace_count").expression == "trace_count"

    @pytest.mark.parametrize(
        "resource,raw", [(RUNS, "status"), (THREADS, "name"), (RUNS, "--cost")]
    )
    def test_order_rejects_unknown(self, resource, raw):
        with pytest.raises(PublicQueryError) as excinfo:
            parse_order(resource, raw)
        assert excinfo.value.code == "invalid_order"


# ---------------------------------------------------------------------------
# statements stay project scoped and fully parameterised
# ---------------------------------------------------------------------------


class TestStatements:
    PROJECT = "11111111-2222-3333-4444-555555555555"

    def test_builder_requires_a_project(self):
        with pytest.raises(ValueError):
            PublicObserveQueryBuilder(project_id="")

    @pytest.mark.parametrize(
        "resource,method",
        [
            (RUNS, "build_public_runs_page"),
            (TRACES, "build_public_traces_page"),
            (THREADS, "build_public_threads_page"),
        ],
    )
    def test_values_are_bound_never_inlined(self, resource, method):
        hostile = "x'); DROP TABLE spans; --"
        text = (
            f'and(eq(id, "{SESSION}"), gt(cost, 1))'
            if resource == THREADS
            else f'and(contains(name, "{hostile.replace(chr(39), "")}"), '
            f'eq(metadata.customer, "{hostile.replace(chr(39), "")}"))'
        )
        filters = compile_public_filter(resource, text)
        builder = PublicObserveQueryBuilder(project_id=self.PROJECT, filters=filters)
        order = parse_order(resource, "-cost" if resource != THREADS else "-cost")
        query, params = getattr(builder, method)(
            order=order,
            keyset=(1.5, 2, "t", "s", "llm", "svc")[: 2 if resource == THREADS else 6],
            limit=21,
        )
        assert "DROP TABLE" not in query
        assert params["project_id"] == self.PROJECT
        assert "project_id = %(project_id)s" in query
        assert params["public_limit"] == 21
        assert params["public_keyset_0"] == 1.5

    def test_single_reads_are_project_scoped(self):
        builder = PublicObserveQueryBuilder(project_id=self.PROJECT)
        for query, params in (
            builder.build_public_run("span-1"),
            builder.build_public_trace("trace-1"),
            builder.build_public_thread(SESSION),
        ):
            assert "project_id = %(project_id)s" in query
            assert params["project_id"] == self.PROJECT
