"""
Tests for Dataset Analytics Dashboard feature.

Covers:
- DatasetQueryBuilder (all metric types, time ranges, filters, breakdowns)
- System metrics (row_count, tokens, response_time, cell_error_rate)
- Eval metrics (SCORE, PASS_FAIL, CHOICE)
- Annotation metrics (numeric, thumbs_up_down, categorical)
- Custom column metrics (float, boolean)
- Breakdowns (dataset, eval_template, column_name, cell_status)
- Filters (dataset name, column_source, cell_status)
- Result formatting
- Dataset-specific aggregations (pass_rate, fail_rate, true_rate)
"""

import uuid
from datetime import datetime
from unittest.mock import patch

import pytest

from model_hub.models.develop_dataset import Dataset
from tracer.serializers.dashboard import DashboardQuerySerializer
from tracer.services.clickhouse.query_builders.dashboard import (
    InvalidMetricCombinationError,
)
from tracer.services.clickhouse.query_builders.dataset_dashboard import (
    DATASET_AGGREGATIONS,
    DATASET_BREAKDOWN_COLUMNS,
    DATASET_FILTER_COLUMNS,
    DATASET_METRIC_UNITS,
    DATASET_SYSTEM_METRICS,
    DatasetQueryBuilder,
)
from tracer.services.exact_aggregation_cache import snapshot_cache_key
from tracer.views.dashboard import (
    DashboardWidgetViewSet,
    _normalize_dashboard_query_filters,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def base_query_config():
    return {
        "workflow": "dataset",
        "workspace_id": str(uuid.uuid4()),
        "granularity": "day",
        "time_range": {"preset": "7D"},
        "metrics": [],
        "filters": [],
        "breakdowns": [],
    }


@pytest.fixture
def system_metric_config(base_query_config):
    base_query_config["metrics"] = [
        {
            "id": "row_count",
            "name": "row_count",
            "type": "system_metric",
            "aggregation": "count",
        }
    ]
    return base_query_config


@pytest.fixture
def eval_score_config(base_query_config):
    eval_id = str(uuid.uuid4())
    base_query_config["metrics"] = [
        {
            "id": "faithfulness_avg",
            "name": "faithfulness",
            "type": "eval_metric",
            "aggregation": "avg",
            "config_id": eval_id,
            "output_type": "SCORE",
        }
    ]
    return base_query_config


@pytest.fixture
def eval_passfail_config(base_query_config):
    eval_id = str(uuid.uuid4())
    base_query_config["metrics"] = [
        {
            "id": "toxicity_pass_rate",
            "name": "toxicity",
            "type": "eval_metric",
            "aggregation": "pass_rate",
            "config_id": eval_id,
            "output_type": "PASS_FAIL",
        }
    ]
    return base_query_config


@pytest.fixture
def annotation_numeric_config(base_query_config):
    label_id = str(uuid.uuid4())
    base_query_config["metrics"] = [
        {
            "id": "quality_avg",
            "name": "quality",
            "type": "annotation_metric",
            "aggregation": "avg",
            "label_id": label_id,
            "output_type": "numeric",
        }
    ]
    return base_query_config


@pytest.fixture
def custom_column_config(base_query_config):
    col_id = str(uuid.uuid4())
    base_query_config["metrics"] = [
        {
            "id": "confidence_avg",
            "name": "confidence",
            "type": "custom_column",
            "aggregation": "avg",
            "column_id": col_id,
            "data_type": "float",
        }
    ]
    return base_query_config


# ============================================================================
# 1. System Metrics Constants
# ============================================================================


@pytest.mark.unit
class TestDatasetSystemMetricsConstants:
    """Test DATASET_SYSTEM_METRICS map."""

    def test_all_system_metrics_defined(self):
        expected = {
            "row_count",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "response_time",
            "cell_error_rate",
            "dataset",
            "eval_template",
            "column_name",
            "column_source",
            "cell_status",
        }
        assert set(DATASET_SYSTEM_METRICS.keys()) == expected

    def test_all_metrics_have_table_and_column(self):
        for name, (table, col_expr) in DATASET_SYSTEM_METRICS.items():
            assert table == "model_hub_cell"
            assert col_expr, f"{name} has empty column expression"

    def test_metric_units_defined_for_all(self):
        for name in DATASET_SYSTEM_METRICS:
            assert name in DATASET_METRIC_UNITS


# ============================================================================
# 2. Aggregation Constants
# ============================================================================


@pytest.mark.unit
class TestDatasetAggregations:
    """Test DATASET_AGGREGATIONS map."""

    def test_base_aggregations_exist(self):
        base = ["avg", "median", "max", "min", "count", "count_distinct", "sum"]
        for agg in base:
            assert agg in DATASET_AGGREGATIONS

    def test_percentiles_exist(self):
        percentiles = ["p25", "p50", "p75", "p90", "p95", "p99"]
        for p in percentiles:
            assert p in DATASET_AGGREGATIONS

    def test_dataset_specific_aggregations(self):
        dataset_aggs = [
            "pass_rate",
            "fail_rate",
            "pass_count",
            "fail_count",
            "true_rate",
        ]
        for agg in dataset_aggs:
            assert agg in DATASET_AGGREGATIONS

    def test_aggregation_templates_have_placeholder(self):
        for name, template in DATASET_AGGREGATIONS.items():
            if name != "count":
                assert "{col}" in template, f"{name} template missing {{col}}"


# ============================================================================
# 3. Breakdown / Filter Dimensions
# ============================================================================


@pytest.mark.unit
class TestDatasetDimensions:
    """Test breakdown and filter dimension maps."""

    def test_breakdown_dimensions(self):
        expected = {
            "dataset",
            "eval_template",
            "column_name",
            "column_source",
            "cell_status",
        }
        assert set(DATASET_BREAKDOWN_COLUMNS.keys()) == expected

    def test_filter_dimensions(self):
        expected = {
            "dataset",
            "eval_template",
            "column_name",
            "column_source",
            "cell_status",
        }
        assert set(DATASET_FILTER_COLUMNS.keys()) == expected

    def test_breakdown_columns_use_supported_expressions(self):
        for _name, expr in DATASET_BREAKDOWN_COLUMNS.items():
            assert "c." in expr or "dictGet" in expr or "toString" in expr


# ============================================================================
# 4. System Metric Queries
# ============================================================================


@pytest.mark.unit
class TestDatasetSystemMetricQueries:
    """Test DatasetQueryBuilder._build_system_metric_query."""

    def test_row_count_defaults_to_count_aggregation(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        sql, params = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "count()" in sql
        assert "model_hub_cell" in sql
        assert "time_bucket" in sql

    def test_row_count_forced_to_count_for_non_count_agg(self, base_query_config):
        base_query_config["metrics"] = [
            {"name": "row_count", "type": "system_metric", "aggregation": "avg"}
        ]
        builder = DatasetQueryBuilder(base_query_config)
        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])
        assert "count()" in sql

    def test_prompt_tokens_avg(self, base_query_config):
        base_query_config["metrics"] = [
            {"name": "prompt_tokens", "type": "system_metric", "aggregation": "avg"}
        ]
        builder = DatasetQueryBuilder(base_query_config)
        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])
        assert "avg(prompt_tokens)" in sql

    def test_response_time_p90(self, base_query_config):
        base_query_config["metrics"] = [
            {"name": "response_time", "type": "system_metric", "aggregation": "p90"}
        ]
        builder = DatasetQueryBuilder(base_query_config)
        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])
        assert "quantileExact(0.9)(response_time)" in sql

    def test_cell_error_rate_avg(self, base_query_config):
        base_query_config["metrics"] = [
            {"name": "cell_error_rate", "type": "system_metric", "aggregation": "avg"}
        ]
        builder = DatasetQueryBuilder(base_query_config)
        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])
        assert "CASE WHEN status = 'error'" in sql

    def test_dataset_string_metric_defaults_to_count_distinct(self, base_query_config):
        base_query_config["metrics"] = [
            {
                "id": "dataset",
                "name": "dataset",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ]
        builder = DatasetQueryBuilder(base_query_config)

        queries = builder.build_all_queries()
        sql, _, metric_info = queries[0]

        assert "uniqExactIf(" in sql
        assert "dataset_dict" in sql
        assert metric_info["aggregation"] == "count_distinct"

    def test_dataset_string_metric_count_counts_present_values(self, base_query_config):
        base_query_config["metrics"] = [
            {
                "id": "dataset",
                "name": "dataset",
                "type": "system_metric",
                "aggregation": "count",
            }
        ]
        builder = DatasetQueryBuilder(base_query_config)

        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])

        assert "countIf(" in sql
        assert "dataset_dict" in sql

    def test_column_source_string_metric_is_queryable(self, base_query_config):
        base_query_config["metrics"] = [
            {
                "id": "column_source",
                "name": "column_source",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        ]
        builder = DatasetQueryBuilder(base_query_config)

        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])

        assert "uniqExactIf(" in sql
        assert "column_dict" in sql
        assert "source" in sql

    def test_total_tokens_sum(self, base_query_config):
        base_query_config["metrics"] = [
            {"name": "total_tokens", "type": "system_metric", "aggregation": "sum"}
        ]
        builder = DatasetQueryBuilder(base_query_config)
        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])
        assert "COALESCE(prompt_tokens, 0) + COALESCE(completion_tokens, 0)" in sql

    def test_workspace_scoping(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        sql, params = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "workspace_id" in sql
        assert "workspace_id" in params

    def test_dataset_id_scoping(self, system_metric_config):
        ds_id = str(uuid.uuid4())
        system_metric_config["dataset_ids"] = [ds_id]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, params = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "dataset_id IN" in sql or "dataset_ids" in sql
        assert params["dataset_ids"] == [ds_id]

    def test_peerdb_deleted_filter(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "_peerdb_is_deleted = 0" in sql

    def test_time_range_filter(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        sql, params = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "start_date" in params
        assert "end_date" in params
        assert "created_at >= %(start_date)s" in sql
        assert "created_at < %(end_date)s" in sql

    def test_granularity_day(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "toStartOfDay" in sql

    def test_granularity_hour(self, system_metric_config):
        system_metric_config["granularity"] = "hour"
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "toStartOfHour" in sql

    def test_granularity_month(self, system_metric_config):
        system_metric_config["granularity"] = "month"
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "toStartOfMonth" in sql


# ============================================================================
# 5. Eval Metric Queries
# ============================================================================


@pytest.mark.unit
class TestDatasetEvalMetricQueries:
    """Test DatasetQueryBuilder._build_eval_metric_query."""

    def test_score_avg(self, eval_score_config):
        builder = DatasetQueryBuilder(eval_score_config)
        sql, params = builder.build_metric_query(eval_score_config["metrics"][0])
        assert "toFloat64OrNull(c.value)" in sql
        assert "avg(" in sql
        assert "column_dict" in sql
        assert "source" in sql
        assert "eval_config_id" in params

    def test_score_p90(self, eval_score_config):
        eval_score_config["metrics"][0]["aggregation"] = "p90"
        builder = DatasetQueryBuilder(eval_score_config)
        sql, _ = builder.build_metric_query(eval_score_config["metrics"][0])
        assert "quantileExact(0.9)" in sql

    def test_passfail_defaults_to_pass_rate(self, eval_passfail_config):
        builder = DatasetQueryBuilder(eval_passfail_config)
        sql, _ = builder.build_metric_query(eval_passfail_config["metrics"][0])
        assert "countIf(lower" in sql
        assert "'true', 'pass', 'passed', '1'" in sql

    def test_passfail_with_fail_rate(self, eval_passfail_config):
        eval_passfail_config["metrics"][0]["aggregation"] = "fail_rate"
        builder = DatasetQueryBuilder(eval_passfail_config)
        sql, _ = builder.build_metric_query(eval_passfail_config["metrics"][0])
        assert "'false', 'fail', 'failed', '0'" in sql

    def test_passfail_with_count(self, eval_passfail_config):
        eval_passfail_config["metrics"][0]["aggregation"] = "count"
        builder = DatasetQueryBuilder(eval_passfail_config)
        sql, _ = builder.build_metric_query(eval_passfail_config["metrics"][0])
        assert "count()" in sql

    def test_passfail_invalid_agg_falls_back_to_pass_rate(self, eval_passfail_config):
        eval_passfail_config["metrics"][0]["aggregation"] = "avg"
        builder = DatasetQueryBuilder(eval_passfail_config)
        sql, _ = builder.build_metric_query(eval_passfail_config["metrics"][0])
        # avg is invalid for pass/fail, should fall back to pass_rate
        assert "countIf" in sql

    def test_choice_defaults_to_count(self, base_query_config):
        eval_id = str(uuid.uuid4())
        base_query_config["metrics"] = [
            {
                "name": "sentiment",
                "type": "eval_metric",
                "aggregation": "avg",
                "config_id": eval_id,
                "output_type": "CHOICE",
            }
        ]
        builder = DatasetQueryBuilder(base_query_config)
        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])
        assert "count()" in sql

    def test_eval_filters_by_source_and_source_id(self, eval_score_config):
        builder = DatasetQueryBuilder(eval_score_config)
        sql, params = builder.build_metric_query(eval_score_config["metrics"][0])
        assert "source" in sql
        assert "'evaluation'" in sql
        assert "source_id" in sql
        assert "eval_config_id" in params


# ============================================================================
# 6. Annotation Metric Queries
# ============================================================================


@pytest.mark.unit
class TestDatasetAnnotationMetricQueries:
    """Test DatasetQueryBuilder._build_annotation_metric_query."""

    def test_numeric_avg(self, annotation_numeric_config):
        builder = DatasetQueryBuilder(annotation_numeric_config)
        sql, params = builder.build_metric_query(
            annotation_numeric_config["metrics"][0]
        )
        assert "toFloat64OrNull(c.value)" in sql
        assert "avg(" in sql
        assert "'annotation_label'" in sql
        assert "annotation_label_id" in params

    def test_thumbs_defaults_to_true_rate(self, base_query_config):
        label_id = str(uuid.uuid4())
        base_query_config["metrics"] = [
            {
                "name": "correctness",
                "type": "annotation_metric",
                "aggregation": "avg",
                "label_id": label_id,
                "output_type": "thumbs_up_down",
            }
        ]
        builder = DatasetQueryBuilder(base_query_config)
        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])
        assert "countIf" in sql
        assert "'true', '1'" in sql

    def test_categorical_defaults_to_count(self, base_query_config):
        label_id = str(uuid.uuid4())
        base_query_config["metrics"] = [
            {
                "name": "category",
                "type": "annotation_metric",
                "aggregation": "avg",
                "label_id": label_id,
                "output_type": "categorical",
            }
        ]
        builder = DatasetQueryBuilder(base_query_config)
        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])
        assert "count()" in sql


# ============================================================================
# 7. Custom Column Metric Queries
# ============================================================================


@pytest.mark.unit
class TestDatasetCustomColumnQueries:
    """Test DatasetQueryBuilder._build_custom_column_query."""

    def test_float_column_avg(self, custom_column_config):
        builder = DatasetQueryBuilder(custom_column_config)
        sql, params = builder.build_metric_query(custom_column_config["metrics"][0])
        assert "toFloat64OrNull(c.value)" in sql
        assert "avg(" in sql
        assert "custom_column_id" in params

    def test_boolean_column_defaults_to_true_rate(self, base_query_config):
        col_id = str(uuid.uuid4())
        base_query_config["metrics"] = [
            {
                "name": "is_correct",
                "type": "custom_column",
                "aggregation": "avg",
                "column_id": col_id,
                "data_type": "boolean",
            }
        ]
        builder = DatasetQueryBuilder(base_query_config)
        sql, _ = builder.build_metric_query(base_query_config["metrics"][0])
        assert "countIf" in sql

    def test_column_id_filter(self, custom_column_config):
        builder = DatasetQueryBuilder(custom_column_config)
        sql, params = builder.build_metric_query(custom_column_config["metrics"][0])
        assert "column_id = toUUID" in sql
        assert "custom_column_id" in params


# ============================================================================
# 8. Breakdowns
# ============================================================================


@pytest.mark.unit
class TestDatasetBreakdowns:
    """Test breakdown handling in DatasetQueryBuilder."""

    def test_dataset_breakdown(self, system_metric_config):
        system_metric_config["breakdowns"] = [
            {"name": "dataset", "type": "system_metric"}
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "breakdown_value" in sql
        assert "dataset_dict" in sql
        assert "name" in sql
        assert "GROUP BY" in sql

    def test_eval_template_breakdown(self, system_metric_config):
        system_metric_config["breakdowns"] = [
            {"name": "eval_template", "type": "system_metric"}
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "breakdown_value" in sql
        assert "column_dict" in sql

    def test_cell_status_breakdown(self, system_metric_config):
        system_metric_config["breakdowns"] = [
            {"name": "cell_status", "type": "system_metric"}
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "breakdown_value" in sql
        assert "c.status" in sql

    def test_no_breakdown(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "breakdown_value" not in sql

    def test_unknown_dataset_breakdown_fails_closed(self, system_metric_config):
        system_metric_config["breakdowns"] = [
            {"name": "nonexistent", "type": "system_metric"}
        ]
        builder = DatasetQueryBuilder(system_metric_config)

        with pytest.raises(
            InvalidMetricCombinationError,
            match="Unsupported dataset breakdown dimension",
        ):
            builder.build_metric_query(system_metric_config["metrics"][0])

    def test_non_system_dataset_breakdown_fails_closed(self, system_metric_config):
        system_metric_config["breakdowns"] = [
            {
                "name": "quality",
                "type": "annotation_metric",
                "source": "datasets",
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)

        with pytest.raises(
            InvalidMetricCombinationError,
            match="Dataset breakdowns do not support this property type",
        ):
            builder.build_metric_query(system_metric_config["metrics"][0])


# ============================================================================
# 9. Filters
# ============================================================================


@pytest.mark.unit
class TestDatasetFilters:
    """Test filter handling in DatasetQueryBuilder."""

    def test_dataset_name_filter_contains(self, system_metric_config):
        system_metric_config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "dataset",
                "operator": "contains",
                "value": ["my-dataset"],
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, params = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "FROM model_hub_dataset FINAL" in sql
        assert "WHERE _peerdb_is_deleted = 0" in sql
        assert "AND deleted = 0" in sql
        assert "AND name IN %(df_0_val)s" in sql
        assert "IN" in sql
        assert "df_0_val" in params

    def test_workspace_filter_uses_dataset_table(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        sql, params = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "SELECT id FROM model_hub_dataset FINAL" in sql
        assert "WHERE _peerdb_is_deleted = 0" in sql
        assert "AND deleted = 0" in sql
        assert "workspace_id = toUUID(%(workspace_id)s)" in sql
        assert "workspace_id" in params

    def test_cell_status_filter(self, system_metric_config):
        system_metric_config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "cell_status",
                "operator": "contains",
                "value": ["error"],
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, params = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "c.status" in sql
        assert "df_0_val" in params

    def test_is_set_filter(self, system_metric_config):
        system_metric_config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "column_name",
                "operator": "is_set",
                "value": None,
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "!= ''" in sql

    def test_between_filter(self, system_metric_config):
        system_metric_config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "column_name",
                "operator": "between",
                "value": ["a", "z"],
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, params = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "BETWEEN" in sql
        assert "df_0_lo" in params
        assert "df_0_hi" in params

    def test_empty_value_filter_skipped(self, system_metric_config):
        system_metric_config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "dataset",
                "operator": "contains",
                "value": [],
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "df_0_val" not in sql

    def test_non_system_dataset_filter_fails_closed(self, system_metric_config):
        system_metric_config["filters"] = [
            {
                "metric_type": "custom_attribute",
                "metric_name": "some_attr",
                "operator": "contains",
                "value": ["val"],
                "source": "datasets",
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)

        with pytest.raises(
            InvalidMetricCombinationError,
            match="Dataset filters do not support this property type",
        ):
            builder.build_metric_query(system_metric_config["metrics"][0])

    def test_unknown_dataset_filter_fails_closed(self, system_metric_config):
        system_metric_config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "nonexistent_filter",
                "operator": "contains",
                "value": ["val"],
                "source": "datasets",
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)

        with pytest.raises(
            InvalidMetricCombinationError,
            match="Unsupported dataset filter dimension",
        ):
            builder.build_metric_query(system_metric_config["metrics"][0])

    def test_unified_dashboard_skips_trace_filter_for_dataset_metric(
        self, system_metric_config
    ):
        system_metric_config["workflow"] = "observability"
        system_metric_config["filters"] = [
            {
                "metric_type": "custom_attribute",
                "metric_name": "trace_attr",
                "operator": "contains",
                "value": ["val"],
                "source": "traces",
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)

        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])

        assert "trace_attr" not in sql


@pytest.mark.unit
class TestDatasetQueryValidation:
    @staticmethod
    def _query_config(**overrides):
        data = {
            "workflow": "dataset",
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {
                    "name": "row_count",
                    "type": "system_metric",
                    "aggregation": "count",
                    "source": "datasets",
                }
            ],
        }
        data.update(overrides)
        return data

    @staticmethod
    def _filter(*, column_id, col_type, property_id=None):
        item = {
            "column_id": column_id,
            "source": "datasets",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["value"],
                "col_type": col_type,
            },
        }
        if property_id is not None:
            item["property_id"] = property_id
        return item

    @pytest.mark.parametrize(
        "source", ["simulation", "traces", "dataset", "datasets", "all", "both", None]
    )
    def test_dataset_workflow_respects_per_metric_filter_source(self, source):
        data = self._query_config()
        item = self._filter(column_id="cell_status", col_type="SYSTEM_METRIC")
        if source is None:
            del item["source"]
        else:
            item["source"] = source
        data["metrics"][0]["filters"] = [item]
        serializer = DashboardQuerySerializer(data=data)
        assert serializer.is_valid(), serializer.errors

        builder = DatasetQueryBuilder(
            _normalize_dashboard_query_filters(serializer.validated_data)
        )
        sql, params = builder.build_metric_query(builder.metrics[0])
        predicate = "c.status IN %(df_0_val)s"
        if source in ("simulation", "traces"):
            assert predicate not in sql
            assert "df_0_val" not in params
        else:
            assert predicate in sql
            assert params["df_0_val"] == ["value"]

    @pytest.mark.parametrize("default_workflow", [False, True])
    @pytest.mark.parametrize("source", [None, "simulation", "dataset", "datasets"])
    def test_dataset_metric_validates_scenario_by_source(
        self, source, default_workflow
    ):
        data = self._query_config()
        if default_workflow:
            del data["workflow"]
        item = self._filter(column_id="scenario", col_type="SYSTEM_METRIC")
        if source is None:
            del item["source"]
        else:
            item["source"] = source
        data["metrics"][0]["filters"] = [item]
        serializer = DashboardQuerySerializer(data=data)
        if source != "simulation":
            assert not serializer.is_valid()
            assert "Dataset filters currently support only" in str(serializer.errors)
            return

        assert serializer.is_valid(), serializer.errors
        builder = DatasetQueryBuilder(
            _normalize_dashboard_query_filters(serializer.validated_data)
        )
        sql, params = builder.build_metric_query(builder.metrics[0])
        assert "scenario" not in sql
        assert "df_" not in sql
        assert not any(key.startswith("df_") for key in params)

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "source, flattened", [(False, False), (None, False), (None, True)]
    )
    def test_non_string_metric_filter_source_is_rejected_before_execution(
        self, auth_client, source, flattened
    ):
        data = self._query_config()
        if flattened:
            item = {
                "metric_name": "cell_status",
                "metric_type": "system_metric",
                "operator": "equal_to",
                "value": "value",
            }
        else:
            item = self._filter(column_id="cell_status", col_type="SYSTEM_METRIC")
        data["metrics"][0]["filters"] = [{**item, "source": source}]
        with patch.object(
            DashboardWidgetViewSet, "_execute_ch_query_config"
        ) as execute:
            response = auth_client.post("/tracer/dashboard/query/", data, format="json")

        assert response.status_code == 400
        assert response.json()["type"] == "validation_error"
        assert "Filter source must be a string." in str(response.json())
        execute.assert_not_called()

    @pytest.fixture
    def dataset_read(self, workspace, user):
        Dataset.no_workspace_objects.create(
            name="Daily counts",
            organization=workspace.organization,
            workspace=workspace,
            user=user,
        )
        with (
            patch("tracer.views.dashboard.get_clickhouse_client"),
            patch("tracer.views.dashboard.AnalyticsQueryService") as analytics,
        ):
            read = analytics.return_value.execute_ch_query
            read.return_value.data = [
                {"time_bucket": "2025-01-01T00:00:00+00:00", "value": 7}
            ]
            yield read

    @pytest.mark.django_db
    def test_dataset_metric_with_trace_filter_needs_no_annotation_labels(
        self, workspace, observe_project, dataset_read
    ):
        data = self._query_config(
            project_ids=[str(observe_project.id)],
            time_range={
                "custom_start": "2025-01-01T00:00:00Z",
                "custom_end": "2025-01-02T00:00:00Z",
            },
        )
        view = DashboardWidgetViewSet()
        with (
            patch(
                "tracer.views.dashboard.read_or_schedule_exact_snapshot",
                return_value=None,
            ),
            patch("tracer.views.dashboard._run_filter_value_pg_read") as metadata_read,
        ):
            baseline = view._execute_ch_query_config(data, workspace)
            data["metrics"][0]["filters"] = [
                {
                    "column_id": "has_annotation",
                    "source": "traces",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "boolean",
                        "filter_op": "equals",
                        "filter_value": True,
                    },
                }
            ]
            response = view._execute_ch_query_config(data, workspace)

        metadata_read.assert_not_called()
        assert baseline.status_code == response.status_code == 200
        result = response.data["result"]
        assert result == baseline.data["result"]
        assert result["metrics"][0]["series"][0]["data"][0]["value"] == 7
        first, second = dataset_read.call_args_list
        assert first.args == second.args
        assert first.kwargs["params"] == second.kwargs["params"]

    @pytest.mark.django_db
    @pytest.mark.parametrize("source", ["dataset", "datasets"])
    def test_dataset_status_selection_filters_inline_and_on_refresh(
        self, workspace, dataset_read, source
    ):
        from tracer.tasks.exact_aggregation import _load_exact_payload

        data = self._query_config()
        item = self._filter(
            column_id="cell_status",
            col_type="SYSTEM_METRIC",
            property_id="system_attribute:datasets:cell_status",
        )
        data["metrics"][0]["filters"] = [{**item, "source": source}]
        view = DashboardWidgetViewSet()
        with patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            side_effect=[None, None, {"query_refreshing": True}],
        ) as schedule:
            inline = view._execute_ch_query_config(data, workspace)
            refresh = view._execute_ch_query_config(data, workspace, refresh=True)

        assert inline.status_code == refresh.status_code == 200
        inline_probe, refresh_probe, dispatch = schedule.call_args_list
        assert inline_probe.args == refresh_probe.args == dispatch.args
        assert dispatch.kwargs["refresh"] is True
        namespace, identity = dispatch.args
        replay_filter = identity["query_config"]["metrics"][0]["filters"][0]
        assert replay_filter["source"] == replay_filter["canonical_filter"]["source"]
        assert replay_filter["source"] == "datasets"
        assert _load_exact_payload(namespace, identity)["query_complete"] is True

        assert dataset_read.call_count == 2
        for read in dataset_read.call_args_list:
            assert "c.status IN %(df_0_val)s" in read.args[0]
            assert read.kwargs["params"]["df_0_val"] == ["value"]

    @pytest.mark.django_db
    def test_filtered_dataset_snapshot_keys_include_source_semantics(
        self, workspace, dataset_read, settings
    ):
        from tracer.tasks.exact_aggregation import _load_exact_payload

        settings.DASHBOARD_V1_REFRESH_WORKERS_READY = True
        data = self._query_config()
        item = self._filter(column_id="cell_status", col_type="SYSTEM_METRIC")
        data["metrics"][0]["filters"] = [{**item, "source": "simulation"}]
        with patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            side_effect=[None, {"query_refreshing": True}],
        ) as schedule:
            response = DashboardWidgetViewSet()._execute_ch_query_config(
                data, workspace, refresh=True
            )

        assert response.status_code == 200
        probe, dispatch = schedule.call_args_list
        assert probe.kwargs["schedule_on_miss"] is False
        assert dispatch.kwargs["refresh"] is True
        assert probe.args == dispatch.args
        namespace, identity = dispatch.args
        assert namespace == "dashboard-query-source-scoped-v1"
        assert snapshot_cache_key(namespace, identity) != snapshot_cache_key(
            "dashboard-query", identity
        )
        assert _load_exact_payload(namespace, identity)["query_complete"] is True
        dataset_read.assert_called_once()
        assert "c.status" not in dataset_read.call_args.args[0]
        assert "df_0_val" not in dataset_read.call_args.kwargs["params"]

    def test_serializer_rejects_dataset_custom_column_filter(self):
        column_id = str(uuid.uuid4())
        serializer = DashboardQuerySerializer(
            data=self._query_config(
                filters=[
                    self._filter(
                        column_id=column_id,
                        col_type="CUSTOM_COLUMN",
                        property_id=f"dataset_column:{column_id}",
                    )
                ]
            )
        )

        assert not serializer.is_valid()
        assert "Dataset filters currently support only" in str(serializer.errors)

    def test_serializer_rejects_dataset_eval_breakdown(self):
        eval_config_id = str(uuid.uuid4())
        serializer = DashboardQuerySerializer(
            data=self._query_config(
                breakdowns=[
                    {
                        "name": eval_config_id,
                        "property_id": f"eval_config:{eval_config_id}",
                        "type": "eval_metric",
                        "source": "datasets",
                        "config_id": eval_config_id,
                    }
                ]
            )
        )

        assert not serializer.is_valid()
        assert "Dataset breakdowns currently support only" in str(serializer.errors)

    def test_serializer_accepts_dataset_system_breakdown(self):
        serializer = DashboardQuerySerializer(
            data=self._query_config(
                breakdowns=[
                    {
                        "name": "cell_status",
                        "property_id": "system_attribute:datasets:cell_status",
                        "type": "system_metric",
                        "source": "datasets",
                    }
                ]
            )
        )

        assert serializer.is_valid(), serializer.errors


# ============================================================================
# 10. Time Range Parsing
# ============================================================================


@pytest.mark.unit
class TestDatasetTimeRange:
    """Test time range parsing."""

    def test_preset_7d(self, base_query_config):
        base_query_config["time_range"] = {"preset": "7D"}
        builder = DatasetQueryBuilder(base_query_config)
        start, end = builder.parse_time_range()
        assert (end - start).days == 7 or (end - start).days == 6

    def test_preset_30d(self, base_query_config):
        base_query_config["time_range"] = {"preset": "30D"}
        builder = DatasetQueryBuilder(base_query_config)
        start, end = builder.parse_time_range()
        assert (end - start).days >= 29

    def test_preset_today(self, base_query_config):
        base_query_config["time_range"] = {"preset": "today"}
        builder = DatasetQueryBuilder(base_query_config)
        start, end = builder.parse_time_range()
        assert start.hour == 0
        assert start.minute == 0

    def test_custom_range(self, base_query_config):
        base_query_config["time_range"] = {
            "preset": "custom",
            "custom_start": "2024-01-01T00:00:00Z",
            "custom_end": "2024-01-31T23:59:59Z",
        }
        builder = DatasetQueryBuilder(base_query_config)
        start, end = builder.parse_time_range()
        assert start.year == 2024
        assert start.month == 1
        assert end.month == 1
        assert end.day == 31


# ============================================================================
# 11. Build All Queries
# ============================================================================


@pytest.mark.unit
class TestDatasetBuildAllQueries:
    """Test build_all_queries method."""

    def test_single_metric(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        results = builder.build_all_queries()
        assert len(results) == 1
        sql, params, metric_info = results[0]
        assert isinstance(sql, str)
        assert isinstance(params, dict)
        assert metric_info["name"] == "row_count"

    def test_multiple_metrics(self, base_query_config):
        base_query_config["metrics"] = [
            {"name": "row_count", "type": "system_metric", "aggregation": "count"},
            {"name": "prompt_tokens", "type": "system_metric", "aggregation": "sum"},
        ]
        builder = DatasetQueryBuilder(base_query_config)
        results = builder.build_all_queries()
        assert len(results) == 2

    def test_mixed_metric_types(self, base_query_config):
        eval_id = str(uuid.uuid4())
        base_query_config["metrics"] = [
            {"name": "row_count", "type": "system_metric", "aggregation": "count"},
            {
                "name": "faith",
                "type": "eval_metric",
                "aggregation": "avg",
                "config_id": eval_id,
                "output_type": "SCORE",
            },
        ]
        builder = DatasetQueryBuilder(base_query_config)
        results = builder.build_all_queries()
        assert len(results) == 2
        # First should be system metric
        assert "count()" in results[0][0]
        # Second should be eval metric
        assert "toFloat64OrNull" in results[1][0]


# ============================================================================
# 12. Result Formatting
# ============================================================================


@pytest.mark.unit
class TestDatasetResultFormatting:
    """Test format_results method."""

    def test_empty_results(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        metric_info = {"id": "m1", "name": "row_count", "aggregation": "count"}
        result = builder.format_results([(metric_info, [])])
        assert "metrics" in result
        assert "time_range" in result
        assert "granularity" in result
        assert len(result["metrics"]) == 1
        assert result["metrics"][0]["series"][0]["name"] == "total"

    def test_single_series(self, system_metric_config):
        builder = DatasetQueryBuilder(system_metric_config)
        metric_info = {"id": "m1", "name": "row_count", "aggregation": "count"}
        rows = [
            {"time_bucket": datetime(2024, 1, 1), "value": 100},
            {"time_bucket": datetime(2024, 1, 2), "value": 200},
        ]
        result = builder.format_results([(metric_info, rows)])
        assert len(result["metrics"]) == 1
        series = result["metrics"][0]["series"]
        assert len(series) == 1
        assert series[0]["name"] == "total"

    def test_breakdown_series(self, system_metric_config):
        system_metric_config["breakdowns"] = [
            {"name": "dataset", "type": "system_metric"}
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        metric_info = {"id": "m1", "name": "row_count", "aggregation": "count"}
        rows = [
            {
                "time_bucket": datetime(2024, 1, 1),
                "value": 100,
                "breakdown_value": "ds-A",
            },
            {
                "time_bucket": datetime(2024, 1, 1),
                "value": 200,
                "breakdown_value": "ds-B",
            },
        ]
        result = builder.format_results([(metric_info, rows)])
        series = result["metrics"][0]["series"]
        assert len(series) == 2
        names = {s["name"] for s in series}
        assert "ds-A" in names
        assert "ds-B" in names

    def test_series_limit_100(self, system_metric_config):
        system_metric_config["breakdowns"] = [
            {"name": "dataset", "type": "system_metric"}
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        metric_info = {"id": "m1", "name": "row_count", "aggregation": "count"}
        # Create 150 breakdown values
        rows = [
            {
                "time_bucket": datetime(2024, 1, 1),
                "value": i,
                "breakdown_value": f"ds-{i}",
            }
            for i in range(150)
        ]
        result = builder.format_results([(metric_info, rows)])
        series = result["metrics"][0]["series"]
        assert len(series) <= 100

    def test_float_rounding(self, system_metric_config):
        # Use a time range that includes the test timestamp
        system_metric_config["time_range"] = {
            "preset": "custom",
            "custom_start": "2024-01-01T00:00:00Z",
            "custom_end": "2024-01-02T00:00:00Z",
        }
        builder = DatasetQueryBuilder(system_metric_config)
        metric_info = {"id": "m1", "name": "response_time", "aggregation": "avg"}
        rows = [
            {"time_bucket": datetime(2024, 1, 1), "value": 1.23456789012345},
        ]
        result = builder.format_results([(metric_info, rows)])
        series = result["metrics"][0]["series"]
        # Find the data point with the matching timestamp
        found = [d for d in series[0]["data"] if d["value"] is not None]
        assert len(found) == 1
        assert found[0]["value"] == round(1.23456789012345, 6)

    def test_zero_values_not_filtered(self, system_metric_config):
        system_metric_config["breakdowns"] = [
            {"name": "dataset", "type": "system_metric"}
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        metric_info = {"id": "m1", "name": "row_count", "aggregation": "count"}
        # Create 105 series, some with zero values — zeros should count
        rows = []
        for i in range(105):
            rows.append(
                {
                    "time_bucket": datetime(2024, 1, 1),
                    "value": 0 if i < 50 else i,
                    "breakdown_value": f"ds-{i}",
                }
            )
        result = builder.format_results([(metric_info, rows)])
        series = result["metrics"][0]["series"]
        assert len(series) == 100


# ============================================================================
# 13. Unknown Metric Type
# ============================================================================


@pytest.mark.unit
class TestDatasetUnknownMetricType:
    """Test error handling for unknown metric types."""

    def test_unknown_type_raises(self, base_query_config):
        base_query_config["metrics"] = [
            {"name": "foo", "type": "unknown_type", "aggregation": "avg"}
        ]
        builder = DatasetQueryBuilder(base_query_config)
        with pytest.raises(ValueError, match="Unknown metric type"):
            builder.build_metric_query(base_query_config["metrics"][0])


# ============================================================================
# 14. No Workspace ID
# ============================================================================


@pytest.mark.unit
class TestDatasetNoWorkspace:
    """Test behavior without workspace_id."""

    def test_no_workspace_id_omits_workspace_filter(self, system_metric_config):
        system_metric_config["workspace_id"] = ""
        builder = DatasetQueryBuilder(system_metric_config)
        sql, _ = builder.build_metric_query(system_metric_config["metrics"][0])
        assert "workspace_id" not in sql


# ============================================================================
# 15. Security Tests
# ============================================================================


@pytest.mark.unit
class TestDatasetQueryBuilderSecurity:
    """Security tests for DatasetQueryBuilder to prevent injection and misuse."""

    def test_unknown_metric_raises_value_error(self, base_query_config):
        """Verify that passing an unknown metric_name raises ValueError."""
        base_query_config["metrics"] = [
            {
                "name": "nonexistent_metric",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ]
        builder = DatasetQueryBuilder(base_query_config)
        with pytest.raises(ValueError, match="Unknown dataset system metric"):
            builder.build_metric_query(base_query_config["metrics"][0])

    def test_sql_injection_in_metric_name_blocked(self, base_query_config):
        """Verify that a SQL injection attempt in metric_name raises ValueError."""
        base_query_config["metrics"] = [
            {
                "name": "1; DROP TABLE model_hub_cell--",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ]
        builder = DatasetQueryBuilder(base_query_config)
        with pytest.raises(ValueError):
            builder.build_metric_query(base_query_config["metrics"][0])

    def test_filter_prefix_uses_df(self, system_metric_config):
        """Verify dataset filter params use df_ prefix not f_."""
        system_metric_config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "dataset",
                "operator": "contains",
                "value": ["my-dataset"],
            }
        ]
        builder = DatasetQueryBuilder(system_metric_config)
        sql, params = builder.build_metric_query(system_metric_config["metrics"][0])
        # Should use df_ prefix for dataset filters
        df_keys = [k for k in params if k.startswith("df_")]
        assert len(df_keys) > 0, "Expected df_ prefixed params for dataset filters"
        f_keys = [k for k in params if k.startswith("f_") and not k.startswith("df_")]
        assert len(f_keys) == 0, "Should not have bare f_ prefix params in dataset"
