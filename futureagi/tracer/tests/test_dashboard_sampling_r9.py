"""Sampling round-9 contracts (lens #3820).

* A trace or span counts once, at one probability, even when some of its spans
  are stamped and others (downstream or pre-cutover) are not.
* Count states hash identities instead of storing serialized identity tuples,
  so a project that never samples keeps the base ``uniqExact`` cost.
* Only weighted metrics read the sampling Maps. Latency, Error Rate and other
  unweighted statistics keep their narrow column reads.
* A trace snapshot must attest the sampling-aware formatter before it renders.

Execution checks run the emitted value expression in an embedded chdb when it
is installed; the structural checks below run everywhere.
"""

import json
import re

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_dashboard_sampling_sql import (
    LABEL,
    compile_metric,
    config,
    expression,
    metric,
)

pytestmark = pytest.mark.unit

SAMPLING_READS = re.compile(
    r"fi\.sampling|span_attr_str|attrs_string|metric_sampling_ratio|group_sampling_ratio"
)


@pytest.fixture(params=[DashboardQueryBuilder, DashboardQueryBuilderV2], ids=["v1", "v2"])
def builder_type(request):
    return request.param


# ---------------------------------------------------------------------------
# P2-1 / P2-2: one probability per identity, hashed identity state
# ---------------------------------------------------------------------------


def _chdb_value(value_sql, rows):
    """Evaluate one emitted aggregate over (trace_id, id, ratio, validated) rows."""
    session_module = pytest.importorskip("chdb.session")
    session = session_module.Session()
    try:
        session.query(
            "CREATE TABLE r9_spans (trace_id String, id String, "
            "span_attr_num Map(String, Float64), span_attr_str Map(String, String), "
            "attrs_number Map(String, Float64), attrs_string Map(String, String)) "
            "ENGINE = Memory"
        )
        values = []
        for trace_id, span_id, ratio, validated in rows:
            numbers = "map()" if ratio is None else f"map('fi.sampling.ratio', {float(ratio)})"
            strings = "map('fi.sampling.ratio.validated', 'true')" if validated else "map()"
            values.append(f"('{trace_id}', '{span_id}', {numbers}, {strings}, {numbers}, {strings})")
        session.query(f"INSERT INTO r9_spans VALUES {', '.join(values)}")
        result = session.query(f"SELECT {value_sql} AS value FROM r9_spans", "JSONEachRow")
        return json.loads(str(result).strip().splitlines()[0])["value"]
    finally:
        session.close()


# Trace T: a traceAI root sampled at 0.1 plus an unstamped downstream span and
# a pre-cutover span (both effective 1.0). Trace U: never sampled. Trace V: two
# stamped spans at 0.5 that both survived.
MIXED_TRACES = [
    ("T", "t-root", 0.1, True),
    ("T", "t-downstream", None, False),
    ("T", "t-legacy", 0.1, False),
    ("U", "u-root", None, False),
    ("V", "v-root", 0.5, True),
    ("V", "v-child", 0.5, True),
]


@pytest.mark.parametrize("aggregation", ["count", "count_distinct"])
def test_trace_count_uses_one_probability_per_trace(builder_type, aggregation):
    _, sql, _ = compile_metric(builder_type, metric("trace_count", aggregation))
    value = expression(sql, "value")
    # T represents 10 traces, U one, V two: 13. Pairing each trace with every
    # distinct probability it carries would count T twice (10 + 1).
    assert _chdb_value(value, MIXED_TRACES) == pytest.approx(13)


def test_span_count_deduplicates_repeated_span_rows(builder_type):
    _, sql, _ = compile_metric(builder_type, metric("span_count", "count"))
    value = expression(sql, "value")
    # Join fan-out repeats a span row; it still represents 1/p spans once.
    rows = [*MIXED_TRACES, ("V", "v-child", 0.5, True)]
    assert _chdb_value(value, rows) == pytest.approx(10 + 1 + 1 + 1 + 2 + 2)


def test_unsampled_counts_equal_exact_distinct_counts(builder_type):
    _, sql, _ = compile_metric(builder_type, metric("trace_count", "count"))
    rows = [("A", "a1", None, False), ("A", "a2", None, False), ("B", "b1", 1.0, True)]
    assert _chdb_value(expression(sql, "value"), rows) == 2


@pytest.mark.parametrize("name,identity", [("trace_count", "trace_id"), ("span_count", "id")])
@pytest.mark.parametrize("shape", ["flat", "breakdown", "group-by", "annotation"])
@pytest.mark.parametrize("period", [False, True])
def test_count_state_hashes_identities_and_keeps_exact_base(builder_type, name, identity, shape, period):
    item = metric(name, "count")
    query = config([item])
    if shape == "annotation":
        query["breakdowns"] = [{"name": LABEL, "label_id": LABEL, "type": "annotation_metric", "output_type": "numeric"}]
    elif shape == "group-by":
        query["group_by"] = {"type": "attribute", "key": "customer.tier", "limit": 2}
        query["breakdowns"] = [{"name": "customer.tier", "type": "custom_attribute", "attribute_type": "string"}]
    elif shape == "breakdown":
        query["breakdowns"] = [{"name": "model", "type": "system_metric"}]
    _, sql, _ = compile_metric(builder_type, item, query, period=period)
    value = expression(sql, "value")
    assert "groupUniqArray" not in value, "Do not store serialized identity tuples"
    assert "tuple(" not in value
    # The exact base count is the unchanged uniqExact over the identity; only
    # sampled identities enter a hashed per-identity probability state.
    assert re.search(rf"uniqExact\((?:s\.)?(?:{identity}|group_metric_value)\)", value), value
    assert "sipHash128(" in value
    assert re.search(r"minMapIf\(", value)
    assert re.search(r"< 1", value)


# ---------------------------------------------------------------------------
# P2-3: unweighted metrics keep narrow columns
# ---------------------------------------------------------------------------


UNWEIGHTED = [
    ("latency", "p95"),
    ("latency", "avg"),
    ("error_rate", "avg"),
    ("cost", "avg"),
    ("tokens", "max"),
]

# Distinct counts are not extrapolated, but sampling can drop whole identities,
# so they read the ratio for the estimated flag only (local lens on r9).
DISTINCT = [("session_count", "count"), ("model", "count")]


@pytest.mark.parametrize("name,aggregation", UNWEIGHTED)
@pytest.mark.parametrize("shape", ["flat", "breakdown", "group-by", "annotation"])
def test_unweighted_system_metrics_do_not_read_sampling_maps(builder_type, name, aggregation, shape):
    item = metric(name, aggregation)
    query = config([item])
    if shape == "annotation":
        query["breakdowns"] = [{"name": LABEL, "label_id": LABEL, "type": "annotation_metric", "output_type": "numeric"}]
    elif shape == "group-by":
        query["group_by"] = {"type": "tag", "key": "tags", "limit": 2}
        query["breakdowns"] = [{"type": "system_metric", "name": "tag", "source": "traces"}]
    elif shape == "breakdown":
        query["breakdowns"] = [{"name": "provider", "type": "system_metric"}]
    _, sql, params = compile_metric(builder_type, item, query)
    assert not SAMPLING_READS.search(sql), sql
    assert "fi.sampling.ratio" not in params.values()
    assert expression(sql, "estimated") == "0"


@pytest.mark.parametrize("aggregation", ["avg", "sum", "p95", "max"])
@pytest.mark.parametrize("shape", ["flat", "breakdown", "group-by"])
def test_unweighted_custom_metrics_do_not_read_string_map(builder_type, aggregation, shape):
    item = metric("quality", aggregation, type="custom_attribute", attribute_key="quality", attribute_type="number")
    query = config([item])
    if shape != "flat":
        query["breakdowns"] = [{"name": "model", "type": "system_metric"}]
    if shape == "group-by":
        query["group_by"] = {"type": "attribute", "key": "customer.tier", "limit": 2}
        query["breakdowns"] = [{"name": "customer.tier", "type": "custom_attribute", "attribute_type": "string"}]
    _, sql, params = compile_metric(builder_type, item, query)
    assert "fi.sampling" not in sql
    assert "sampling_ratio" not in sql
    assert expression(sql, "estimated") == "0"


@pytest.mark.parametrize("aggregation", ["avg", "p95"])
@pytest.mark.parametrize("breakdown", [False, True])
def test_v2_latest_custom_unweighted_winner_omits_probability(aggregation, breakdown):
    item = metric("quality", aggregation, type="custom_attribute", attribute_key="quality", attribute_type="number")
    query = config([item])
    if breakdown:
        query["breakdowns"] = [{"name": "customer.tier", "type": "custom_attribute", "attribute_type": "string"}]
    builder = DashboardQueryBuilderV2(query)
    sql, _ = builder._build_metric_query_for_snapshot_mode(builder.metrics[0], latest_state=True)
    assert "fi.sampling" not in sql
    assert "metric_sampling_ratio" not in sql
    assert expression(sql, "estimated") == "0"


@pytest.mark.parametrize("name,aggregation", [
    ("trace_count", "count"), ("span_count", "count"), ("latency", "count"),
    ("cost", "sum"), ("total_tokens", "sum"),
])
def test_weighted_system_metrics_still_read_probability(builder_type, name, aggregation):
    _, sql, _ = compile_metric(builder_type, metric(name, aggregation))
    assert "fi.sampling.ratio" in expression(sql, "value")
    assert "fi.sampling.ratio" in expression(sql, "estimated")


def test_v2_latest_custom_count_still_carries_probability():
    item = metric("quality", "count", type="custom_attribute", attribute_key="quality", attribute_type="number")
    builder = DashboardQueryBuilderV2(config([item]))
    sql, _ = builder._build_metric_query_for_snapshot_mode(builder.metrics[0], latest_state=True)
    assert expression(sql, "value") == "sum(1.0 / metric_sampling_ratio)"
    assert expression(sql, "estimated") == "max(metric_sampling_ratio < 1)"
    assert "custom_metric_source.attrs_number['fi.sampling.ratio']" in sql


# ---------------------------------------------------------------------------
# P3-4: unstamped trace snapshots are not renderable
# ---------------------------------------------------------------------------


def _complete_payload(**extra):
    return {
        "metrics": [{"query_complete": True, "query_status": "complete", "query_sampled": False}],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        **extra,
    }


TRACE_IDENTITY = {"workspace_id": "w", "query_config": {}, "trace_snapshot_semantics": "sampled-complete-series-v3"}


def test_trace_snapshot_from_pre_sampling_worker_is_not_renderable():
    from tracer.views.dashboard import _dashboard_snapshot_is_renderable

    # An old worker never formats the sampling disclosure.
    assert _dashboard_snapshot_is_renderable(_complete_payload(), TRACE_IDENTITY) is False
    assert _dashboard_snapshot_is_renderable(_complete_payload(estimated=None), TRACE_IDENTITY) is False


@pytest.mark.parametrize("estimated", [False, True])
def test_stamped_trace_snapshot_renders(estimated):
    from tracer.views.dashboard import _dashboard_snapshot_is_renderable

    assert _dashboard_snapshot_is_renderable(_complete_payload(estimated=estimated), TRACE_IDENTITY) is True


def test_non_trace_snapshots_need_no_sampling_stamp():
    from tracer.views.dashboard import _dashboard_snapshot_is_renderable

    identity = {"workspace_id": "w", "query_config": {}}
    assert _dashboard_snapshot_is_renderable(_complete_payload(), identity) is True
    assert _dashboard_snapshot_is_renderable(_complete_payload()) is True


def test_snapshot_cache_reads_reject_unstamped_trace_payloads_as_misses():
    """The cache itself must treat an old worker's payload as a miss.

    Otherwise a refresh-running probe or an explicit refresh returns it raw,
    bypassing the renderability gate (review of #4288).
    """
    from unittest.mock import patch

    from tracer.views.dashboard import _read_public_dashboard_query

    calls = []

    def lookup(namespace, identity, **kwargs):
        calls.append(kwargs)
        return {"query_status": "pending"}

    query = {"metrics": [], "granularity": "day", "time_range": {}}
    with (
        patch("tracer.views.dashboard.read_or_schedule_exact_snapshot", side_effect=lookup),
        patch("tracer.views.dashboard._dashboard_refresh_or_degraded", return_value={}),
        patch("tracer.views.dashboard._pending_dashboard_payload", return_value={}),
    ):
        _read_public_dashboard_query(query, cache_identity=TRACE_IDENTITY, refresh=True, try_rollup=False)
    accept = calls[0].get("accept_snapshot")
    assert accept is not None
    assert accept(_complete_payload()) is False
    assert accept(_complete_payload(estimated=False)) is True


def test_widget_snapshot_probe_rejects_unstamped_trace_payloads():
    from types import SimpleNamespace
    from unittest.mock import patch

    from tracer.tests.test_dashboard_period_aggregate_sweep import config
    from tracer.views.dashboard import DashboardWidgetViewSet

    calls = []

    def lookup(namespace, identity, **kwargs):
        calls.append(kwargs)
        return {**_complete_payload(estimated=False), "label": "x"}

    workspace = SimpleNamespace(id="22222222-2222-4222-8222-222222222222", organization_id="33333333-3333-4333-8333-333333333333")
    with (
        patch("tracer.views.dashboard._materialize_dashboard_query_scope", side_effect=lambda value, *_a, **_kw: value),
        patch("tracer.views.dashboard._bind_dashboard_annotation_completeness", side_effect=lambda value, *_a, **_kw: value),
        patch("tracer.views.dashboard.read_or_schedule_exact_snapshot", side_effect=lookup),
    ):
        DashboardWidgetViewSet()._execute_ch_query_config({**config(), "filters": []}, workspace)
    accept = calls[0].get("accept_snapshot")
    assert accept is not None
    assert accept(_complete_payload()) is False
    assert accept(_complete_payload(estimated=True)) is True

@pytest.mark.parametrize("name,aggregation", DISTINCT)
@pytest.mark.parametrize("shape", ["flat", "breakdown", "group-by", "annotation"])
def test_distinct_counts_read_sampling_only_for_the_flag(builder_type, name, aggregation, shape):
    item = metric(name, aggregation)
    query = config([item])
    if shape == "annotation":
        query["breakdowns"] = [{"name": LABEL, "label_id": LABEL, "type": "annotation_metric", "output_type": "numeric"}]
    elif shape == "group-by":
        query["group_by"] = {"type": "tag", "key": "tags", "limit": 2}
        query["breakdowns"] = [{"type": "system_metric", "name": "tag", "source": "traces"}]
    elif shape == "breakdown":
        query["breakdowns"] = [{"name": "provider", "type": "system_metric"}]
    _, sql, _params = compile_metric(builder_type, item, query)
    assert SAMPLING_READS.search(sql), sql
    # The value itself is an exact distinct count, never 1/ratio-weighted;
    # only the estimated flag reads the probability.
    assert "1.0 / r" not in sql and "/ group_sampling_ratio" not in sql, sql
    assert "sampling" not in expression(sql, "value"), sql
    assert "sampling" in expression(sql, "estimated"), sql


@pytest.mark.parametrize("shape", ["flat", "breakdown", "group-by"])
def test_custom_count_distinct_reads_sampling_only_for_the_flag(builder_type, shape):
    item = metric("quality", "count_distinct", type="custom_attribute", attribute_key="quality", attribute_type="number")
    query = config([item])
    if shape != "flat":
        query["breakdowns"] = [{"name": "model", "type": "system_metric"}]
    if shape == "group-by":
        query["group_by"] = {"type": "attribute", "key": "customer.tier", "limit": 2}
        query["breakdowns"] = [{"name": "customer.tier", "type": "custom_attribute", "attribute_type": "string"}]
    _, sql, _params = compile_metric(builder_type, item, query)
    assert "sampling" not in expression(sql, "value"), sql
    assert "sampling" in expression(sql, "estimated"), sql


def test_v2_latest_custom_count_distinct_carries_probability_for_the_flag():
    item = metric("quality", "count_distinct", type="custom_attribute", attribute_key="quality", attribute_type="number")
    builder = DashboardQueryBuilderV2(config([item]))
    sql, _ = builder._build_metric_query_for_snapshot_mode(builder.metrics[0], latest_state=True)
    assert "metric_sampling_ratio" not in expression(sql, "value")
    assert expression(sql, "estimated") == "max(metric_sampling_ratio < 1)"
