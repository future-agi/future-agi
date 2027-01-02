"""Eval score distribution mode of the dashboard query endpoint."""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.models.dashboard import DashboardWidget
from tracer.serializers.dashboard import (
    DISTRIBUTION_CHART_NEEDS_QUERY,
    DashboardPreviewQuerySerializer,
    DashboardQuerySerializer,
    DashboardWidgetSerializer,
)
from tracer.services.clickhouse.query_builders.dashboard import (
    InvalidMetricCombinationError,
    _distribution_edge,
)
from tracer.services.clickhouse.schema import (
    CDC_USAGE_APICALLLOG,
    _to_single_node_engine,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.exact_aggregation_cache import exact_payload_is_complete
from tracer.tests.test_dashboard_narrow_replay_ch25 import _SPANS_DDL
from tracer.tests.test_openrouter_broadcast_list_rollups_ch25 import _TRACES_DDL
from tracer.views.dashboard import _normalize_dashboard_query_filters

_TEMPLATE_ID = str(uuid.uuid4())

# Canonical filters exactly as the widget editor sends them: one on the eval
# row itself, one that joins the trace's root span.
_FILTERS = [
    {
        "column_id": "eval_source",
        "property_id": "system_attribute:all:eval_source",
        "source": "all",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": ["tracer"],
            "col_type": "SYSTEM_METRIC",
        },
    },
    {
        "column_id": "is_final",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    },
]


def _config(query_mode=None, **metric_overrides):
    config = {
        "project_ids": [str(uuid.UUID(int=1))],
        "organization_id": str(uuid.UUID(int=2)),
        "workspace_id": str(uuid.UUID(int=3)),
        "granularity": "day",
        "time_range": {
            "custom_start": "2026-01-01T00:00:00Z",
            "custom_end": "2026-01-08T00:00:00Z",
        },
        "metrics": [
            {
                "id": "quality",
                "name": "quality",
                "type": "eval_metric",
                "config_id": _TEMPLATE_ID,
                "output_type": "SCORE",
                "aggregation": "count",
                **metric_overrides,
            }
        ],
        "filters": _FILTERS,
    }
    if query_mode:
        config["query_mode"] = query_mode
    return _normalize_dashboard_query_filters(config)


def _build(query_mode=None, **metric_overrides):
    builder = DashboardQueryBuilderV2(_config(query_mode, **metric_overrides))
    # The public endpoint reads latest span state; build the same statement.
    builder._latest_state_spans_required = True
    return builder.build_metric_query(builder.metrics[0])


def _rows(*counts, low=0.0, high=1.0):
    return [
        {"bucket_index": index, "score_min": low, "score_max": high, "value": value}
        for index, value in counts
    ]


def _format(rows, **metric_info):
    builder = DashboardQueryBuilderV2(_config("distribution"))
    info = {"id": "quality", "name": "Quality", **metric_info}
    return builder.format_distribution_results([(info, rows)])


class TestDistributionBuckets:
    def test_bucket_edges_split_min_to_max_into_ten_with_closed_last_bucket(self):
        [metric] = _format(_rows((0, 2), (3, 1), (9, 4)))["metrics"]
        points = metric["series"][0]["data"]

        tenths = [round(step / 10, 1) for step in range(11)]
        assert [point["bucket_start"] for point in points] == tenths[:-1]
        assert [point["bucket_end"] for point in points] == tenths[1:]
        assert [point["value"] for point in points] == [2, 0, 0, 1, 0, 0, 0, 0, 0, 4]
        assert metric["unscored_count"] == 0
        assert metric["aggregation"] == "count"

    def test_bucket_edges_follow_a_negative_minimum(self):
        [metric] = _format(_rows((0, 1), (9, 1), low=-1.0, high=4.0))["metrics"]
        points = metric["series"][0]["data"]

        assert [point["bucket_start"] for point in points][:3] == [-1.0, -0.5, 0.0]
        assert points[-1] == {"bucket_start": 3.5, "bucket_end": 4.0, "value": 1}

    def test_equal_scores_keep_ten_zero_width_buckets_with_rows_in_the_first(self):
        [metric] = _format(_rows((0, 2), low=0.5, high=0.5))["metrics"]
        points = metric["series"][0]["data"]

        assert {(p["bucket_start"], p["bucket_end"]) for p in points} == {(0.5, 0.5)}
        assert [point["value"] for point in points] == [2] + [0] * 9

    def test_scores_on_edges_land_in_the_bucket_whose_reported_edges_hold_them(self):
        # The SQL counts the interior edges a score reaches, using the same
        # edge formula the formatter reports.
        sql = _build("distribution")[0]
        for i in range(1, 10):
            assert f"(dist_score >= (dist_lo * {10 - i} + dist_hi * {i}) / 10)" in sql

        [metric] = _format(_rows((0, 1), (5, 1), (9, 1), low=0.2, high=1.0))["metrics"]
        points = metric["series"][0]["data"]
        assert (points[0]["bucket_start"], points[-1]["bucket_end"]) == (0.2, 1.0)
        # 0.6 is an interior edge: it ends bucket 4 and starts bucket 5.
        assert points[4]["bucket_end"] == points[5]["bucket_start"] == 0.6

        edges = [point["bucket_start"] for point in points]
        for score in (0.2, 0.6, 1.0, *edges):
            # Python mirror of the SQL bucket rule.
            index = sum(score >= _distribution_edge(0.2, 1.0, i) for i in range(1, 10))
            point = points[index]
            assert point["bucket_start"] <= score
            assert score < point["bucket_end"] or (index == 9 and score == 1.0)
        assert sum(0.6 >= edge for edge in edges[1:]) == 5

    def test_empty_data_returns_no_buckets_and_no_unscored_rows(self):
        [metric] = _format([])["metrics"]

        assert metric["series"] == [{"name": "total", "data": []}]
        assert metric["unscored_count"] == 0

    def test_all_unscored_rows_are_counted_without_buckets(self):
        rows = [{"bucket_index": -1, "score_min": None, "score_max": None, "value": 3}]
        [metric] = _format(rows)["metrics"]

        assert metric["series"][0]["data"] == []
        assert metric["unscored_count"] == 3

    def test_scored_and_unscored_rows_add_up_and_keep_exactness_metadata(self):
        exact = {
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
        payload = _format(_rows((-1, 1), (0, 1), (9, 1)), **exact)
        [metric] = payload["metrics"]

        points = metric["series"][0]["data"]
        assert sum(point["value"] for point in points) + metric["unscored_count"] == 3
        assert {key: metric[key] for key in exact} == exact
        assert exact_payload_is_complete({**payload, **exact})


class TestDistributionQueryParity:
    def test_distribution_reads_the_same_population_as_the_count_series(self):
        series_sql, series_params = _build()
        distribution_sql, distribution_params = _build("distribution")

        population = series_sql[
            series_sql.index("\nFROM ") : series_sql.rindex("\nGROUP BY ")
        ]
        assert "e.source" in population
        assert "mapContains(attrs_bool" in population
        assert population in distribution_sql
        assert distribution_params == series_params
        assert "count() AS dist_rows" in distribution_sql
        assert "GROUP BY dist_score" in distribution_sql
        # One scan of the eval rows: bounds come from a window, not a re-read.
        assert distribution_sql.count("FROM usage_apicalllog AS usage_main_scan") == 1

    def test_count_series_has_no_distribution_wrapper(self):
        assert "dist_score" not in _build()[0]

    def test_distribution_filtered_by_another_eval_shares_companion_population(
        self, monkeypatch
    ):
        companion_id = str(uuid.uuid4())
        monkeypatch.setattr(
            DashboardQueryBuilderV2,
            "_resolve_eval_template_identity",
            lambda self, metric, fallback: fallback,
        )
        companion_filter = {
            "metric_type": "eval_metric",
            "metric_name": companion_id,
            "operator": "equal_to",
            "value": "Passed",
            "output_type": "PASS_FAIL",
        }
        series_cfg = {**_config(), "filters": [companion_filter]}
        dist_cfg = {**_config("distribution"), "filters": [companion_filter]}

        series_builder = DashboardQueryBuilderV2(series_cfg)
        series_builder._latest_state_spans_required = True
        series_sql, series_params = series_builder.build_metric_query(
            series_builder.metrics[0]
        )

        dist_builder = DashboardQueryBuilderV2(dist_cfg)
        dist_builder._latest_state_spans_required = True
        dist_sql, dist_params = dist_builder.build_metric_query(dist_builder.metrics[0])

        assert dist_sql.startswith("WITH (")
        assert "AS companion_target_rows" in dist_sql
        assert "ev_f0" in dist_sql
        assert dist_params == series_params
        population = series_sql[
            series_sql.index("\nFROM ") : series_sql.rindex("\nGROUP BY ")
        ]
        assert population in dist_sql

    @pytest.mark.parametrize(
        "metric_overrides",
        [
            {"aggregation": "avg"},
            {"output_type": "CHOICE"},
            {"output_type": "PASS_FAIL"},
        ],
    )
    def test_builder_rejects_non_numeric_or_non_count_metrics(self, metric_overrides):
        with pytest.raises(InvalidMetricCombinationError):
            _build("distribution", **metric_overrides)


class TestDistributionValidation:
    _METRIC = {
        "name": _TEMPLATE_ID,
        "type": "eval_metric",
        "output_type": "SCORE",
        "aggregation": "count",
    }
    _QUERY = {
        "query_mode": "distribution",
        "time_range": {"preset": "7D"},
        "metrics": [_METRIC],
    }

    def test_one_counted_numeric_trace_eval_is_accepted(self):
        serializer = DashboardQuerySerializer(data=self._QUERY)

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["query_mode"] == "distribution"

    def test_saved_widgets_and_preview_accept_a_distribution_chart(self):
        widget = {
            "name": "Scores",
            "position": 0,
            "width": 6,
            "height": 4,
            "query_config": self._QUERY,
            "chart_config": {"chart_type": "distribution"},
        }
        saved = DashboardWidgetSerializer(data=widget)
        assert saved.is_valid(), saved.errors
        assert saved.validated_data["query_config"]["query_mode"] == "distribution"
        assert saved.validated_data["chart_config"]["chart_type"] == "distribution"

        time_series = {k: v for k, v in self._QUERY.items() if k != "query_mode"}
        unchanged = DashboardWidgetSerializer(
            data={
                **widget,
                "query_config": time_series,
                "chart_config": {"chart_type": "column"},
            }
        )
        assert unchanged.is_valid(), unchanged.errors

        preview = DashboardPreviewQuerySerializer(data={"query_config": self._QUERY})
        assert preview.is_valid(), preview.errors
        assert preview.validated_data["query_config"]["query_mode"] == "distribution"

    def test_saved_widgets_still_validate_the_distribution_query(self):
        averaged = {**self._METRIC, "aggregation": "avg"}
        widget = {
            "name": "Scores",
            "position": 0,
            "width": 6,
            "height": 4,
            "query_config": {**self._QUERY, "metrics": [averaged]},
            "chart_config": {"chart_type": "distribution"},
        }
        refused = DashboardWidgetSerializer(data=widget)

        assert not refused.is_valid()
        assert "query_mode" in str(refused.errors["query_config"])

    def test_a_distribution_chart_needs_a_distribution_query(self):
        time_series = {k: v for k, v in self._QUERY.items() if k != "query_mode"}
        refused = DashboardWidgetSerializer(
            data={
                "name": "Scores",
                "position": 0,
                "width": 6,
                "height": 4,
                "query_config": time_series,
                "chart_config": {"chart_type": "distribution"},
            }
        )

        assert not refused.is_valid()
        assert refused.errors["chart_config"] == [DISTRIBUTION_CHART_NEEDS_QUERY]

    def test_a_partial_update_is_checked_against_the_stored_widget(self):
        time_series = {k: v for k, v in self._QUERY.items() if k != "query_mode"}
        stored = DashboardWidget(
            name="Scores",
            query_config=time_series,
            chart_config={"chart_type": "column"},
        )
        distribution_chart = {"chart_config": {"chart_type": "distribution"}}

        refused = DashboardWidgetSerializer(
            stored, data=distribution_chart, partial=True
        )
        assert not refused.is_valid()
        assert refused.errors["chart_config"] == [DISTRIBUTION_CHART_NEEDS_QUERY]

        stored.query_config = self._QUERY
        accepted = DashboardWidgetSerializer(
            stored, data=distribution_chart, partial=True
        )
        assert accepted.is_valid(), accepted.errors

    def test_omitted_mode_adds_no_key_to_the_validated_config(self):
        data = dict(self._QUERY)
        del data["query_mode"]
        serializer = DashboardQuerySerializer(data=data)

        assert serializer.is_valid(), serializer.errors
        assert "query_mode" not in serializer.validated_data

    @pytest.mark.parametrize(
        "change",
        [
            {"metrics": [_METRIC, {**_METRIC, "name": str(uuid.uuid4())}]},
            {"metrics": [{**_METRIC, "aggregation": "avg"}]},
            {"metrics": [{**_METRIC, "output_type": "CHOICE"}]},
            {"metrics": [{**_METRIC, "source": "datasets"}]},
            {"metrics": [{"name": "latency", "type": "system_metric"}]},
            {"breakdowns": [{"name": "model", "type": "system_metric"}]},
        ],
    )
    def test_other_shapes_are_rejected(self, change):
        serializer = DashboardQuerySerializer(data={**self._QUERY, **change})

        assert not serializer.is_valid()
        assert "query_mode" in serializer.errors


class TestDistributionScopeOnRealClickHouse:
    @pytest.mark.integration
    def test_distribution_counts_only_the_requested_projects_traced_scores(
        self, monkeypatch
    ):
        """Traced eval rows of other projects and organizations never count.

        Project A is requested. The same template also has traced scores in
        project B (same workspace), in a project of another organization, and
        a rerun of one of A's traces whose result is stamped with project B.
        Their values lie outside A's range, so a leaked row moves a bucket
        count, the total, or the reported minimum and maximum.
        """
        # Template metadata lives in PostgreSQL, not in these fixtures.
        monkeypatch.setattr(
            DashboardQueryBuilderV2,
            "_resolve_eval_template_identity",
            lambda self, metric, fallback: fallback,
        )
        org, other_org = str(uuid.uuid4()), str(uuid.uuid4())
        workspace, other_workspace = str(uuid.uuid4()), str(uuid.uuid4())
        project_a, project_b = str(uuid.uuid4()), str(uuid.uuid4())
        foreign_project = str(uuid.uuid4())
        template_id = str(uuid.uuid4())
        at = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)

        # Each spec is (trace id, (organization, workspace, project the trace
        # belongs to, project the result is stamped with, eval output)).
        a_scores = (0.0, 0.0, 0.5, 1.0, 1.0, 1.0)
        a_trace_ids = [str(uuid.uuid4()) for _ in range(len(a_scores) + 1)]
        seeded = [
            (org, workspace, project_a, project_a, {"output": score})
            for score in a_scores
        ]
        # One of A's traces has a result that carries no number.
        seeded.append((org, workspace, project_a, project_a, {}))
        specs = list(zip(a_trace_ids, seeded, strict=True))
        # Project B in the same workspace, outside A's range.
        for score in (0.5, 5.0, 5.0):
            specs.append(
                (
                    str(uuid.uuid4()),
                    (org, workspace, project_b, project_b, {"output": score}),
                )
            )
        # A project of another organization and workspace.
        for score in (-3.0, 0.25):
            specs.append(
                (
                    str(uuid.uuid4()),
                    (
                        other_org,
                        other_workspace,
                        foreign_project,
                        foreign_project,
                        {"output": score},
                    ),
                )
            )
        row_count = len(specs)

        with (
            _ch_test_owned_database("test_dashboard_distribution_scope_") as db,
            _ch_test_native_client(database=db) as client,
        ):
            client.execute(
                f"CREATE TABLE spans ({_SPANS_DDL}) ENGINE=ReplacingMergeTree"
                "(_version, is_deleted) ORDER BY (project_id, observation_type, "
                "service_name, toStartOfHour(start_time), trace_id, id)"
            )
            client.execute(_TRACES_DDL)
            client.execute(_to_single_node_engine(CDC_USAGE_APICALLLOG))

            insert = (
                "INSERT INTO usage_apicalllog (id, source_id, organization_id, "
                "workspace_id, status, created_at, config, _peerdb_version) VALUES"
            )
            for row_id, (trace_id, row) in enumerate(specs, start=1):
                row_org, row_workspace, trace_project, recorded, output = row
                client.execute(
                    "INSERT INTO traces (id, project_id, _version) VALUES",
                    [(trace_id, trace_project, 1)],
                )
                payload = {
                    "trace_id": trace_id,
                    "project_id": recorded,
                    "output": output,
                }
                client.execute(
                    insert,
                    [
                        (
                            row_id,
                            template_id,
                            row_org,
                            row_workspace,
                            "success",
                            at,
                            json.dumps(json.dumps(payload)),
                            1,
                        )
                    ],
                )
            # A rerun of one of A's traces, recorded against project B and
            # newer than A's own result for that trace.
            rerun_row_id = row_count + 1
            rerun_payload = {
                "trace_id": a_trace_ids[0],
                "project_id": project_b,
                "output": {"output": 7.0},
            }
            client.execute(
                insert,
                [
                    (
                        rerun_row_id,
                        template_id,
                        org,
                        workspace,
                        "success",
                        at + timedelta(minutes=10),
                        json.dumps(json.dumps(rerun_payload)),
                        1,
                    )
                ],
            )
            stored = client.execute("SELECT count() FROM usage_apicalllog")
            assert stored == [(rerun_row_id,)]

            config = _normalize_dashboard_query_filters(
                {
                    "project_ids": [project_a],
                    "organization_id": org,
                    "workspace_id": workspace,
                    "granularity": "day",
                    "query_mode": "distribution",
                    "time_range": {
                        "custom_start": (at - timedelta(hours=1)).isoformat(),
                        "custom_end": (at + timedelta(hours=1)).isoformat(),
                    },
                    "metrics": [
                        {
                            "id": "quality",
                            "name": "quality",
                            "type": "eval_metric",
                            "config_id": template_id,
                            "output_type": "SCORE",
                            "aggregation": "count",
                        }
                    ],
                    "filters": [],
                }
            )
            builder = DashboardQueryBuilderV2(config)
            sql, params = builder._build_metric_query_for_snapshot_mode(
                builder.metrics[0], latest_state=True
            )
            rows = client.execute(sql, params)

        # Bucket -1 holds A's one trace without a number; scores 0.0, 0.5 and
        # 1.0 sit in the first, the sixth and the closed last bucket.
        by_bucket = {bucket: value for bucket, _low, _high, value in rows}
        assert by_bucket == {-1: 1, 0: 2, 5: 1, 9: 3}
        assert sum(by_bucket.values()) == len(a_scores) + 1
        assert {(low, high) for _bucket, low, high, _value in rows} == {(0.0, 1.0)}

    @pytest.mark.integration
    def test_distribution_filtered_by_another_eval_on_real_clickhouse(
        self, monkeypatch
    ):
        """A score distribution filtered by another eval keeps only matching traces.

        Runs the full ``WITH (...) AS companion_target_rows`` + cross-eval join
        distribution query against real ClickHouse. Excluded traces (failing
        companion eval, missing companion eval, stale-version companion eval,
        and another project in the same workspace) carry out-of-range scores so
        any leaked row moves the bucket counts, total, or reported min/max.
        """
        monkeypatch.setattr(
            DashboardQueryBuilderV2,
            "_resolve_eval_template_identity",
            lambda self, metric, fallback: fallback,
        )
        org = str(uuid.uuid4())
        workspace = str(uuid.uuid4())
        project_a, project_b = str(uuid.uuid4()), str(uuid.uuid4())
        primary_template = str(uuid.uuid4())
        companion_template = str(uuid.uuid4())
        at = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)

        # (trace_id, project_id, primary_output, companion_versions)
        # where companion_versions is a list of (version, output_value).
        trace_specs = [
            # Three scored traces + one unscored trace in project A whose
            # companion eval passed: these 4 form the expected distribution.
            (str(uuid.uuid4()), project_a, {"output": 0.0}, [(1, "Passed")]),
            (str(uuid.uuid4()), project_a, {"output": 0.5}, [(1, "Passed")]),
            (str(uuid.uuid4()), project_a, {"output": 1.0}, [(1, "Passed")]),
            (str(uuid.uuid4()), project_a, {}, [(1, "Passed")]),
            # Companion eval failed: out-of-range score 5.0 must be excluded.
            (str(uuid.uuid4()), project_a, {"output": 5.0}, [(1, "Failed")]),
            # No companion eval row: out-of-range score -4.0 must be excluded.
            (str(uuid.uuid4()), project_a, {"output": -4.0}, []),
            # Companion eval updated from Passed (v1) to Failed (v2): latest
            # version must win and exclude out-of-range score 8.0.
            (
                str(uuid.uuid4()),
                project_a,
                {"output": 8.0},
                [(1, "Passed"), (2, "Failed")],
            ),
            # Other project in the same workspace with a passing companion:
            # out-of-range score 9.0 must be excluded by project scope.
            (str(uuid.uuid4()), project_b, {"output": 9.0}, [(1, "Passed")]),
        ]

        with (
            _ch_test_owned_database("test_dashboard_dist_eval_filter_") as db,
            _ch_test_native_client(database=db) as client,
        ):
            client.execute(
                f"CREATE TABLE spans ({_SPANS_DDL}) ENGINE=ReplacingMergeTree"
                "(_version, is_deleted) ORDER BY (project_id, observation_type, "
                "service_name, toStartOfHour(start_time), trace_id, id)"
            )
            client.execute(_TRACES_DDL)
            client.execute(_to_single_node_engine(CDC_USAGE_APICALLLOG))

            insert = (
                "INSERT INTO usage_apicalllog (id, source_id, organization_id, "
                "workspace_id, status, created_at, config, _peerdb_version) VALUES"
            )
            next_row_id = 1
            for trace_id, project_id, primary_output, companion_versions in trace_specs:
                client.execute(
                    "INSERT INTO traces (id, project_id, _version) VALUES",
                    [(trace_id, project_id, 1)],
                )
                primary_payload = {
                    "trace_id": trace_id,
                    "project_id": project_id,
                    "output": primary_output,
                }
                client.execute(
                    insert,
                    [
                        (
                            next_row_id,
                            primary_template,
                            org,
                            workspace,
                            "success",
                            at,
                            json.dumps(json.dumps(primary_payload)),
                            1,
                        )
                    ],
                )
                next_row_id += 1

                if companion_versions:
                    comp_row_id = next_row_id
                    next_row_id += 1
                    for version, comp_value in companion_versions:
                        comp_payload = {
                            "trace_id": trace_id,
                            "project_id": project_id,
                            "output": {"output": comp_value},
                        }
                        client.execute(
                            insert,
                            [
                                (
                                    comp_row_id,
                                    companion_template,
                                    org,
                                    workspace,
                                    "success",
                                    at + timedelta(seconds=30),
                                    json.dumps(json.dumps(comp_payload)),
                                    version,
                                )
                            ],
                        )

            base_config = {
                "project_ids": [project_a],
                "organization_id": org,
                "workspace_id": workspace,
                "granularity": "day",
                "time_range": {
                    "custom_start": (at - timedelta(hours=1)).isoformat(),
                    "custom_end": (at + timedelta(hours=1)).isoformat(),
                },
                "metrics": [
                    {
                        "id": "quality",
                        "name": "quality",
                        "type": "eval_metric",
                        "config_id": primary_template,
                        "output_type": "SCORE",
                        "aggregation": "count",
                    }
                ],
                "filters": [
                    {
                        "metric_type": "eval_metric",
                        "metric_name": companion_template,
                        "operator": "equal_to",
                        "value": "Passed",
                        "output_type": "PASS_FAIL",
                    }
                ],
            }

            dist_builder = DashboardQueryBuilderV2(
                _normalize_dashboard_query_filters(
                    {**base_config, "query_mode": "distribution"}
                )
            )
            dist_sql, dist_params = dist_builder._build_metric_query_for_snapshot_mode(
                dist_builder.metrics[0], latest_state=True
            )
            dist_rows = client.execute(dist_sql, dist_params)

            series_builder = DashboardQueryBuilderV2(
                _normalize_dashboard_query_filters(base_config)
            )
            series_sql, series_params = (
                series_builder._build_metric_query_for_snapshot_mode(
                    series_builder.metrics[0], latest_state=True
                )
            )
            series_rows = client.execute(series_sql, series_params)

        by_bucket = {bucket: value for bucket, _low, _high, value in dist_rows}
        series_total = sum(value for _bucket, value in series_rows)

        assert by_bucket == {-1: 1, 0: 1, 5: 1, 9: 1}
        assert {(low, high) for _b, low, high, _v in dist_rows} == {(0.0, 1.0)}
        assert sum(by_bucket.values()) == series_total == 4
