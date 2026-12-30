from __future__ import annotations

import inspect
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.trajectdb import bounded_graph_reads, graph_dispatch
from tracer.services.trajectdb.bounded_graph_reads import (
    GraphCandidateSample,
    read_graph_candidates,
)
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder

PROJECT_ID = "00000000-0000-4000-8000-000000000901"
EVAL_ID = "00000000-0000-4000-8000-000000000902"
LABEL_ID = "00000000-0000-4000-8000-000000000903"
START = datetime(2026, 1, 1, 0, 0)
END = START + timedelta(minutes=5)


def _unix_microseconds(value: datetime) -> int:
    epoch = datetime(1970, 1, 1)
    delta = value - epoch
    return delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds


def _date_filter(start: datetime = START, end: datetime = END) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


def _date_bound_filter(operation: str, value: datetime) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": operation,
            "filter_value": value.isoformat(),
        },
    }


def _attribute_filter(
    key: str,
    value,
    *,
    filter_type: str = "text",
    filter_op: str = "equals",
) -> dict:
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": value,
        },
    }


def _system_text_filter(
    key: str,
    value: str,
    *,
    filter_op: str = "equals",
) -> dict:
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": filter_op,
            "filter_value": value,
        },
    }


def _annotation_filter(label_id: str, value: object) -> dict:
    return {
        "column_id": label_id,
        "filter_config": {
            "col_type": "ANNOTATION",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": value,
        },
    }


class _Result(SimpleNamespace):
    def __init__(self, rows):
        super().__init__(data=rows, columns=list(rows[0]) if rows else [])


def _span_wire_row(row):
    """Supply actual V2 projected fields, preserving explicit empty/invalid values."""
    return {
        "project_id": PROJECT_ID,
        "observation_type": "SPAN",
        "service_name": "graph-fixture",
        **row,
    }


def _span_physical_key(row):
    return (
        row["project_id"],
        row["trace_id"],
        row["id"],
        row["start_time"].replace(minute=0, second=0, microsecond=0),
        row["observation_type"],
        row["service_name"],
    )


class _CandidateAnalytics:
    def __init__(self, *, observe_type: str, rows: list[dict]):
        self.observe_type = observe_type
        self.rows = (
            [_span_wire_row(row) for row in rows] if observe_type == "span" else rows
        )
        self.calls = []

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, params, timeout_ms, settings))
        seed_column = "trace_id" if self.observe_type == "trace" else "id"
        if "filter_anchor_limit" in params:
            anchor_start = params.get("filter_anchor_start")
            anchor_end = params.get("filter_anchor_end")
            anchor_rows = [
                row
                for row in self.rows
                if (
                    anchor_start is None
                    or anchor_end is None
                    or anchor_start <= row["start_time"] < anchor_end
                )
            ]
            if params.get("filter_graph_key_witness"):
                # The production probe follows the physical-key suffix with
                # descending hour/identity order. Model its newest-first
                # witness diversity instead of preserving fixture insertion.
                anchor_rows.sort(
                    key=lambda row: (row["start_time"], str(row[seed_column])),
                    reverse=True,
                )
            if self.observe_type == "span":
                seen = set()
                rows = []
                for row in anchor_rows:
                    identity = _span_physical_key(row)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    rows.append(
                        {
                            "project_id": row["project_id"],
                            "trace_id": row["trace_id"],
                            "id": row["id"],
                            "start_time": row["start_time"],
                            "observation_type": row["observation_type"],
                            "service_name": row["service_name"],
                        }
                    )
                    if len(rows) >= params["filter_anchor_limit"]:
                        break
                return _Result(rows)
            return _Result(
                [
                    {"trace_id": trace_id}
                    for trace_id in list(
                        dict.fromkeys(str(row["trace_id"]) for row in anchor_rows)
                    )[: params["filter_anchor_limit"]]
                ]
            )
        if "filter_seed_limit" in params:
            slice_start = params["filter_slice_start"]
            slice_end = params["filter_slice_end"]
            before_start_us = params.get("filter_before_start_us")
            before_time = (
                datetime(1970, 1, 1) + timedelta(microseconds=before_start_us)
                if before_start_us is not None
                else None
            )
            before_id = params.get("filter_before_id")
            candidates = [
                row
                for row in self.rows
                if slice_start <= row["start_time"] < slice_end
                and (
                    before_time is None
                    or (row["start_time"], str(row[seed_column]))
                    < (before_time, str(before_id))
                )
            ]
            candidates.sort(
                key=lambda row: (row["start_time"], str(row[seed_column])),
                reverse=True,
            )
            seed_rows = []
            for row in candidates[: params["filter_seed_limit"]]:
                seed_row = {
                    seed_column: row[seed_column],
                    "start_time": row["start_time"],
                }
                if self.observe_type == "span":
                    seed_row.update(
                        {
                            field: row[field]
                            for field in (
                                "project_id",
                                "trace_id",
                                "observation_type",
                                "service_name",
                            )
                        }
                    )
                if self.observe_type == "trace" and row.get("root_span_id"):
                    seed_row["root_span_id"] = row["root_span_id"]
                seed_rows.append(seed_row)
            return _Result(seed_rows)
        candidate_key = (
            "candidate_trace_ids"
            if self.observe_type == "trace"
            else "candidate_span_ids"
        )
        allowed = set(params[candidate_key])
        return _Result([row for row in self.rows if str(row[seed_column]) in allowed])


class _LatestRareCandidateAnalytics(_CandidateAnalytics):
    """Model a common raw attribute whose latest-state match is rare."""

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        if "graph_eval_config_id" in params:
            self.calls.append((query, params, timeout_ms, settings))
            return _Result(
                [
                    {
                        "created_at": params["graph_start_date"] + timedelta(minutes=1),
                        "output_bool": None,
                        "output_float": 0.5,
                        "output_str": None,
                        "output_str_list": "[]",
                        "error": 0,
                    }
                ]
            )
        candidate_key = (
            "candidate_trace_ids"
            if self.observe_type == "trace"
            else "candidate_span_ids"
        )
        if candidate_key not in params:
            return super().execute_ch_query(
                query, params, timeout_ms=timeout_ms, settings=settings
            )
        self.calls.append((query, params, timeout_ms, settings))
        seed_column = "trace_id" if self.observe_type == "trace" else "id"
        allowed = set(params[candidate_key])
        return _Result(
            [
                row
                for row in self.rows
                if str(row[seed_column]) in allowed and row.get("matches_latest")
            ]
        )


class _CrossStratumTraceAnalytics:
    """Model one trace whose root and matching children occupy other strata."""

    def __init__(self, *, root_time: datetime, child_times: tuple[datetime, ...]):
        self.root_time = root_time
        self.child_times = child_times
        self.calls = []

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, params, timeout_ms, settings))
        if "filter_anchor_limit" in params:
            if any(
                params["filter_anchor_start"]
                <= child_time
                < params["filter_anchor_end"]
                for child_time in self.child_times
            ):
                return _Result([{"trace_id": "cross-stratum-trace"}])
            return _Result([])
        if "filter_seed_limit" in params:
            if (
                params["filter_slice_start"]
                <= self.root_time
                < params["filter_slice_end"]
            ):
                return _Result(
                    [
                        {
                            "trace_id": "cross-stratum-trace",
                            "root_span_id": "root-span",
                            "start_time": self.root_time,
                        }
                    ]
                )
            return _Result([])
        if "candidate_trace_ids" in params:
            request_start = params["candidate_start_date"]
            request_end = params["candidate_end_date"]
            children_match = all(
                request_start <= child_time < request_end
                for child_time in self.child_times
            )
            if (
                "cross-stratum-trace" in params["candidate_trace_ids"]
                and request_start <= self.root_time < request_end
                and children_match
            ):
                return _Result(
                    [
                        {
                            "trace_id": "cross-stratum-trace",
                            "root_span_id": "root-span",
                            "start_time": self.root_time,
                        }
                    ]
                )
            return _Result([])
        raise AssertionError("unexpected graph query")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("observe_type", "key", "value"),
    [
        ("trace", "final_status", "Rejected"),
        ("span", "prompt_slug", "agent_2_identity_disclosure"),
    ],
)
def test_filtered_graph_candidates_are_finite_latest_state_samples(
    observe_type, key, value
):
    identity_key = "trace_id" if observe_type == "trace" else "id"
    row = {
        identity_key: "trace-1" if observe_type == "trace" else "span-1",
        "root_span_id": "span-1",
        "start_time": START + timedelta(minutes=4),
        "latency_ms": 25.0,
        "cost": 0.1,
        "total_tokens": 11,
        "prompt_tokens": 7,
        "completion_tokens": 4,
        "status": "OK",
    }
    if observe_type == "span":
        row["trace_id"] = "trace-1"
    analytics = _CandidateAnalytics(observe_type=observe_type, rows=[row])

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[_date_filter(), _attribute_filter(key, value)],
        observe_type=observe_type,
    )

    assert sample.rows == ((_span_wire_row(row) if observe_type == "span" else row),)
    # Scalar typed Maps are authoritative. JSON/map/array filter types are
    # rejected before a query, so an exhausted scalar range is exact.
    assert sample.query_complete is True
    assert sample.query_status == "complete"
    assert sample.query_error_code is None
    assert len(analytics.calls) >= 2

    seed_query, seed_params, seed_timeout, seed_settings = analytics.calls[0]
    candidate_param = (
        "candidate_trace_ids" if observe_type == "trace" else "candidate_span_ids"
    )
    classify_query, classify_params, classify_timeout, classify_settings = next(
        call for call in analytics.calls if candidate_param in call[1]
    )
    if observe_type == "trace":
        normalized_seed_query = " ".join(seed_query.split())
        assert "SELECT trace_id FROM spans" in normalized_seed_query
        assert "SELECT DISTINCT" not in normalized_seed_query
        assert (
            "ORDER BY observation_type DESC, service_name DESC, "
            "toStartOfHour(start_time) DESC, trace_id DESC, id DESC"
            in normalized_seed_query
        )
        assert "LIMIT 1 BY trace_id" in normalized_seed_query
        assert seed_params["filter_anchor_limit"] == 513
    else:
        assert "LIMIT %(filter_anchor_limit)s" in seed_query
        assert seed_params["filter_anchor_limit"] == 513
        assert (
            "LIMIT 1 BY project_id, trace_id, id, toStartOfHour(start_time), observation_type, service_name"
            in " ".join(seed_query.split())
        )
    assert "argMax(" in classify_query
    if observe_type == "trace":
        assert "FINAL" not in classify_query
    else:
        # V2 span replay resolves one physical row before the compiler's
        # aggregates. Only immutable six-part keys may restrict that source;
        # producer-time and deletion predicates belong after replacement.
        assert "FINAL" not in classify_query
        source = classify_query.split("PREWHERE", 1)[1].split(
            ") AS latest_candidate_spans", 1
        )[0]
        assert "IN %(candidate_span_identities)s" in source
        assert "candidate_start_date" not in source
        assert "is_deleted = 0" not in source
        assert len(classify_params["candidate_span_identities"][0]) == 6
        assert "latest_is_deleted = 0" in classify_query
    assert classify_params[candidate_param] in {("trace-1",), ("span-1",)}
    assert seed_timeout <= bounded_graph_reads.GRAPH_CANDIDATE_DEADLINE_MS
    assert classify_timeout <= bounded_graph_reads.GRAPH_CANDIDATE_DEADLINE_MS
    assert seed_settings["max_threads"] == classify_settings["max_threads"] == 1


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_short_graph_map_filter_is_candidate_scoped(observe_type: str) -> None:
    identity_key = "trace_id" if observe_type == "trace" else "id"
    row = {
        identity_key: "trace-1" if observe_type == "trace" else "span-1",
        "root_span_id": "span-1",
        "start_time": START + timedelta(minutes=4),
    }
    if observe_type == "span":
        row["trace_id"] = "trace-1"
    analytics = _CandidateAnalytics(observe_type=observe_type, rows=[row])

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[
            _date_filter(),
            _attribute_filter(
                "customer.context",
                {"tier": "vip", "attempt": 2},
                filter_type="json",
                filter_op="contains",
            ),
        ],
        observe_type=observe_type,
    )

    assert sample.rows == ((_span_wire_row(row) if observe_type == "span" else row),)
    seed_query = analytics.calls[0][0]
    classify_query, classify_params, _, _ = next(
        call
        for call in analytics.calls
        if ("candidate_trace_ids" if observe_type == "trace" else "candidate_span_ids")
        in call[1]
    )
    assert "attributes_extra" not in seed_query
    assert "JSONExtractRaw(attributes_extra" in classify_query
    assert "vip" not in classify_query
    assert "vip" in classify_params.values()


@pytest.mark.unit
def test_zero_width_trace_graph_window_is_exact_without_a_query() -> None:
    analytics = _CandidateAnalytics(observe_type="trace", rows=[])

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[
            _date_filter(START, START),
            _attribute_filter("final_status", "Rejected"),
        ],
        observe_type="trace",
    )

    assert sample.rows == ()
    assert sample.query_complete is True
    assert sample.query_status == "complete"
    assert sample.window_start == sample.window_end == START
    assert analytics.calls == []


@pytest.mark.unit
def test_one_microsecond_trace_graph_window_keeps_exact_membership_bounds() -> None:
    window_end = START + timedelta(microseconds=1)
    row = {
        "trace_id": "trace-short",
        "root_span_id": "root-short",
        "start_time": START,
    }
    analytics = _CandidateAnalytics(observe_type="trace", rows=[row])

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[
            _date_filter(START, window_end),
            _attribute_filter("final_status", "Rejected"),
        ],
        observe_type="trace",
    )

    assert sample.rows == (row,)
    classifier_params = next(
        params for _, params, *_ in analytics.calls if "candidate_trace_ids" in params
    )
    assert classifier_params["candidate_start_date"] == START
    assert classifier_params["candidate_end_date"] == window_end


@pytest.mark.unit
def test_default_long_window_is_frozen_once_for_every_trace_stratum(
    monkeypatch,
) -> None:
    """A missing date filter must not derive a new ``now`` per builder."""

    frozen_start = datetime(2026, 6, 1)
    frozen_end = frozen_start + timedelta(days=30)
    original_parse_time_range = BaseQueryBuilder.parse_time_range
    default_calls = 0

    def drifting_default(filters, *, strict=False):
        nonlocal default_calls
        has_positive_time_leaf = any(
            (item.get("column_id") or item.get("columnId"))
            in {"created_at", "start_time"}
            and not BaseQueryBuilder.is_datetime_complement_filter(item)
            for item in filters
        )
        if has_positive_time_leaf:
            return original_parse_time_range(filters, strict=strict)
        default_calls += 1
        drift = timedelta(microseconds=default_calls)
        return frozen_start + drift, frozen_end + drift

    monkeypatch.setattr(
        BaseQueryBuilder,
        "parse_time_range",
        staticmethod(drifting_default),
    )
    analytics = _CandidateAnalytics(observe_type="trace", rows=[])

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[_system_text_filter("call_type", "LLM")],
        observe_type="trace",
    )

    assert sample.rows == ()
    assert sample.query_complete is False
    assert sample.query_status == "sampled"
    assert sample.query_error_code == "sample_limit"
    assert (
        sample.sampling_strata_completed
        == sample.sampling_strata
        == bounded_graph_reads.GRAPH_ANY_SPAN_STRATA
    )
    assert default_calls == 1
    seed_ranges = [
        (params["filter_slice_start"], params["filter_slice_end"])
        for _, params, *_ in analytics.calls
        if "filter_seed_limit" in params
    ]
    assert seed_ranges
    assert all(
        end - start == bounded_graph_reads.GRAPH_UNINDEXED_SAMPLE_SLICE
        for start, end in seed_ranges
    )
    assert max(end for _, end in seed_ranges) == frozen_end + timedelta(microseconds=1)


@pytest.mark.unit
def test_long_time_only_graph_covers_sparse_rows_outside_micro_slice() -> None:
    """The synthetic identity leaf must not turn time-only reads into samples."""

    window_start = START - timedelta(days=365)
    sparse_time = window_start + timedelta(days=17, minutes=1)
    row = {
        "trace_id": "sparse-time-only-trace",
        "root_span_id": "sparse-root",
        "start_time": sparse_time,
    }
    analytics = _CandidateAnalytics(observe_type="trace", rows=[row])

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[_date_filter(window_start, START)],
        observe_type="trace",
        allow_time_only_seed=True,
    )

    assert sample.rows == (row,)
    assert sample.query_complete is True
    assert sample.query_status == "complete"
    seed_ranges = [
        (params["filter_slice_start"], params["filter_slice_end"])
        for _, params, *_ in analytics.calls
        if "filter_seed_limit" in params
    ]
    assert len(seed_ranges) == bounded_graph_reads.GRAPH_ANY_SPAN_STRATA
    assert any(start <= sparse_time < end for start, end in seed_ranges)
    assert all(
        end - start > bounded_graph_reads.GRAPH_UNINDEXED_SAMPLE_SLICE
        for start, end in seed_ranges
    )


@pytest.mark.unit
def test_long_graph_map_filter_uses_bounded_strata_and_candidate_classifiers() -> None:
    long_start = START - timedelta(days=180)
    row = {
        "id": "span-1",
        "trace_id": "trace-1",
        # The unindexed lane samples the fixed five-minute tail of every
        # temporal stratum; keep this positive witness in the final tail.
        "start_time": END - timedelta(minutes=1),
    }
    analytics = _CandidateAnalytics(observe_type="span", rows=[row])

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[
            _date_filter(long_start, END),
            _attribute_filter(
                "customer.context",
                {"tier": "vip"},
                filter_type="map",
                filter_op="equals",
            ),
        ],
        observe_type="span",
        deadline_ms=8_000,
    )

    assert sample.rows == (_span_wire_row(row),)
    assert sample.query_complete is False
    assert sample.query_status == "sampled"
    assert all(
        "attributes_extra" not in query
        for query, params, *_ in analytics.calls
        if "filter_seed_limit" in params
    )
    classifiers = [
        (query, params)
        for query, params, *_ in analytics.calls
        if "candidate_span_ids" in params
    ]
    assert classifiers
    assert all("JSONExtractRaw(attributes_extra" in query for query, _ in classifiers)


@pytest.mark.unit
def test_trace_root_before_child_after_stratum_boundary_uses_full_membership_window():
    window_start = datetime(2026, 1, 1)
    window_end = window_start + timedelta(days=8)
    boundary = window_start + timedelta(days=2)
    root_time = boundary - timedelta(microseconds=1)
    child_time = boundary + timedelta(microseconds=1)
    analytics = _CrossStratumTraceAnalytics(
        root_time=root_time,
        child_times=(child_time,),
    )

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[
            _date_filter(window_start, window_end),
            _system_text_filter("call_type", "LLM"),
        ],
        observe_type="trace",
    )

    assert tuple(row["trace_id"] for row in sample.rows) == ("cross-stratum-trace",)
    assert sample.query_complete is False
    assert sample.query_status == "sampled"
    seed_calls = [call for call in analytics.calls if "filter_seed_limit" in call[1]]
    assert all("parent_span_id IS NULL" in query for query, *_ in seed_calls)
    assert any(
        params["filter_slice_start"] <= root_time < params["filter_slice_end"]
        for _, params, *_ in seed_calls
    )
    classifier_params = next(
        params for _, params, *_ in analytics.calls if "candidate_trace_ids" in params
    )
    assert classifier_params["candidate_start_date"] == window_start
    assert classifier_params["candidate_end_date"] == window_end


@pytest.mark.unit
def test_trace_multi_child_filters_match_across_separate_temporal_strata():
    window_start = datetime(2026, 1, 1)
    window_end = window_start + timedelta(days=8)
    root_time = window_start + timedelta(hours=6)
    child_times = (
        window_start + timedelta(days=2, hours=6),
        window_start + timedelta(days=6, hours=6),
    )
    analytics = _CrossStratumTraceAnalytics(
        root_time=root_time,
        child_times=child_times,
    )

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[
            _date_filter(window_start, window_end),
            # Keep one genuinely selective value-index companion so this test
            # exercises cross-stratum membership rather than the deliberately
            # sampled text/boolean graph lane.
            _attribute_filter("score", 0.5, filter_type="number"),
            _attribute_filter(
                "customer.context",
                {"tier": "vip"},
                filter_type="json",
                filter_op="contains",
            ),
        ],
        observe_type="trace",
    )

    assert tuple(row["trace_id"] for row in sample.rows) == ("cross-stratum-trace",)
    # Temporal child anchors found this positive candidate, but cannot prove
    # the absence of another trace whose sole child witness lies outside the
    # root window. The legacy candidate sampler must never label that set as
    # exact; exact aggregations use the exhaustive graph reader.
    assert sample.query_complete is False
    assert sample.query_status == "sampled"
    assert sample.query_error_code == "sample_limit"
    classifier_query, classifier_params, *_ = next(
        call for call in analytics.calls if "candidate_trace_ids" in call[1]
    )
    assert (
        sum("filter_anchor_limit" in params for _, params, *_ in analytics.calls)
        == bounded_graph_reads.GRAPH_TRACE_STRATA
    )
    assert (
        sum("candidate_trace_ids" in params for _, params, *_ in analytics.calls) == 1
    )
    assert classifier_params["candidate_start_date"] == window_start
    assert classifier_params["candidate_end_date"] == window_end
    assert classifier_query.count("countIf(") >= 3
    assert "filter_witness_0" not in classifier_query
    assert "filter_witness_1" not in classifier_query


@pytest.mark.unit
def test_map_number_boolean_and_multiple_predicates_share_one_finite_classifier():
    row = {
        "id": "span-1",
        "trace_id": "trace-1",
        "start_time": START + timedelta(minutes=4),
    }
    analytics = _CandidateAnalytics(observe_type="span", rows=[row])
    filters = [
        _date_filter(),
        _attribute_filter("score", 0.5, filter_type="number", filter_op="greater_than"),
        _attribute_filter("accepted", True, filter_type="boolean"),
        _attribute_filter("final_status", ["Rejected", "Accepted"], filter_op="in"),
    ]

    read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=filters,
        observe_type="span",
    )
    query, params, _, _ = analytics.calls[1]
    assert "attrs_number" in query
    assert "attrs_bool" in query
    assert "attrs_string" in query
    assert query.count(" AND ") >= 3
    assert ("rejected", "accepted") in params.values()


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_mixed_annotation_graph_reuses_candidate_scoped_list_classifier(
    observe_type,
):
    identity_key = "trace_id" if observe_type == "trace" else "id"
    row = {
        identity_key: "trace-1" if observe_type == "trace" else "span-1",
        "start_time": START + timedelta(minutes=4),
    }
    if observe_type == "trace":
        row["root_span_id"] = "span-1"
    else:
        row["trace_id"] = "trace-1"
    analytics = _CandidateAnalytics(observe_type=observe_type, rows=[row])

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[
            _date_filter(),
            _attribute_filter("final_status", "Rejected"),
            _annotation_filter(LABEL_ID, "approved"),
        ],
        observe_type=observe_type,
    )

    assert sample.query_complete is True
    assert sample.rows == ((_span_wire_row(row) if observe_type == "span" else row),)
    classify_query, classify_params, _, _ = analytics.calls[1]
    candidate_param = (
        "candidate_trace_ids" if observe_type == "trace" else "candidate_span_ids"
    )
    assert "model_hub_score AS s FINAL" in classify_query
    assert f"%({candidate_param})s" in classify_query
    assert classify_params[candidate_param] == (
        "trace-1" if observe_type == "trace" else "span-1",
    )


@pytest.mark.unit
def test_4096_matches_complete_at_exact_graph_ceiling():
    rows = [
        {
            "id": f"span-{index:04d}",
            "trace_id": f"trace-{index:04d}",
            "start_time": START + timedelta(milliseconds=index),
        }
        for index in range(4096)
    ]
    analytics = _CandidateAnalytics(observe_type="span", rows=rows)

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[_date_filter(), _attribute_filter("final_status", "Rejected")],
        observe_type="span",
    )

    assert len(sample.rows) == bounded_graph_reads.GRAPH_CANDIDATE_LIMIT
    assert sample.query_complete is True
    assert sample.query_status == "complete"
    assert sample.query_error_code is None
    assert sample.metadata()["query_sample_size"] == len(sample.rows)
    assert sample.metadata()["query_total_rows_lower_bound"] == len(sample.rows)


@pytest.mark.unit
def test_640th_structured_trace_returns_visible_sample_instead_of_blank_error():
    filters = [
        _date_filter(),
        _attribute_filter(
            "customer.context",
            {"tier": "vip", "attempt": 2},
            filter_type="json",
            filter_op="contains",
        ),
    ]
    rows = [
        {
            "trace_id": f"trace-{index:04d}",
            "root_span_id": f"span-{index:04d}",
            "start_time": START + timedelta(milliseconds=index),
        }
        for index in range(640)
    ]
    analytics = _CandidateAnalytics(observe_type="trace", rows=rows)

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=filters,
        observe_type="trace",
    )

    builder = bounded_graph_reads.TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        page_number=0,
        page_size=bounded_graph_reads.GRAPH_CANDIDATE_LIMIT,
        filters=filters,
        bounded_identity_only=True,
    )
    classify_batch_size = int(builder.recommended_filter_classify_batch_size() or 50)
    expected_limit = min(
        bounded_graph_reads.GRAPH_CANDIDATE_LIMIT,
        (classify_batch_size * bounded_graph_reads.GRAPH_TRACE_CLASSIFY_BATCH_BUDGET)
        - 1,
    )
    assert len(sample.rows) == expected_limit
    assert sample.query_complete is False
    assert sample.query_status == "sampled"
    assert sample.query_error_code == "sample_limit"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("lower_op", "upper_op"),
    [
        ("greater_than", "less_than"),
        ("greater_than_or_equal", "less_than_or_equal"),
    ],
)
def test_long_window_scalar_datetime_bounds_are_preserved_by_stratum_anchors(
    lower_op,
    upper_op,
):
    window_start = datetime(2026, 1, 1)
    window_end = window_start + timedelta(days=7)
    row = {
        "trace_id": "trace-middle",
        "root_span_id": "span-middle",
        "start_time": window_start + timedelta(days=3),
    }
    analytics = _CandidateAnalytics(observe_type="trace", rows=[row])
    filters = [
        _date_bound_filter(lower_op, window_start),
        _date_bound_filter(upper_op, window_end),
        _attribute_filter("score", 0.5, filter_type="number"),
    ]

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=filters,
        observe_type="trace",
    )

    assert sample.rows == (row,)
    assert sample.query_complete is False
    assert sample.query_status == "sampled"
    assert sample.query_error_code == "sample_limit"
    assert filters[0]["filter_config"]["filter_op"] == lower_op
    assert filters[1]["filter_config"]["filter_op"] == upper_op
    anchor_ranges = [
        (params["filter_anchor_start"], params["filter_anchor_end"])
        for _, params, *_ in analytics.calls
        if "filter_anchor_limit" in params
    ]
    expected_start = window_start + (
        timedelta(microseconds=1) if lower_op == "greater_than" else timedelta(0)
    )
    expected_end = window_end + (
        timedelta(microseconds=1) if upper_op == "less_than_or_equal" else timedelta(0)
    )
    assert len(anchor_ranges) == bounded_graph_reads.GRAPH_TRACE_STRATA
    assert anchor_ranges[0][0] == expected_start
    assert anchor_ranges[-1][1] == expected_end
    assert all(
        left_end == right_start
        for (_, left_end), (right_start, _) in zip(
            anchor_ranges,
            anchor_ranges[1:],
            strict=False,
        )
    )
    assert not any("filter_slice_start" in call[1] for call in analytics.calls)


@pytest.mark.unit
@pytest.mark.parametrize("window_days", [14, 180, 365])
def test_empty_temporal_child_anchors_do_not_prove_empty_trace_population(window_days):
    window_end = datetime(2026, 7, 31, 7)
    window_start = window_end - timedelta(days=window_days)
    analytics = _CandidateAnalytics(observe_type="trace", rows=[])

    sample = read_graph_candidates(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=[
            _date_filter(window_start, window_end),
            _attribute_filter("score", 0.5, filter_type="number"),
        ],
        observe_type="trace",
    )

    assert sample.rows == ()
    assert sample.query_complete is False
    assert sample.query_status == "sampled"
    assert sample.query_error_code == "sample_limit"


class _TraceUnionClassifierBuilder:
    def build_filter_match_query_from_seed_rows(
        self,
        candidate_rows,
        *,
        include_filter_witnesses,
    ):
        assert include_filter_witnesses is False
        return "SELECT trace_id", {
            "candidate_trace_ids": tuple(row["trace_id"] for row in candidate_rows)
        }


class _TraceUnionClassifierAnalytics:
    def __init__(self, *, fail_after=None):
        self.calls = []
        self.fail_after = fail_after

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, params, timeout_ms, settings))
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise ReadDeadlineExceeded("private classifier timeout")
        return _Result(
            [
                {
                    "trace_id": trace_id,
                    "root_span_id": f"root-{trace_id}",
                    "start_time": START + timedelta(seconds=index),
                }
                for index, trace_id in enumerate(params["candidate_trace_ids"])
            ]
        )


def _trace_union_stratum(count):
    return bounded_graph_reads._DeferredTraceStratum(
        builder=_TraceUnionClassifierBuilder(),
        candidate_rows=tuple(
            {
                "trace_id": f"trace-{index}",
                "root_span_id": f"seed-root-{index}",
                "start_time": START + timedelta(seconds=index),
            }
            for index in range(count)
        ),
    )


def _sample() -> GraphCandidateSample:
    return GraphCandidateSample(
        rows=(
            {
                "trace_id": "11111111-1111-4111-8111-111111111111",
                "root_span_id": "span-1",
                "start_time": START + timedelta(minutes=1),
            },
        ),
        query_complete=True,
        query_status="complete",
        query_error_code=None,
        window_start=START,
        window_end=END,
        elapsed_ms=5,
        query_count=2,
        rows_returned=2,
        result_payload_bytes=20,
        total_rows_lower_bound=1,
    )


class _DecorationAnalytics:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, params, timeout_ms, settings))
        return _Result(self.rows)


class _SequenceAnalytics:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, params, timeout_ms, settings))
        return _Result(self.responses.pop(0))


@pytest.mark.unit
def test_graph_response_contract_distinguishes_sampled_from_degraded():
    from tracer.serializers.filters import ObserveGraphDataResultSerializer

    complete = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
        }
    )
    degraded = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [],
            "query_complete": False,
            "query_status": "degraded",
            "query_error_code": "sample_limit",
        }
    )
    sampled = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [
                {
                    "timestamp": "2026-08-03T00:00:00Z",
                    "value": 12,
                    "primary_traffic": 1,
                }
            ],
            "query_complete": False,
            "query_status": "sampled",
            "query_error_code": "sample_limit",
            "query_sampled": True,
            "query_sampling_strategy": "time_stratified_latest_state",
            "query_sampling_strata": 8,
            "query_sampling_strata_completed": 8,
        }
    )
    invalid_sampled_data = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [
                {
                    "timestamp": "2026-08-03T00:00:00Z",
                    "value": 999,
                    "primary_traffic": 999,
                }
            ],
            "query_complete": False,
            "query_status": "degraded",
            "query_error_code": "sample_limit",
        }
    )
    incomplete_sample_coverage = ObserveGraphDataResultSerializer(
        data={
            "metric_name": "latency",
            "data": [],
            "query_complete": False,
            "query_status": "sampled",
            "query_error_code": "sample_limit",
            "query_sampling_strategy": "time_stratified_latest_state",
            "query_sampling_strata": 8,
            "query_sampling_strata_completed": 1,
        }
    )
    assert complete.is_valid(), complete.errors
    assert degraded.is_valid(), degraded.errors
    assert sampled.is_valid(), sampled.errors
    assert not invalid_sampled_data.is_valid()
    assert "data" in invalid_sampled_data.errors
    assert not incomplete_sample_coverage.is_valid()
    assert "query_sampling_strata_completed" in incomplete_sample_coverage.errors


@pytest.mark.unit
def test_graph_contract_empties_sampled_points_without_full_stratum_coverage():
    response = graph_dispatch.enforce_exact_graph_data_contract(
        {
            "metric_name": "latency",
            "data": [{"timestamp": START.isoformat(), "value": 999}],
            "query_complete": False,
            "query_status": "sampled",
            "query_error_code": "sample_limit",
            "query_sampling_strategy": "time_stratified_latest_state",
            "query_sampling_strata": 8,
            "query_sampling_strata_completed": 1,
        }
    )

    assert response["data"] == []
    assert response["query_status"] == "degraded"
    assert response["query_sampled"] is False


@pytest.mark.unit
def test_graph_views_bind_v2_and_have_no_postgres_telemetry_fallback():
    from tracer.views.observation_span import ObservationSpanView
    from tracer.views.trace import TraceView

    for view in (TraceView, ObservationSpanView):
        source = inspect.getsource(view.get_graph_methods)
        assert "V2AnalyticsQueryService" in source
        assert "AnalyticsQueryService()" not in source.replace(
            "V2AnalyticsQueryService()", ""
        )
        assert "_system_metric_graph_postgres" not in source
        assert "str(e)" not in source
        # The sole exception text exposed here is the typed principal-context
        # validation error returned as a 400. ClickHouse and unexpected server
        # failures retain static public messages below.
        assert source.count("str(exc)") == 1
        principal_handler = source.split(
            "except FilterPrincipalContextError as exc:", 1
        )[1]
        assert "bad_request(str(exc))" in principal_handler
        assert '"Graph data could not be loaded"' in source
        assert "isinstance(exc, BoundedGraphReadError)" in source
        assert "is_clickhouse_api_read_unavailable_error(exc)" in source
        assert "raise" in source


@pytest.mark.unit
def test_graph_namespace_validation_never_exposes_parser_exception_text():
    from tracer.views.observation_span import ObservationSpanView
    from tracer.views.project import ProjectView
    from tracer.views.trace import TraceView
    from tracer.views.trace_session import TraceSessionView

    graph_methods = (
        TraceView.get_graph_methods,
        ObservationSpanView.get_graph_methods,
        TraceSessionView.get_session_graph_data,
        ProjectView.get_users_aggregate_graph_data,
    )
    for method in graph_methods:
        source = inspect.getsource(method)
        namespace_handler = source.split("except ValueError:", 1)[1].split(
            "metric_type =", 1
        )[0]
        assert '"property_id is not valid for this graph endpoint"' in (
            namespace_handler
        )
        assert "str(" not in namespace_handler


USERS_GRAPH_ORG_ID = "00000000-0000-4000-8000-000000000904"
USERS_GRAPH_WORKSPACE_ID = "00000000-0000-4000-8000-000000000905"


class _AffordableUsersGraphAnalytics:
    """Answer the users graph's cost probe with a scan the wall affords.

    The dispatcher now costs the read before issuing it, and a fake that
    cannot answer that probe leaves the read UNCOSTED - which routes it to the
    background lane and never reaches the reader these tests exercise. The
    reader itself is patched in every test here, so no other statement is
    ever asked of this object.
    """

    supports_per_query_read_settings = True

    def __init__(self):
        self.probes = []

    def execute_ch_query(self, query, params=None, **kwargs):
        assert "EXPLAIN ESTIMATE" in query, "only the cost probe may reach this fake"
        self.probes.append((query, dict(params or {}), kwargs))
        return SimpleNamespace(
            data=[
                {
                    "database": "default",
                    "table": "spans",
                    "parts": 3,
                    "rows": 1_000,
                    "marks": 1,
                }
            ],
            columns=["database", "table", "parts", "rows", "marks"],
            query_time_ms=1,
        )


def _users_graph_snapshot_probe(monkeypatch, *, probe_result):
    """Record snapshot traffic and answer the cache-only probe deterministically.

    The real cache-only probe decorates a cold miss with ``query_refreshing``
    false; only a running refresh carries it as true. The stub reproduces that
    decoration so each dispatch branch is exercised by the state the cache
    actually publishes.
    """

    calls = []

    def _read_or_schedule(namespace, identity, **kwargs):
        calls.append((namespace, identity, kwargs))
        if kwargs.get("schedule_on_miss") is False:
            return probe_result(kwargs["pending_payload"])
        return {
            **kwargs["pending_payload"],
            "query_refreshing": True,
            "query_refresh_failed": False,
        }

    monkeypatch.setattr(
        graph_dispatch,
        "read_or_schedule_exact_snapshot",
        _read_or_schedule,
    )
    return calls


def _users_graph_reader(monkeypatch, *, outcome):
    reads = []

    def _reader(**kwargs):
        reads.append(kwargs)
        if isinstance(outcome, Exception):
            raise outcome
        return dict(outcome)

    monkeypatch.setattr(graph_dispatch, "read_exact_user_system_graph", _reader)
    return reads


def _users_graph_complete_payload() -> dict:
    return {
        "metric_name": "active_users",
        "data": [{"timestamp": START.isoformat(), "value": 3, "primary_traffic": 7}],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        "query_refreshing": False,
        "query_refresh_failed": False,
    }


def _users_graph_scheduling_fails(monkeypatch, *, error):
    """Answer the cache-only probe with a cold miss and fail the scheduling."""

    calls = []

    def _read_or_schedule(namespace, identity, **kwargs):
        calls.append((namespace, identity, kwargs))
        if kwargs.get("schedule_on_miss") is False:
            return {
                **kwargs["pending_payload"],
                "query_refreshing": False,
                "query_refresh_failed": False,
            }
        raise error

    monkeypatch.setattr(
        graph_dispatch,
        "read_or_schedule_exact_snapshot",
        _read_or_schedule,
    )
    return calls


