"""Row 62: filter/search Observe spans and traces by span status message.

``status_message`` is a first-class spans column
(tracer/services/clickhouse/v2/schema/002_spans_v2.sql) and ``error.type`` is
an ordinary string span attribute. Both must be filterable from the Observe
filter panel: ``status_message`` as a text column (contains / equals /
not contains, any span for traces), ``error_type`` as a facet over the
``error.type`` attribute. Values are always bound parameters.

The engine cases execute the compiled predicates offline in chDB against a
seeded ``spans`` table (no server, no network).
"""

from __future__ import annotations

import json
import re

import pytest
from clickhouse_connect.driver.binding import finalize_query

from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    compile_span_filter_plans,
    compile_trace_filter_plans,
)
from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
    canonical_system_definitions,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)

pytestmark = pytest.mark.unit

PROJECT = "00000000-0000-4000-8000-000000000002"
NEEDLE = "Rate limit EXCEEDED; retry 'later'"


def _leaf(col_id, op, value, *, col_type="SYSTEM_METRIC", filter_type="text"):
    return {
        "column_id": col_id,
        "filter_config": {
            "col_type": col_type,
            "filter_type": filter_type,
            "filter_op": op,
            "filter_value": value,
        },
    }


def _translate(mode, filters):
    return ClickHouseFilterBuilderV2(query_mode=mode, project_id=PROJECT).translate(
        filters
    )


# ---------------------------------------------------------------------------
# Builder: SQL shape and bound parameters
# ---------------------------------------------------------------------------


class TestStatusMessageBuilderShape:
    @pytest.mark.parametrize(
        "op,value",
        [
            ("contains", NEEDLE),
            ("not_contains", NEEDLE),
            ("equals", NEEDLE),
            ("in", [NEEDLE]),
            ("not_in", [NEEDLE]),
        ],
    )
    def test_span_mode_reads_status_message_column_with_bound_value(self, op, value):
        sql, params = _translate("span", [_leaf("status_message", op, value)])

        assert "status_message" in sql
        # The column, not an attribute-map lookup of a key named the same.
        assert "attrs_string" not in sql
        assert "status_message" not in json.dumps(list(params.values()), default=str)
        # The needle never reaches SQL text.
        assert "EXCEEDED" not in sql
        assert "later" not in sql
        flat = json.dumps(list(params.values()), default=str).lower()
        assert "rate limit exceeded" in flat

    def test_contains_is_case_insensitive_like_status(self):
        sql, params = _translate(
            "span", [_leaf("status_message", "contains", "Timeout")]
        )
        assert "positionUTF8(lowerUTF8(ifNull(toString(status_message), ''))" in sql
        assert params["col_1"] == "Timeout"

    def test_not_contains_negates_substring_match(self):
        sql, _ = _translate("span", [_leaf("status_message", "not_contains", "x")])
        assert "positionUTF8(lowerUTF8(ifNull(toString(status_message), ''))" in sql
        assert ") = 0" in sql

    def test_trace_mode_matches_any_span_not_only_root(self):
        sql, params = _translate(
            "trace", [_leaf("status_message", "contains", "timeout")]
        )
        assert sql.startswith("trace_id IN (SELECT trace_id FROM spans")
        assert "status_message" in sql
        assert "parent_span_id" not in sql
        assert "project_id = %(project_id)s" in sql
        assert "timeout" not in sql
        assert "timeout" in params.values()

    def test_normal_col_type_is_promoted_to_the_column(self):
        sql, _ = ClickHouseFilterBuilder(query_mode="span").translate(
            [_leaf("status_message", "contains", "x", col_type="NORMAL")]
        )
        assert "status_message" in sql
        assert "span_attr" not in sql

    def test_explicit_span_attribute_keeps_raw_attribute_semantics(self):
        sql, params = _translate(
            "span",
            [_leaf("status_message", "contains", "x", col_type="SPAN_ATTRIBUTE")],
        )
        assert "attrs_string" in sql
        assert "status_message" in params.values()


class TestErrorTypeFacetBuilderShape:
    @pytest.mark.parametrize("mode", ["span", "trace"])
    def test_error_type_reads_error_type_attribute_with_bound_key(self, mode):
        sql, params = _translate(mode, [_leaf("error_type", "in", ["RateLimitError"])])

        assert "attrs_string" in sql
        assert "error.type" not in sql
        assert "error.type" in params.values()
        assert "error_type" not in params.values()
        assert "RateLimitError" not in sql

    def test_error_type_trace_mode_is_any_span(self):
        sql, _ = _translate("trace", [_leaf("error_type", "contains", "Timeout")])
        assert sql.startswith("trace_id IN (SELECT trace_id FROM spans")
        assert "parent_span_id" not in sql


class TestLatestPredicateCompiler:
    """The bounded Observe list compiler must not fall back to attrs_string."""

    @pytest.mark.parametrize("col_type", ["SYSTEM_METRIC", "NORMAL", ""])
    def test_span_plans_read_status_message_column(self, col_type):
        plans = compile_span_filter_plans(
            [_leaf("status_message", "contains", NEEDLE, col_type=col_type)]
        )
        assert len(plans) == 1
        rendered = plans[0].predicate + " " + " ".join(plans[0].aggregates)
        assert "status_message" in rendered
        assert "EXCEEDED" not in rendered
        assert NEEDLE in plans[0].params.values()

    @pytest.mark.parametrize("col_type", ["SYSTEM_METRIC", "NORMAL", ""])
    def test_trace_plans_read_status_message_column_on_any_span(self, col_type):
        plans = compile_trace_filter_plans(
            [_leaf("status_message", "in", [NEEDLE], col_type=col_type)]
        )
        assert len(plans) == 1
        rendered = plans[0].predicate + " " + " ".join(plans[0].aggregates)
        assert "status_message" in rendered
        assert "EXCEEDED" not in rendered

    @pytest.mark.parametrize(
        "compile_plans", [compile_span_filter_plans, compile_trace_filter_plans]
    )
    def test_error_type_plans_bind_error_type_attribute_key(self, compile_plans):
        plans = compile_plans([_leaf("error_type", "in", ["RateLimitError"])])
        assert len(plans) == 1
        values = [
            v
            for v in plans[0].params.values()
            if isinstance(v, str) and not re.fullmatch(r"[0-9a-f-]{36}", v)
        ]
        assert "error.type" in values
        assert "error_type" not in values


# ---------------------------------------------------------------------------
# Catalog: the Observe filter panel lists both fields for traces and spans
# ---------------------------------------------------------------------------


class TestCatalogPublishesFields:
    @pytest.mark.parametrize("source", ["traces", "spans"])
    @pytest.mark.parametrize(
        "name,display",
        [("status_message", "Status Message"), ("error_type", "Error Type")],
    )
    def test_system_definition_present(self, source, name, display):
        matches = [
            d
            for d in canonical_system_definitions()
            if d.primary_source == source and d.name == name
        ]
        assert len(matches) == 1
        definition = matches[0]
        assert definition.display_name == display
        assert definition.value_type == "string"


# ---------------------------------------------------------------------------
# Engine: compiled predicates against seeded spans (offline chDB)
# ---------------------------------------------------------------------------

T_RATE = "11111111-1111-4111-8111-111111111111"
T_TIMEOUT = "22222222-2222-4222-8222-222222222222"
T_OK = "33333333-3333-4333-8333-333333333333"
OTHER_PROJECT = "00000000-0000-4000-8000-000000000009"
T_FOREIGN = "44444444-4444-4444-8444-444444444444"

# (id, trace_id, parent_span_id, project_id, status, status_message, error.type)
SEED = [
    ("rate-root", T_RATE, "", PROJECT, "OK", "", None),
    ("rate-llm", T_RATE, "rate-root", PROJECT, "ERROR", NEEDLE, "RateLimitError"),
    ("to-root", T_TIMEOUT, "", PROJECT, "ERROR", "upstream timeout", "TimeoutError"),
    ("ok-root", T_OK, "", PROJECT, "OK", "", None),
    ("ok-child", T_OK, "ok-root", PROJECT, "OK", "completed", None),
    ("foreign", T_FOREIGN, "", OTHER_PROJECT, "ERROR", NEEDLE, "RateLimitError"),
]


@pytest.fixture(scope="module")
def seeded_spans():
    chdb = pytest.importorskip("chdb", reason="explicit offline chDB runtime required")
    from chdb import session as chs

    sess = chs.Session()
    sess.query("CREATE DATABASE IF NOT EXISTS row62 ENGINE = Memory")
    sess.query("USE row62")
    sess.query(
        "CREATE TABLE spans ("
        "id String, trace_id String, parent_span_id String, project_id String, "
        "is_deleted UInt8, status String, status_message String, "
        "attrs_string Map(String, String)"
        ") ENGINE = Memory"
    )
    for span_id, trace_id, parent, project, status, message, error_type in SEED:
        attrs = {"error.type": error_type} if error_type else {}
        sess.query(
            finalize_query(
                "INSERT INTO spans VALUES (%(id)s, %(trace)s, %(parent)s, "
                "%(project)s, 0, %(status)s, %(message)s, "
                "CAST(mapFromArrays(%(keys)s, %(values)s), 'Map(String, String)'))",
                {
                    "id": span_id,
                    "trace": trace_id,
                    "parent": parent,
                    "project": project,
                    "status": status,
                    "message": message,
                    "keys": list(attrs),
                    "values": list(attrs.values()),
                },
            )
        )
    yield sess
    sess.close()
    del chdb


def _run(sess, mode, filters):
    predicate, params = _translate(mode, filters)
    params = {**params, "project_id": PROJECT}
    if mode == "span":
        query = (
            "SELECT id AS k FROM spans WHERE project_id = %(project_id)s "
            f"AND is_deleted = 0 AND {predicate} ORDER BY k"
        )
    else:
        query = (
            "SELECT DISTINCT trace_id AS k FROM spans WHERE "
            f"project_id = %(project_id)s AND {predicate} ORDER BY k"
        )
    result = sess.query(finalize_query(query, params), "JSON")
    return [row["k"] for row in json.loads(str(result))["data"]]


class TestSeededSpansExecution:
    def test_span_contains_is_case_insensitive(self, seeded_spans):
        assert _run(
            seeded_spans, "span", [_leaf("status_message", "contains", "rate LIMIT")]
        ) == ["rate-llm"]

    def test_span_equals_matches_whole_message_only(self, seeded_spans):
        assert _run(
            seeded_spans, "span", [_leaf("status_message", "in", [NEEDLE])]
        ) == ["rate-llm"]
        assert (
            _run(seeded_spans, "span", [_leaf("status_message", "in", ["rate limit"])])
            == []
        )

    def test_span_not_contains_keeps_other_spans(self, seeded_spans):
        assert _run(
            seeded_spans, "span", [_leaf("status_message", "not_contains", "timeout")]
        ) == ["ok-child", "ok-root", "rate-llm", "rate-root"]

    def test_quote_in_needle_is_data_not_sql(self, seeded_spans):
        assert _run(
            seeded_spans, "span", [_leaf("status_message", "contains", "'later'")]
        ) == ["rate-llm"]

    def test_trace_contains_matches_child_span_message(self, seeded_spans):
        assert _run(
            seeded_spans, "trace", [_leaf("status_message", "contains", "exceeded")]
        ) == [T_RATE]

    def test_trace_contains_matches_root_span_message(self, seeded_spans):
        assert _run(
            seeded_spans, "trace", [_leaf("status_message", "contains", "TIMEOUT")]
        ) == [T_TIMEOUT]

    def test_trace_filter_stays_inside_project(self, seeded_spans):
        assert T_FOREIGN not in _run(
            seeded_spans, "trace", [_leaf("status_message", "in", [NEEDLE])]
        )

    def test_error_type_facet_on_spans_and_traces(self, seeded_spans):
        assert _run(
            seeded_spans, "span", [_leaf("error_type", "in", ["RateLimitError"])]
        ) == ["rate-llm"]
        assert _run(
            seeded_spans, "trace", [_leaf("error_type", "contains", "timeout")]
        ) == [T_TIMEOUT]
