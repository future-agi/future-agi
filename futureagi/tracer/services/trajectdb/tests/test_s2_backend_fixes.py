"""Unit and live TrajectDB tests for C3 (session score filter), W3-1 (numeric
breakdown label), and SKILLS-E2E-156 (read_attribute_values resource shadowing)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tracer.services.trajectdb.query_builders import (
    dashboard_view_helpers as dash,
)
from tracer.services.trajectdb.query_builders import (
    session_user_view_helpers as sessions_h,
)
from tracer.services.trajectdb.query_builders import (
    trace_view_helpers as traces_h,
)
from tracer.services.trajectdb.query_builders.tests.live_server import (
    BINARY,
    trajectdb,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers.adapter import epoch_ns, span_row

pytestmark = pytest.mark.django_db(databases=())


def _uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"s2-backend-fixes.{name}"))


PROJECT = _uid("project")
LABEL = _uid("label")
ANN_A = _uid("ann-a")
ANN_B = _uid("ann-b")
SESSION_1 = _uid("session-1")
SESSION_2 = _uid("session-2")
SESSION_3 = _uid("session-3")
TRACE_1 = _uid("trace-1")
TRACE_2 = _uid("trace-2")
TRACE_3 = _uid("trace-3")
TRACE_A = _uid("trace-a")
T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
WINDOW_FILTER = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [T0 - timedelta(days=1), T0 + timedelta(days=1)],
    },
}


def _score_filter(
    label_id: str,
    value: Any,
    *,
    op: str = "equals",
) -> dict[str, Any]:
    return {
        "column_id": label_id,
        "filter_config": {
            "col_type": "ANNOTATION",
            "filter_type": "score",
            "filter_op": op,
            "filter_value": value,
        },
    }


def _dash_config(breakdowns: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "project_ids": [PROJECT],
        "time_range": {
            "custom_start": (T0 - timedelta(days=1)).isoformat(),
            "custom_end": (T0 + timedelta(days=1)).isoformat(),
        },
        "granularity": "day",
        "metrics": [{"id": "m1", "name": "span_count", "aggregation": "count"}],
        "breakdowns": breakdowns,
        **extra,
    }


# -- W3-1: numeric custom-attribute breakdown label canonicalization ----------------------

NUMERIC = [{"name": "amount", "type": "custom_attribute", "attribute_type": "number"}]


def _day_bucket(builder: dash.DashboardQueryBuilder) -> tuple[int, str]:
    """The bucket of ``T0`` as the server sends it, and as the chart names it."""
    buckets = dash.generate_time_buckets(*builder.parse_time_range(), "day")
    day = T0.replace(hour=0)
    assert day.isoformat() in buckets
    return epoch_ns(day), day.isoformat()


def _values(series: dict[str, Any]) -> dict[str, Any]:
    """The buckets of one series that hold a value."""
    return {p["timestamp"]: p["value"] for p in series["data"] if p["value"] is not None}


def _published(builder, info, rows, method: str) -> dict[str, dict[str, Any]]:
    """The series by name, from either of the two formatters."""
    if method == "format_results":
        [metric] = builder.format_results([(info, rows)], gate_breakdowns=False)["metrics"]
    else:
        buckets = dash.generate_time_buckets(*builder.parse_time_range(), "day")
        metric = builder.format_metric_result(info, rows, buckets, {})
    return {series["name"]: series for series in metric["series"]}


def test_w3_1_format_metric_result_canonicalizes_single_numeric_breakdown():
    numeric = [
        {
            "name": "amount",
            "type": "custom_attribute",
            "attribute_type": "number",
        }
    ]
    builder = dash.DashboardQueryBuilder(_dash_config(numeric))
    bucket = T0.date().isoformat()
    info = {"id": "m1", "name": "span_count", "type": "system_metric"}
    rows = [
        {"breakdown_value": "10", "time_bucket": bucket, "value": 1},
        {"breakdown_value": 20, "time_bucket": bucket, "value": 2},
        {"breakdown_value": "10.5", "time_bucket": bucket, "value": 3},
        {"breakdown_value": "", "time_bucket": bucket, "value": 4},
        {"breakdown_value": "total", "time_bucket": bucket, "value": 5},
        {"breakdown_value": "not-a-number", "time_bucket": bucket, "value": 6},
        {"breakdown_value": "1_0", "time_bucket": bucket, "value": 7},
        {"breakdown_value": True, "time_bucket": bucket, "value": 8},
        {"breakdown_value": "nan", "time_bucket": bucket, "value": 9},
        {"breakdown_value": "inf", "time_bucket": bucket, "value": 10},
    ]
    published = builder.format_metric_result(info, rows, [bucket], {})
    names = {series["name"] for series in published["series"]}
    assert names == {
        "10.0",
        "20.0",
        "10.5",
        dash.NOT_SET_LABEL,
        "total",
        "not-a-number",
        "1_0",
        "True",
        "nan",
        "inf",
    }

    # String custom attribute keeps "10" verbatim.
    string_builder = dash.DashboardQueryBuilder(
        _dash_config(
            [{"name": "code", "type": "custom_attribute", "attribute_type": "string"}]
        )
    )
    string_published = string_builder.format_metric_result(
        info, [{"breakdown_value": "10", "time_bucket": bucket, "value": 1}], [bucket], {}
    )
    assert [s["name"] for s in string_published["series"]] == ["10"]

    # Multi-breakdown labels stay untouched.
    multi_builder = dash.DashboardQueryBuilder(
        _dash_config(
            [
                {"name": "amount", "type": "custom_attribute", "attribute_type": "number"},
                {"name": "status", "type": "system_metric"},
            ]
        )
    )
    multi_published = multi_builder.format_metric_result(
        info,
        [{"breakdown_value": "10", "time_bucket": bucket, "value": 1}],
        [bucket],
        {},
    )
    assert [s["name"] for s in multi_published["series"]] == ["10"]


def test_w3_1_format_results_canonicalizes_period_aggregates():
    builder = dash.DashboardQueryBuilder(_dash_config(NUMERIC))
    bucket, shown = _day_bucket(builder)
    info = {"id": "m1", "name": "span_count", "type": "system_metric"}
    rows = [
        {"breakdown_value": "10", "time_bucket": bucket, "value": 1, "is_period_aggregate": 0},
        {"breakdown_value": "10", "time_bucket": 0, "value": 1, "is_period_aggregate": 1},
        {"breakdown_value": "10.5", "time_bucket": bucket, "value": 2, "is_period_aggregate": 0},
        {"breakdown_value": "10.5", "time_bucket": 0, "value": 2, "is_period_aggregate": 1},
        {"breakdown_value": "", "time_bucket": bucket, "value": 3, "is_period_aggregate": 0},
    ]
    envelope = builder.format_results([(info, rows)], gate_breakdowns=False)
    by_name = {s["name"]: s for s in envelope["metrics"][0]["series"]}
    assert set(by_name) == {"10.0", "10.5", dash.NOT_SET_LABEL}
    assert by_name["10.0"]["aggregate_value"] == 1.0
    assert by_name["10.5"]["aggregate_value"] == 2.0
    assert {name: _values(series) for name, series in by_name.items()} == {
        "10.0": {shown: 1},
        "10.5": {shown: 2},
        dash.NOT_SET_LABEL: {shown: 3},
    }

    # Two distinct raw keys ("10" and "10.0") colliding on the same formatted
    # name drop the non-additive period aggregate instead of keeping one half.
    # The bucket has one of them alone, so its value stands.
    colliding = [
        {"breakdown_value": "10", "time_bucket": bucket, "value": 1, "is_period_aggregate": 0},
        {"breakdown_value": "10", "time_bucket": 0, "value": 1, "is_period_aggregate": 1},
        {"breakdown_value": "10.0", "time_bucket": 0, "value": 9, "is_period_aggregate": 1},
    ]
    envelope = builder.format_results([(info, colliding)], gate_breakdowns=False)
    series = {s["name"]: s for s in envelope["metrics"][0]["series"]}
    assert "aggregate_value" not in series["10.0"]
    assert _values(series["10.0"]) == {shown: 1}


@pytest.mark.parametrize("method", ["format_results", "format_metric_result"])
@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize("labels", [("10", "10.0"), (10, "10"), (10.0, 10), ("10", 10, "1e1")])
def test_w3_1_colliding_rows_never_keep_one_half(labels, backwards, method):
    builder = dash.DashboardQueryBuilder(_dash_config(NUMERIC))
    bucket, shown = _day_bucket(builder)
    info = {"id": "latency", "name": "latency", "type": "system_metric", "aggregation": "avg"}
    rows = [
        {"breakdown_value": label, "time_bucket": bucket, "value": value}
        for label, value in zip(labels, (1, 9, 4), strict=False)
    ]
    rows.append({"breakdown_value": "20", "time_bucket": bucket, "value": 7})
    if method == "format_results":
        rows = [
            {**row, "is_period_aggregate": period, "time_bucket": 0 if period else bucket}
            for row in rows
            for period in (0, 1)
        ]
    by_name = _published(builder, info, rows[::-1] if backwards else rows, method)
    assert set(by_name) == {"10.0", "20.0"}
    assert _values(by_name["10.0"]) == {}
    assert "aggregate_value" not in by_name["10.0"]
    assert _values(by_name["20.0"]) == {shown: 7}


def test_w3_1_formatter_reads_only_what_the_server_reads_as_a_number():
    builder = dash.DashboardQueryBuilder(_dash_config(NUMERIC))
    bucket, shown = _day_bucket(builder)
    info = {"id": "m1", "name": "span_count", "type": "system_metric"}
    labels = ["10", "\uff11\uff10", "1_0", "-0", "nan", "inf", "1e400", "true"]
    rows = [
        {"breakdown_value": label, "time_bucket": bucket, "value": number}
        for number, label in enumerate(labels, 1)
    ]
    by_name = _published(builder, info, rows, "format_results")
    assert {name: _values(series)[shown] for name, series in by_name.items()} == {
        name: number for number, name in enumerate(["10.0", *labels[1:3], "0.0", *labels[4:]], 1)
    }


def test_w3_1_format_results_preserves_string_and_annotation_labels():
    bucket = T0.date().isoformat()
    str_builder = dash.DashboardQueryBuilder(
        _dash_config(
            [{"name": "code", "type": "custom_attribute", "attribute_type": "string"}]
        )
    )
    info = {"id": "m1", "name": "span_count", "type": "system_metric"}
    envelope = str_builder.format_results(
        [(info, [{"breakdown_value": "10", "time_bucket": bucket, "value": 1}])],
        gate_breakdowns=False,
    )
    assert [s["name"] for s in envelope["metrics"][0]["series"]] == ["10"]

    num_builder = dash.DashboardQueryBuilder(
        _dash_config(
            [{"name": "amount", "type": "custom_attribute", "attribute_type": "number"}]
        )
    )
    ann_info = {"id": "a1", "name": "rating", "type": "annotation_metric"}
    envelope = num_builder.format_results(
        [(ann_info, [{"breakdown_value": "4", "time_bucket": bucket, "value": 1}])],
        gate_breakdowns=False,
    )
    assert [s["name"] for s in envelope["metrics"][0]["series"]] == ["4"]


# -- C3: session annotation score filter compilation & validation -------------------------


def test_c3_score_filter_compiles_for_page_and_series():
    score_value = {
        "source_type": "trace_session",
        "score_source": "human",
        "annotator_id": ANN_A,
        "scored_from": (T0 - timedelta(hours=1)).isoformat(),
        "scored_to": (T0 + timedelta(hours=1)).isoformat(),
        "answer": [
            {"filter_type": "thumbs", "filter_op": "equals", "filter_value": "down"}
        ],
    }
    page = sessions_h.SessionPage(
        project_ids=[PROJECT],
        filters=[WINDOW_FILTER, _score_filter(LABEL, score_value)],
    )
    page_stmt = page.page()
    series_stmt = page.series("session_count", "hour")
    for stmt in (page_stmt, series_stmt):
        assert "pg_model_hub_score" in stmt.sql
        assert "source_type =" in stmt.sql
        assert "score_source =" in stmt.sql
        assert "annotator_id =" in stmt.sql
        assert "parseDateTime64BestEffortOrNull(created_at, 6)" in stmt.sql
        assert "trace_session" in stmt.params.values()
        assert "human" in stmt.params.values()
        assert ANN_A in stmt.params.values()
        assert ["down"] in stmt.params.values()


@pytest.mark.parametrize(
    ("op", "value"),
    [
        ("not_equals", {"source_type": "trace_session"}),
        ("contains", {"source_type": "trace_session"}),
        ("equals", {}),
        ("equals", {"unknown_key": "x"}),
        (
            "equals",
            {
                "answer": [
                    {
                        "filter_type": "thumbs",
                        "filter_op": "contains",
                        "filter_value": "down",
                    }
                ]
            },
        ),
        (
            "equals",
            {
                "answer": [
                    {
                        "filter_type": "number",
                        "filter_op": "is_null",
                        "filter_value": None,
                    }
                ]
            },
        ),
    ],
)
def test_c3_score_filter_rejects_invalid_shapes(op, value):
    page = sessions_h.SessionPage(
        project_ids=[PROJECT],
        filters=[WINDOW_FILTER, _score_filter(LABEL, value, op=op)],
    )
    with pytest.raises(sessions_h.UnsupportedFilterShapeError):
        page.page()


def test_c3_score_filter_compiles_is_null_and_null_annotator():
    page = sessions_h.SessionPage(
        project_ids=[PROJECT],
        filters=[WINDOW_FILTER, _score_filter(LABEL, {"annotator_id": None})],
    )
    assert "ifNull(annotator_id, '') = ''" in page.page().sql

    null_page = sessions_h.SessionPage(
        project_ids=[PROJECT],
        filters=[WINDOW_FILTER, _score_filter(LABEL, None, op="is_null")],
    )
    assert "pg_model_hub_score" in null_page.page().sql


# -- SKILLS-E2E-156: read_attribute_values prefers explicit span attrs over resource ------


class _FakeService:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = [
            {
                **{f"has_extra_{key[5:]}": False for key in row if key.startswith("json_")},
                **row,
            }
            for row in rows
        ]

    def run(self, sql, params=None, *, timeout_ms=None, max_rows=None):
        assert "JSONExtractRaw(resource_attrs," in sql
        # Over the bare column the server also answers from the resource.
        for read in ("JSONHas", "JSONExtractRaw"):
            assert f"{read}(concat(attributes_extra, ''), {{key_0:String}}) AS " in sql
        return traces_h.ViewQueryResult(data=self._rows, row_count=len(self._rows))


def test_skills_e2e_156_explicit_extra_beats_resource_attrs_shadow():
    resource_json = json.dumps({"note": "kept-resource"})
    skill_obj = {"note": "kept-skill"}
    stored_fi = json.dumps({"kept": "kept-fi"})
    rows = [
        # rootA: fi is explicit; fi.skill is copied from resource_attrs (JSON string).
        {
            "trace_id": TRACE_A,
            "span_id": "1000000000000000",
            "start_ns": 1000,
            "plain_0": stored_fi,
            "json_0": "",
            "res_0": "",
            "plain_1": resource_json,
            "json_1": "",
            "res_1": json.dumps(resource_json),
        },
        # load: child span with explicit attributes_extra['fi.skill'] dict, lower span_id.
        {
            "trace_id": TRACE_A,
            "span_id": "0000000000000001",
            "start_ns": 2000,
            "plain_0": None,
            "json_0": "",
            "res_0": "",
            "plain_1": skill_obj,
            "has_extra_1": True,
            "json_1": json.dumps(skill_obj),
            "res_1": json.dumps(resource_json),
        },
        # overLimit: same start_ns as load, HIGHER span_id, only resource_attrs['fi.skill'].
        {
            "trace_id": TRACE_A,
            "span_id": "ffffffffffffffff",
            "start_ns": 2000,
            "plain_0": None,
            "json_0": "",
            "res_0": "",
            "plain_1": resource_json,
            # A raw value without the key in attributes_extra proves nothing.
            "json_1": json.dumps(resource_json),
            "res_1": json.dumps(resource_json),
        },
    ]
    found = traces_h.read_attribute_values(
        _FakeService(rows), [(PROJECT, TRACE_A)], ["fi", "fi.skill"]
    )
    decoded = {
        row["attribute_key"]: json.loads(row["attribute_value_json"]) for row in found
    }
    assert decoded == {"fi": stored_fi, "fi.skill": skill_obj}


def test_skills_e2e_156_resource_fallback_and_object_match():
    resource_obj = {"note": "kept-resource"}
    # Resource-only key still falls back when no span carries an explicit value.
    fallback_rows = [
        {
            "trace_id": TRACE_A,
            "span_id": "1",
            "start_ns": 1000,
            "plain_0": "shop",
            "json_0": "",
            "res_0": json.dumps("shop"),
        }
    ]
    found = traces_h.read_attribute_values(
        _FakeService(fallback_rows), [(PROJECT, TRACE_A)], ["service.name"]
    )
    assert json.loads(found[0]["attribute_value_json"]) == "shop"

    # Explicit plain value that differs from resource_attrs outranks resource copy.
    # Span 2 may have sent its value itself: TrajectDB 1.14.2 cannot tell.
    mixed_rows = [
        {
            "trace_id": TRACE_A,
            "span_id": "1",
            "start_ns": 1000,
            "plain_0": "span-svc",
            "json_0": "",
            "res_0": json.dumps("resource-svc"),
        },
        {
            "trace_id": TRACE_A,
            "span_id": "2",
            "start_ns": 2000,
            "plain_0": "resource-svc",
            "json_0": "",
            "res_0": json.dumps("resource-svc"),
        },
    ]
    found = traces_h.read_attribute_values(
        _FakeService(mixed_rows), [(PROJECT, TRACE_A)], ["service.name"]
    )
    assert json.loads(found[0]["attribute_value_json"]) == "span-svc"

    # JSON object in resource_attrs matches JSON string in plain.
    assert traces_h._matches_resource_value(
        json.dumps(resource_obj), json.dumps(resource_obj)
    )
    assert not traces_h._matches_resource_value(True, "1")
    assert not traces_h._matches_resource_value(1, "true")


def _attribute_row(span_id: str, start_ns: int, **read: Any) -> dict[str, Any]:
    """One span as the attribute read returns it, for one key."""
    return {
        "trace_id": TRACE_A,
        "span_id": span_id,
        "start_ns": start_ns,
        "plain_0": None,
        "json_0": "",
        "res_0": "",
        **read,
    }


def _own(value: Any, resource: Any) -> dict[str, Any]:
    """A key of ``attributes_extra`` next to the same key of the resource."""
    return {"has_extra_0": True, "json_0": json.dumps(value), "res_0": json.dumps(resource)}


def _chosen(rows: list[dict[str, Any]]) -> Any:
    [found] = traces_h.read_attribute_values(_FakeService(rows), [(PROJECT, TRACE_A)], ["k"])
    return json.loads(found["attribute_value_json"])


@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize(
    ("older", "newer"),
    [
        # The newest span's own value is the one, also when its resource has it too.
        (_own({"v": "old"}, {"v": "new"}), _own({"v": "new"}, {"v": "new"})),
        (_own({"x": 2}, {"x": 1}), _own({"x": True}, {"x": 1})),
        # A plain value that differs is as certain as a key of attributes_extra.
        (_own({"v": "old"}, ""), {"plain_0": "new", "res_0": ""}),
        # Resource copies alone: the latest of them.
        ({"plain_0": "old", "res_0": '"old"'}, {"plain_0": "new", "res_0": '"new"'}),
    ],
)
def test_the_latest_span_wins_within_one_source_rank(older, newer, backwards):
    rows = [_attribute_row("b", 1000, **older), _attribute_row("a", 2000, **newer)]
    expected = json.loads(newer["json_0"]) if "json_0" in newer else newer["plain_0"]
    assert repr(_chosen(rows[::-1] if backwards else rows)) == repr(expected)


def test_an_explicit_null_is_a_value_of_the_span():
    rows = [
        _attribute_row("a", 1000, **_own(None, "r")),
        _attribute_row("b", 2000, plain_0="r", res_0='"r"'),
    ]
    assert _chosen(rows) is None


@pytest.mark.parametrize(
    ("plain", "resource", "same"),
    [
        ({"x": True}, {"x": 1}, False),
        ({"x": [0]}, {"x": [False]}, False),
        ({"x": 1}, {"x": 1.0}, True),
        ({"x": [1, {"y": None}]}, {"x": [1, {"y": None}]}, True),
        ([1, 2], [1], False),
        ({"x": 1}, {"y": 1}, False),
        ([], {}, False),
        ('{"x": true}', {"x": 1}, False),
        ({"x": 1}, '{"x": 1}', True),
        ({"x": 1}, "not json", False),
        ({"x": 1}, "{broken", False),
    ],
)
def test_resource_comparison_keeps_json_types(plain, resource, same):
    assert traces_h._matches_resource_value(plain, json.dumps(resource)) is same


LONG_NUMBER = "9" * 5000
DEEP_ARRAY = "[" * 1200 + "]" * 1200


@pytest.mark.parametrize("text", [LONG_NUMBER, DEEP_ARRAY], ids=["digits", "deep"])
def test_a_resource_past_the_decoder_never_aborts_the_read(text):
    for resource in (json.dumps(text), text):  # as a text, and as JSON itself
        # The span's own object is served, and the comparison is not needed.
        own = _attribute_row("a", 1000, **{**_own({"x": 2}, ""), "res_0": resource})
        assert _chosen([own]) == {"x": 2}
        for plain in ({"x": 2}, [2], text, 7):
            row = _attribute_row("b", 1000, plain_0=plain, res_0=resource)
            assert _chosen([row]) == plain
    # The same text on both sides is a copy, one of another type is not.
    assert traces_h._matches_resource_value(text, json.dumps(text))
    assert not traces_h._matches_resource_value({"x": 2}, json.dumps(text))


@pytest.mark.parametrize("error", [ValueError("digits"), RecursionError("deep")])
def test_a_value_that_cannot_be_compared_ranks_as_a_copy(monkeypatch, error):
    def refuse(_text):
        raise error

    monkeypatch.setattr(traces_h.json, "loads", refuse)
    assert traces_h._attribute_candidate(False, "", [1], "[1]") == (0, "[1]")
    assert traces_h._attribute_candidate(True, "[1]", [1], "[1]") == (1, "[1]")


def test_invalid_json_of_the_span_still_reaches_the_strict_reader():
    from tracer.views.trace import _decode_projected_trace_attribute_value

    row = _attribute_row("a", 1000, has_extra_0=True, json_0="{broken")
    [found] = traces_h.read_attribute_values(_FakeService([row]), [(PROJECT, TRACE_A)], ["k"])
    with pytest.raises(ValueError, match="invalid projected trace attribute JSON"):
        _decode_projected_trace_attribute_value(found["attribute_value_json"])


# -- Live TrajectDB verification (when TRAJECTDB_BINARY is available) ---------------------


@pytest.mark.skipif(not BINARY, reason="TRAJECTDB_BINARY not set")
def test_live_c3_and_skills_e2e_156_and_w3_1():
    with trajectdb("s2-fixes") as client:
        service = TrajectDbQueryService(client)
        now = epoch_ns(T0 + timedelta(days=1))
        stored_fi = json.dumps({"kept": "kept-fi"})
        resource_skill = json.dumps({"note": "kept-resource"})
        kept_skill = {"note": "kept-skill"}

        def mk_span(trace_id: str, span_id: str, start: datetime, **extra: Any) -> dict[str, Any]:
            return span_row(
                {
                    "project_id": PROJECT,
                    "org_id": _uid("org"),
                    "trace_id": trace_id,
                    "id": span_id,
                    "name": span_id,
                    "observation_type": "chain",
                    "start_time": start,
                    "end_time": start + timedelta(milliseconds=50),
                    "latency_ms": 50,
                    "status": "OK",
                    "created_at": start,
                    "updated_at": start,
                    **extra,
                },
                ingested_at_ns=now,
            )

        client.insert_rows(
            "spans",
            [
                mk_span(TRACE_1, "s1-root", T0, trace_session_id=SESSION_1, span_attributes={"amount": 10}),
                mk_span(TRACE_2, "s2-root", T0 + timedelta(seconds=1), trace_session_id=SESSION_2, span_attributes={"amount": 10.5}),
                mk_span(TRACE_3, "s3-root", T0 + timedelta(seconds=2), trace_session_id=SESSION_3),
                # SKILLS-E2E-156 layout: load has lower span_id than overLimit at identical start_ns.
                mk_span(
                    TRACE_A,
                    "1000000000000000",
                    T0,
                    span_attributes={"fi": stored_fi},
                    resource_attributes={"fi.skill": resource_skill},
                ),
                mk_span(
                    TRACE_A,
                    "0000000000000001",
                    T0 + timedelta(milliseconds=5),
                    parent_span_id="1000000000000000",
                    span_attributes={"fi.skill": kept_skill},
                    resource_attributes={"fi.skill": resource_skill},
                ),
                mk_span(
                    TRACE_A,
                    "ffffffffffffffff",
                    T0 + timedelta(milliseconds=5),
                    parent_span_id="1000000000000000",
                    resource_attributes={"fi.skill": resource_skill},
                ),
            ],
        )
        client.insert_rows(
            "pg_model_hub_score",
            [
                # Session 1: thumbs down by ANN_A, human, trace_session at T0.
                {
                    "id": str(uuid.uuid4()),
                    "deleted": False,
                    "_peerdb_version": 1,
                    "label_id": LABEL,
                    "tracer_project_id": PROJECT,
                    "trace_session_id": SESSION_1,
                    "source_type": "trace_session",
                    "score_source": "human",
                    "annotator_id": ANN_A,
                    "value": '{"value": "down"}',
                    "created_at": T0.isoformat(),
                },
                # Session 2: split across two rows (down by ANN_B, up by ANN_A) -> must NOT match compound filter!
                {
                    "id": str(uuid.uuid4()),
                    "deleted": False,
                    "_peerdb_version": 1,
                    "label_id": LABEL,
                    "tracer_project_id": PROJECT,
                    "trace_session_id": SESSION_2,
                    "source_type": "trace_session",
                    "score_source": "human",
                    "annotator_id": ANN_B,
                    "value": '{"value": "down"}',
                    "created_at": T0.isoformat(),
                },
                {
                    "id": str(uuid.uuid4()),
                    "deleted": False,
                    "_peerdb_version": 1,
                    "label_id": LABEL,
                    "tracer_project_id": PROJECT,
                    "trace_session_id": SESSION_2,
                    "source_type": "trace_session",
                    "score_source": "human",
                    "annotator_id": ANN_A,
                    "value": '{"value": "up"}',
                    "created_at": T0.isoformat(),
                },
                # Session 3: thumbs down by ANN_A, but out of scored_from/scored_to window.
                {
                    "id": str(uuid.uuid4()),
                    "deleted": False,
                    "_peerdb_version": 1,
                    "label_id": LABEL,
                    "tracer_project_id": PROJECT,
                    "trace_session_id": SESSION_3,
                    "source_type": "trace_session",
                    "score_source": "human",
                    "annotator_id": ANN_A,
                    "value": '{"value": "down"}',
                    "created_at": (T0 - timedelta(days=2)).isoformat(),
                },
            ],
        )

        # C3 live: compound score filter matches ONLY SESSION_1 on both page() and series().
        compound = {
            "source_type": "trace_session",
            "score_source": "human",
            "annotator_id": ANN_A,
            "scored_from": (T0 - timedelta(hours=1)).isoformat(),
            "scored_to": (T0 + timedelta(hours=1)).isoformat(),
            "answer": [{"filter_type": "thumbs", "filter_op": "equals", "filter_value": "down"}],
        }
        page = sessions_h.SessionPage(
            project_ids=[PROJECT],
            filters=[WINDOW_FILTER, _score_filter(LABEL, compound)],
        )
        rows = sessions_h.read_rows(service, page.page())
        assert [r["session_id"] for r in rows] == [SESSION_1]
        series_rows = sessions_h.read_rows(service, page.series("session_count", "hour"))
        points = sessions_h.session_series_points(series_rows, "session_count", "hour", page.window)
        assert sum(p["value"] for p in points) == 1

        # SKILLS-E2E-156 live: read_attribute_values returns load's dict, not overLimit's resource copy.
        trace_service = traces_h.TraceViewQueryService(client)
        attr_rows = traces_h.read_attribute_values(
            trace_service, [(PROJECT, TRACE_A)], ["fi", "fi.skill"]
        )
        decoded = {
            r["attribute_key"]: json.loads(r["attribute_value_json"]) for r in attr_rows
        }
        assert decoded == {"fi": stored_fi, "fi.skill": kept_skill}

        # W3-1 live: numeric breakdown emits "10.0" and "10.5" (including period aggregate).
        builder = dash.DashboardQueryBuilder(
            _dash_config(
                [{"name": "amount", "type": "custom_attribute", "attribute_type": "number"}]
            )
        )
        builder.include_period_aggregate = True
        sql, params = builder.build_metric_query(
            {"id": "span_count", "name": "span_count", "type": "system_metric", "aggregation": "count"}
        )
        dash_rows = service.execute(sql, params).as_dicts()
        envelope = builder.format_results(
            [({"id": "span_count", "name": "span_count", "type": "system_metric"}, dash_rows)],
            gate_breakdowns=False,
        )
        by_name = {s["name"]: s for s in envelope["metrics"][0]["series"]}
        assert set(by_name) == {"10.0", "10.5"}
        assert by_name["10.0"]["aggregate_value"] == 1.0
        assert by_name["10.5"]["aggregate_value"] == 1.0


def _live_span(trace_id: str, span_id: str, **extra: Any) -> dict[str, Any]:
    start = extra.pop("start", T0)
    default_end = (
        start + timedelta(milliseconds=extra["latency_ms"])
        if "latency_ms" in extra
        else start
    )
    end = extra.pop("end_time", default_end)
    return span_row(
        {
            "project_id": PROJECT,
            "org_id": _uid("org"),
            "trace_id": trace_id,
            "id": span_id,
            "name": span_id,
            "observation_type": "chain",
            "start_time": start,
            "end_time": end,
            "status": "OK",
            "created_at": start,
            "updated_at": start,
            **extra,
        },
        ingested_at_ns=epoch_ns(T0),
    )


# What a numeric attribute may hold, by the name its series gets.
MIXED_NUMBERS = {
    "10.0": [10, "10", "10.0", "1e1", "+10", " 10 "],
    "10.5": [10.5, "10.5"],
    "0.0": [0, "-0", "0.0"],
    "1e+16": [1e16, "1e16"],
    "\uff11\uff10": ["\uff11\uff10"],
    "1_0": ["1_0"],
    "abc": ["abc"],
    "nan": ["nan"],
    "inf": ["inf"],
    "Infinity": ["Infinity"],
    "1e400": ["1e400"],
    "true": [True, "true"],
    dash.NOT_SET_LABEL: [""],
}


@pytest.mark.skipif(not BINARY, reason="TRAJECTDB_BINARY not set")
def test_live_mixed_numbers_are_one_group_before_they_are_aggregated(monkeypatch):
    held = [(name, value) for name, values in MIXED_NUMBERS.items() for value in values]
    latencies: dict[str, list[int]] = {}
    spans = []
    for number, (name, value) in enumerate(held):
        latency = (number + 1) ** 2
        latencies.setdefault(name, []).append(latency)
        spans.append(
            _live_span(
                _uid(f"mixed-{number}"),
                f"mixed-{number}",
                latency_ms=latency,
                span_attributes={"amount": value, "took": latency},
            )
        )
    spans.append(_live_span(_uid("mixed-none"), "mixed-none", latency_ms=999))

    def exact(level: float, values: list[int]) -> int:
        """``quantileExact``: one of the values, never one between two."""
        return sorted(values)[int(level * len(values))]

    expected = {
        "count": len,
        "sum": sum,
        "avg": lambda values: sum(values) / len(values),
        "p50": lambda values: exact(0.5, values),
        "p95": lambda values: exact(0.95, values),
    }
    took = {"type": "custom_attribute", "attribute_key": "took", "attribute_type": "number"}
    latency = {"type": "system_metric", "id": "latency"}
    with trajectdb("s2-mixed") as client:
        service = TrajectDbQueryService(client)
        client.insert_rows("spans", spans)

        def read(breakdowns: list[dict[str, Any]], metric: dict[str, Any], **config: Any):
            builder = dash.DashboardQueryBuilder(_dash_config(breakdowns, **config))
            builder.include_period_aggregate = True
            sql, params = builder.build_metric_query(metric)
            rows = service.execute(sql, params).as_dicts()
            info = builder.metric_info(metric)
            _, shown = _day_bucket(builder)
            return sql, rows, _published(builder, info, rows, "format_results"), shown

        for source in (took, latency):
            for aggregation, over in expected.items():
                sql, rows, by_name, shown = read(
                    NUMERIC, {**source, "name": "m", "aggregation": aggregation}
                )
                # Still told from groups of stored columns, where it can be.
                fast = source is latency and aggregation not in ("p50", "p95")
                assert ("spans_by_column" in sql) is fast
                # No group shares its name with another one, so none is dropped.
                assert len(rows) == 2 * len(MIXED_NUMBERS)
                assert set(by_name) == set(MIXED_NUMBERS)
                for name, values in latencies.items():
                    wanted = pytest.approx(over(values), abs=1e-5)
                    assert _values(by_name[name]) == {shown: wanted}, (name, aggregation)
                    assert by_name[name]["aggregate_value"] == wanted, (name, aggregation)

        # A part of a joined label is merged as well, and keeps the server's text.
        status = {"name": "status", "type": "system_metric"}
        count = {"type": "system_metric", "id": "span_count", "name": "m", "aggregation": "count"}
        _, _, by_name, shown = read([*NUMERIC, status], count)
        assert _values(by_name["10 / OK"]) == {shown: 6}
        assert "10.0 / OK" not in by_name

        # A text attribute keeps every spelling apart.
        text = [{**NUMERIC[0], "attribute_type": "string"}]
        _, _, by_name, shown = read(text, count)
        assert _values(by_name["10.0"]) == {shown: 1}

        # The values seen most often are ranked as merged, too.
        _, _, by_name, shown = read(
            NUMERIC,
            count,
            group_by={"type": "attribute", "key": "amount", "limit": 2},
            organization_id=_uid("org"),
            workspace_id=_uid("workspace"),
        )
        assert _values(by_name["10"]) == {shown: 6}

        # An eval is grouped by the number on the root of its trace.
        template = _uid("template")
        monkeypatch.setattr(
            dash.DashboardQueryBuilder, "_eval_template", lambda self, item, fallback: template
        )
        client.insert_rows(
            "pg_usage_apicalllog",
            [
                {
                    "id": str(number),
                    "deleted": False,
                    "_peerdb_version": 1,
                    "organization_id": _uid("org"),
                    "workspace_id": _uid("workspace"),
                    "status": "success",
                    "source": "tracer",
                    "source_id": template,
                    "created_at": T0.isoformat(),
                    "config": json.dumps(
                        {
                            "trace_id": _uid(f"mixed-{number}"),
                            "project_id": PROJECT,
                            "output": {"output": (number + 1) / 100},
                        }
                    ),
                }
                for number in range(len(held))
            ],
        )
        scores: dict[str, list[float]] = {}
        for number, (name, _) in enumerate(held):
            scores.setdefault(name, []).append((number + 1) / 100)
        for aggregation in ("avg", "p50"):
            _, rows, by_name, shown = read(
                NUMERIC,
                {"type": "eval_metric", "name": "e", "aggregation": aggregation},
                workspace_id=_uid("workspace"),
            )
            assert len(rows) == len(MIXED_NUMBERS)
            assert {name: _values(series) for name, series in by_name.items()} == {
                name: {shown: pytest.approx(expected[aggregation](values), abs=1e-5)}
                for name, values in scores.items()
            }


@pytest.mark.skipif(not BINARY, reason="TRAJECTDB_BINARY not set")
def test_live_only_a_stored_extra_key_is_proven_to_be_the_spans():
    later = T0 + timedelta(milliseconds=5)
    # name: (the older span, the newer span, the value that is served)
    cases: dict[str, tuple[dict[str, Any], dict[str, Any], Any]] = {
        "own-equals-resource": (
            {"span_attributes": {"k": {"v": "old"}}},
            {"span_attributes": {"k": {"v": "new"}}, "resource_attributes": {"k": {"v": "new"}}},
            {"v": "new"},
        ),
        "own-bool-resource-number": (
            {"span_attributes": {"k": {"x": 2}}},
            {"span_attributes": {"k": {"x": True}}, "resource_attributes": {"k": {"x": 1}}},
            {"x": True},
        ),
        "resource-object-is-a-copy": (
            {"span_attributes": {"k": {"x": 2}}},
            {"resource_attributes": {"k": {"x": 1}}},
            {"x": 2},
        ),
        "resource-text-is-a-copy": (
            {"span_attributes": {"k": "own"}},
            {"resource_attributes": {"k": "shop"}},
            "own",
        ),
        "resource-only": (
            {"resource_attributes": {"k": "old"}},
            {"resource_attributes": {"k": "new"}},
            "new",
        ),
        "digits": (
            {"span_attributes": {"k": {"x": 1}}},
            {"span_attributes": {"k": {"x": 2}}, "resource_attributes": {"k": LONG_NUMBER}},
            {"x": 2},
        ),
        "deep": (
            {"span_attributes": {"k": {"x": 1}}},
            {"span_attributes": {"k": {"x": 2}}, "resource_attributes": {"k": DEEP_ARRAY}},
            {"x": 2},
        ),
        # The limit of TrajectDB 1.14.2: the newer span did send "new" itself, but
        # its stored row is that of a span that only has it from its resource.
        "own-text-equals-resource": (
            {"span_attributes": {"k": "old"}},
            {"span_attributes": {"k": "new"}, "resource_attributes": {"k": "new"}},
            "old",
        ),
    }
    with trajectdb("s2-provenance") as client:
        client.insert_rows(
            "spans",
            [
                row
                for name, (older, newer, _) in cases.items()
                for row in (
                    _live_span(_uid(name), f"{name}-b", **older),
                    _live_span(_uid(name), f"{name}-a", start=later, **newer),
                )
            ],
        )
        found = traces_h.read_attribute_values(
            traces_h.TraceViewQueryService(client), [(PROJECT, _uid(name)) for name in cases], ["k"]
        )
    served = {row["trace_id"]: json.loads(row["attribute_value_json"]) for row in found}
    for name, (_, _, expected) in cases.items():
        assert repr(served[_uid(name)]) == repr(expected), name
